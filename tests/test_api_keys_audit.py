"""API keys, scopes, soft delete and the audit trail.

These run the real authentication paths: the browser session via the JWT
cookie and API keys via ``Authorization: Bearer``. Only the DB session is
swapped for an in-memory SQLite one.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from api import server
from api.auth import authenticate_api_key, client_ips, generate_api_key, hash_secret
from api.jwt import Token
from db.categories import get_global_category_by_slug
from db.models import ApiKey, AuditLog, Expense, Transference, User
from db.service import get_session
from utils.config import ACCESS_TOKEN_KEY


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    return engine


@pytest.fixture
def app_client(engine) -> Iterator[TestClient]:
    def override_session() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    server.app.dependency_overrides[get_session] = override_session
    yield TestClient(server.app)
    server.app.dependency_overrides.clear()


def make_user(engine, username: str) -> int:
    with Session(engine) as session:
        user = User.create(username=username, email=f"{username}@example.com", password="password123")
        session.add(user)
        session.commit()
        session.refresh(user)
        assert user.id is not None
        return user.id


def session_client(user_id: int) -> TestClient:
    """A client logged in through the browser cookie, like the web app.

    Tests that use it also depend on ``app_client``, which installs the DB override.
    """
    client = TestClient(server.app)
    client.cookies.set(ACCESS_TOKEN_KEY, Token.create_access_token({"sub": str(user_id)}).token)
    return client


def key_client(key: str) -> TestClient:
    return TestClient(server.app, headers={"Authorization": f"Bearer {key}"})


def mint(client: TestClient, scopes: list[str], **extra) -> dict:
    response = client.post("/api-keys", json={"name": "hermes", "scopes": scopes, **extra})
    assert response.status_code == 201, response.text
    return response.json()


def category_id(engine, slug: str) -> int:
    with Session(engine) as session:
        category = get_global_category_by_slug(session, slug)
        assert category.id is not None
        return category.id


def audit_rows(engine, user_id: int) -> list[AuditLog]:
    with Session(engine) as session:
        return list(session.exec(select(AuditLog).where(AuditLog.user_id == user_id).order_by(AuditLog.id)).all())


@pytest.fixture
def owner(engine, app_client) -> tuple[int, TestClient]:  # noqa: ARG001
    user_id = make_user(engine, "owner")
    return user_id, session_client(user_id)


# --- Key lifecycle -----------------------------------------------------------


def test_key_is_returned_once_and_only_its_hash_is_stored(engine, owner):
    user_id, browser = owner
    created = mint(browser, ["read"])

    assert created["key"].startswith(f"fin_{created['prefix']}_")
    listed = browser.get("/api-keys").json()
    assert [k["id"] for k in listed] == [created["id"]]
    assert "key" not in listed[0]
    assert "key_hash" not in listed[0]

    with Session(engine) as session:
        row = session.get(ApiKey, created["id"])
        secret = created["key"].split("_", 2)[2]
        assert row.key_hash == hash_secret(secret)
        assert secret not in row.key_hash
        assert row.user_id == user_id


def test_write_scope_always_includes_read(owner):
    _, browser = owner
    assert mint(browser, ["write"])["scopes"] == ["read", "write"]


@pytest.mark.parametrize("payload", [{"scopes": []}, {"scopes": ["admin"]}, {"expires_in_days": 0}, {"name": " "}])
def test_invalid_key_requests_are_rejected(owner, payload):
    _, browser = owner
    body = {"name": "hermes", "scopes": ["read"], **payload}
    assert browser.post("/api-keys", json=body).status_code == 422


def test_api_key_cannot_manage_keys_or_the_account(owner):
    _, browser = owner
    key = mint(browser, ["read", "write"])["key"]
    agent = key_client(key)

    assert agent.post("/api-keys", json={"name": "x", "scopes": ["read"]}).status_code == 403
    assert agent.get("/api-keys").status_code == 403
    assert agent.delete("/api-keys/1").status_code == 403
    assert agent.patch("/me", json={"bank": "santander"}).status_code == 403


@pytest.mark.parametrize(
    "bad_key",
    ["fin_", "fin_abc", "nope", "fin_000000000000_wrong", "Bearer"],
)
def test_malformed_or_unknown_keys_get_401(owner, bad_key):
    _, browser = owner
    mint(browser, ["read"])
    assert key_client(bad_key).get("/expenses").status_code == 401


def test_right_prefix_wrong_secret_is_rejected(owner):
    _, browser = owner
    created = mint(browser, ["read"])
    forged = f"fin_{created['prefix']}_{'A' * 43}"
    assert key_client(forged).get("/expenses").status_code == 401


def test_revoked_key_stops_working_and_revocation_is_audited(engine, owner):
    user_id, browser = owner
    created = mint(browser, ["read"])
    agent = key_client(created["key"])
    assert agent.get("/expenses").status_code == 200

    revoked = browser.delete(f"/api-keys/{created['id']}")
    assert revoked.status_code == 200
    assert revoked.json()["revoked_at"] is not None
    assert agent.get("/expenses").status_code == 401
    assert [row.action for row in audit_rows(engine, user_id)] == ["api_key.create", "api_key.revoke"]


def test_expired_key_is_rejected(engine, owner):
    _, browser = owner
    created = mint(browser, ["read"], expires_in_days=1)
    with Session(engine) as session:
        later = datetime.now(UTC) + timedelta(days=2)
        assert authenticate_api_key(session, created["key"], now=later) is None
        assert authenticate_api_key(session, created["key"]) is not None


def test_users_cannot_revoke_each_others_keys(engine, owner):
    _, browser = owner
    created = mint(browser, ["read"])
    intruder = session_client(make_user(engine, "intruder"))
    assert intruder.delete(f"/api-keys/{created['id']}").status_code == 404


def test_active_key_limit(engine, owner):
    user_id, browser = owner
    with Session(engine) as session:
        for _ in range(server.MAX_ACTIVE_API_KEYS):
            generated = generate_api_key()
            session.add(ApiKey(user_id=user_id, name="k", prefix=generated.prefix, key_hash=generated.key_hash))
        session.commit()
    response = browser.post("/api-keys", json={"name": "one too many", "scopes": ["read"]})
    assert response.status_code == 409


def test_key_use_is_recorded(owner):
    _, browser = owner
    created = mint(browser, ["read"])
    key_client(created["key"]).get("/categories")
    assert browser.get("/api-keys").json()[0]["last_used_at"] is not None


# --- Scopes and isolation ----------------------------------------------------


def test_read_only_key_cannot_write(engine, owner):
    _, browser = owner
    agent = key_client(mint(browser, ["read"])["key"])
    assert agent.get("/expenses").status_code == 200
    payload = {"commerce": "Shop", "amount": 10, "category_id": category_id(engine, "general")}
    response = agent.post("/expenses", json=payload)
    assert response.status_code == 403
    assert "write" in response.json()["detail"]


def test_key_only_sees_its_own_users_data(engine, owner):
    _, browser = owner
    other_browser = session_client(make_user(engine, "other"))
    general = category_id(engine, "general")
    theirs = other_browser.post("/expenses", json={"commerce": "Secret", "amount": 5, "category_id": general}).json()

    agent = key_client(mint(browser, ["read", "write"])["key"])
    assert agent.get("/expenses").json() == []
    assert agent.get(f"/expenses/{theirs['id']}").status_code == 404
    assert agent.patch(f"/expenses/{theirs['id']}", json={"amount": 1}).status_code == 404
    assert agent.delete(f"/expenses/{theirs['id']}").status_code == 404
    assert other_browser.get(f"/expenses/{theirs['id']}").json()["amount"] == 5


def test_key_cannot_use_another_users_category(engine, owner):
    _, browser = owner
    other_browser = session_client(make_user(engine, "other"))
    private = other_browser.post("/categories", json={"name": "Private"}).json()
    agent = key_client(mint(browser, ["read", "write"])["key"])
    response = agent.post("/expenses", json={"commerce": "x", "amount": 1, "category_id": private["id"]})
    assert response.status_code == 404


# --- Transactions + audit ----------------------------------------------------


def test_expense_lifecycle_is_fully_audited(engine, owner):
    user_id, browser = owner
    created_key = mint(browser, ["read", "write"])
    agent = key_client(created_key["key"])
    general, food = category_id(engine, "general"), category_id(engine, "food")

    expense = agent.post("/expenses", json={"commerce": "Market", "amount": 5000, "category_id": general}).json()
    patched = agent.patch(f"/expenses/{expense['id']}", json={"category_id": food, "description": "veggies"})
    assert patched.status_code == 200
    assert patched.json()["category_slug"] == "food"
    assert patched.json()["commerce"] == "Market"  # untouched

    assert agent.delete(f"/expenses/{expense['id']}").status_code == 200
    assert agent.get("/expenses").json() == []
    assert agent.get(f"/expenses/{expense['id']}").status_code == 404
    with Session(engine) as session:
        assert session.get(Expense, expense["id"]).deleted_at is not None  # soft

    restored = agent.post(f"/expenses/{expense['id']}/restore")
    assert restored.status_code == 200
    assert [e["id"] for e in agent.get("/expenses").json()] == [expense["id"]]
    assert agent.post(f"/expenses/{expense['id']}/restore").status_code == 404  # not deleted any more

    rows = [row for row in audit_rows(engine, user_id) if row.entity_type == "expense"]
    assert [row.action for row in rows] == ["expense.create", "expense.update", "expense.delete", "expense.restore"]
    assert all(row.actor_type == "api_key" and row.api_key_id == created_key["id"] for row in rows)
    assert all(row.entity_id == expense["id"] for row in rows)

    update = browser.get("/audit", params={"action": "expense.update"}).json()[0]
    assert update["before"]["category_slug"] == "general"
    assert update["after"]["category_slug"] == "food"
    assert update["after"]["description"] == "veggies"
    assert update["user_agent"]


def test_browser_writes_are_audited_as_session(engine, owner):
    user_id, browser = owner
    browser.post("/expenses", json={"commerce": "Cafe", "amount": 3, "category_id": category_id(engine, "general")})
    [row] = audit_rows(engine, user_id)
    assert (row.actor_type, row.api_key_id, row.action) == ("session", None, "expense.create")


def test_failed_write_leaves_no_audit_entry(engine, owner):
    user_id, browser = owner
    agent = key_client(mint(browser, ["read", "write"])["key"])
    assert agent.post("/expenses", json={"commerce": "x", "amount": 1, "category_id": 999999}).status_code == 404
    assert agent.patch("/expenses/12345", json={"amount": 2}).status_code == 404
    assert [row.action for row in audit_rows(engine, user_id)] == ["api_key.create"]


def test_patch_rejects_null_for_required_fields(engine, owner):
    _, browser = owner
    general = category_id(engine, "general")
    expense = browser.post("/expenses", json={"commerce": "x", "amount": 1, "category_id": general}).json()
    assert browser.patch(f"/expenses/{expense['id']}", json={"amount": None}).status_code == 422
    cleared = browser.patch(f"/expenses/{expense['id']}", json={"description": None})
    assert cleared.status_code == 200


def test_transference_lifecycle(engine, owner):
    user_id, browser = owner
    agent = key_client(mint(browser, ["read", "write"])["key"])
    general = category_id(engine, "general")

    created = agent.post("/transferences", json={"recipient": "Jane", "amount": 20000, "category_id": general}).json()
    assert agent.patch(f"/transferences/{created['id']}", json={"amount": 25000}).json()["amount"] == 25000
    assert agent.delete(f"/transferences/{created['id']}").status_code == 200
    assert agent.get("/transferences").json() == []
    with Session(engine) as session:
        assert session.get(Transference, created["id"]).deleted_at is not None
    assert agent.post(f"/transferences/{created['id']}/restore").status_code == 200
    assert agent.get(f"/transferences/{created['id']}").json()["amount"] == 25000

    actions = [row.action for row in audit_rows(engine, user_id) if row.entity_type == "transference"]
    assert actions == ["transference.create", "transference.update", "transference.delete", "transference.restore"]


def test_category_writes_are_audited(engine, owner):
    user_id, browser = owner
    agent = key_client(mint(browser, ["read", "write"])["key"])

    category = agent.post("/categories", json={"name": "Pets", "patterns": ["petshop"]}).json()
    agent.patch(f"/categories/{category['id']}", json={"name": "Pet care"})
    agent.delete(f"/categories/{category['id']}")

    rows = [row for row in audit_rows(engine, user_id) if row.entity_type == "category"]
    assert [row.action for row in rows] == ["category.create", "category.update", "category.delete"]
    assert all(row.entity_id == category["id"] for row in rows)
    update = browser.get("/audit", params={"action": "category.update"}).json()[0]
    assert (update["before"]["name"], update["after"]["name"]) == ("Pets", "Pet care")


def test_recategorize_audits_each_move_and_skips_deleted(engine, owner):
    _, browser = owner
    general, food = category_id(engine, "general"), category_id(engine, "food")
    agent = key_client(mint(browser, ["read", "write"])["key"])
    agent.post("/categories", json={"name": "Bakery", "patterns": ["panaderia"]})
    live = agent.post("/expenses", json={"commerce": "PANADERIA LUZ", "amount": 1, "category_id": general}).json()
    gone = agent.post("/expenses", json={"commerce": "PANADERIA SOL", "amount": 1, "category_id": food}).json()
    agent.delete(f"/expenses/{gone['id']}")

    result = agent.post("/categories/recategorize").json()
    assert result["expenses_updated"] == 1

    [entry] = browser.get("/audit", params={"action": "category.recategorize"}).json()
    assert [change["id"] for change in entry["after"]["changes"]] == [live["id"]]
    with Session(engine) as session:
        assert session.get(Expense, gone["id"]).category_id == food


def test_profile_update_is_audited(engine, owner, monkeypatch):
    monkeypatch.setattr(server.ingest, "get_last_email_at", lambda *_: None)
    user_id, browser = owner
    assert browser.patch("/me", json={"bank": "santander"}).status_code == 200
    [row] = audit_rows(engine, user_id)
    assert row.action == "user.update"
    assert row.after is not None
    assert '"bank": "santander"' in row.after


def test_audit_log_is_read_only(owner):
    _, browser = owner
    agent = key_client(mint(browser, ["read", "write"])["key"])
    assert agent.get("/audit").status_code == 200
    for method in ("post", "patch", "put", "delete"):
        assert getattr(agent, method)("/audit").status_code == 405


def test_audit_is_private_per_user(engine, owner):
    _, browser = owner
    mint(browser, ["read"])
    other = session_client(make_user(engine, "other"))
    assert other.get("/audit").json() == []


# --- Reading -----------------------------------------------------------------


def test_list_filters_and_summary(engine, owner):
    _, browser = owner
    general, food = category_id(engine, "general"), category_id(engine, "food")
    rows = [
        ("Market", 100, food, "2026-11-02T10:00:00"),
        ("Market", 50, food, "2026-11-20T10:00:00"),
        ("Hardware", 70, general, "2026-11-25T10:00:00"),
        ("Old", 999, general, "2026-10-01T10:00:00"),
    ]
    ids = [
        browser.post("/expenses", json={"commerce": c, "amount": a, "category_id": cat, "date": d}).json()["id"]
        for c, a, cat, d in rows
    ]
    browser.delete(f"/expenses/{ids[2]}")

    november = {"since": "2026-11-01T00:00:00", "until": "2026-12-01T00:00:00"}
    assert [e["amount"] for e in browser.get("/expenses", params=november).json()] == [50, 100]
    assert len(browser.get("/expenses", params={"q": "mark"}).json()) == 2
    assert len(browser.get("/expenses", params={"category_id": general}).json()) == 1

    summary = browser.get("/summary", params=november).json()
    assert summary["expenses"] == [
        {
            "category_id": food,
            "category_slug": "food",
            "category_name": summary["expenses"][0]["category_name"],
            "currency": "clp",
            "total": 150.0,
            "count": 2,
        }
    ]
    assert summary["transferences"] == []


def test_session_without_cookie_or_key_is_rejected(app_client):
    assert app_client.get("/expenses").status_code == 403


@pytest.mark.parametrize(
    ("header_setting", "peer", "headers", "expected"),
    [
        # Off by default: proxy headers are ignored, the peer is recorded.
        ("", "127.0.0.1", {"CF-Connecting-IP": "203.0.113.7"}, ("127.0.0.1", "127.0.0.1")),
        (
            "CF-Connecting-IP",
            "127.0.0.1",
            {"CF-Connecting-IP": "203.0.113.7", "X-Real-IP": "9.9.9.9"},
            ("203.0.113.7", "127.0.0.1"),
        ),
        ("X-Real-IP", "172.18.0.1", {"X-Real-IP": "198.51.100.2"}, ("198.51.100.2", "172.18.0.1")),
        # Only the configured header counts.
        ("X-Real-IP", "127.0.0.1", {"CF-Connecting-IP": "6.6.6.6"}, ("127.0.0.1", "127.0.0.1")),
        # Values that are not an IP are dropped.
        ("CF-Connecting-IP", "127.0.0.1", {"CF-Connecting-IP": "not-an-ip; DROP"}, ("127.0.0.1", "127.0.0.1")),
        ("CF-Connecting-IP", "127.0.0.1", {"CF-Connecting-IP": "6.6.6.6, 1.1.1.1"}, ("6.6.6.6", "127.0.0.1")),
        # A direct, public caller cannot pick the address it is logged under.
        ("CF-Connecting-IP", "8.8.8.8", {"CF-Connecting-IP": "1.2.3.4"}, ("8.8.8.8", "8.8.8.8")),
    ],
)
def test_client_ips_honor_only_the_configured_header_from_trusted_peers(
    monkeypatch, header_setting, peer, headers, expected
):
    from starlette.requests import Request

    from utils import config

    monkeypatch.setattr(config, "TRUSTED_PROXY_IP_HEADER", header_setting)
    scope = {
        "type": "http",
        "client": (peer, 1234),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    assert client_ips(Request(scope)) == expected


# --- Findings from the security audit ------------------------------------------


@pytest.mark.parametrize("amount", ["NaN", "Infinity", "-Infinity", "1e400", "0", "-5", "1e16"])
def test_non_finite_or_out_of_range_amounts_are_rejected(engine, owner, amount):
    user_id, browser = owner
    general = category_id(engine, "general")
    body = f'{{"commerce": "x", "amount": {amount}, "category_id": {general}}}'
    response = browser.post("/expenses", content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert browser.get("/expenses").status_code == 200
    assert audit_rows(engine, user_id) == []


def test_amount_patch_is_validated_too(engine, owner):
    _, browser = owner
    general = category_id(engine, "general")
    expense = browser.post("/expenses", json={"commerce": "x", "amount": 1, "category_id": general}).json()
    response = browser.patch(
        f"/expenses/{expense['id']}", content='{"amount": NaN}', headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert browser.get(f"/expenses/{expense['id']}").json()["amount"] == 1


def test_oversized_inputs_are_rejected(engine, owner):
    _, browser = owner
    general = category_id(engine, "general")
    assert (
        browser.post("/expenses", json={"commerce": "x" * 201, "amount": 1, "category_id": general}).status_code == 422
    )
    assert (
        browser.post(
            "/expenses", json={"commerce": "x", "amount": 1, "category_id": general, "description": "d" * 2001}
        ).status_code
        == 422
    )
    assert browser.post("/categories", json={"name": "n" * 201}).status_code == 422
    assert (
        browser.post("/categories", json={"name": "Many", "patterns": [f"p{i}" for i in range(201)]}).status_code == 422
    )
    assert browser.post("/categories", json={"name": "Long", "patterns": ["p" * 101]}).status_code == 422


def test_blank_names_are_rejected(engine, owner):
    _, browser = owner
    general = category_id(engine, "general")
    assert browser.post("/expenses", json={"commerce": "   ", "amount": 1, "category_id": general}).status_code == 422
    assert browser.post("/categories", json={"name": "  "}).status_code == 422
    created = browser.post("/expenses", json={"commerce": "  Cafe  ", "amount": 1, "category_id": general}).json()
    assert created["commerce"] == "Cafe"


def test_huge_offsets_are_rejected_not_500(owner):
    _, browser = owner
    for path in ("/expenses", "/transferences", "/audit"):
        assert browser.get(path, params={"offset": 10**20}).status_code == 422


def test_text_search_treats_wildcards_literally(engine, owner):
    _, browser = owner
    general = category_id(engine, "general")
    for commerce in ("100% Natural", "Anything"):
        browser.post("/expenses", json={"commerce": commerce, "amount": 1, "category_id": general})
    assert [e["commerce"] for e in browser.get("/expenses", params={"q": "%"}).json()] == ["100% Natural"]
    assert browser.get("/expenses", params={"q": "_"}).json() == []


def test_keys_get_a_trimmed_profile_and_audit_view(owner, monkeypatch):
    monkeypatch.setattr(server.ingest, "get_last_email_at", lambda *_: None)
    _, browser = owner
    agent = key_client(mint(browser, ["read"])["key"])

    profile = agent.get("/me").json()
    assert "email" not in profile
    assert "ingest_address" not in profile
    assert profile["username"] == "owner"
    assert "email" in browser.get("/me").json()

    entry = agent.get("/audit").json()[0]
    assert entry["ip"] is None
    assert entry["peer_ip"] is None
    assert entry["user_agent"] is None
    assert browser.get("/audit").json()[0]["user_agent"]


def test_category_delete_audits_every_moved_transaction(engine, owner):
    _, browser = owner
    agent = key_client(mint(browser, ["read", "write"])["key"])
    general = category_id(engine, "general")
    category = agent.post("/categories", json={"name": "Pets"}).json()
    live = agent.post("/expenses", json={"commerce": "a", "amount": 1, "category_id": category["id"]}).json()
    gone = agent.post("/expenses", json={"commerce": "b", "amount": 1, "category_id": category["id"]}).json()
    agent.delete(f"/expenses/{gone['id']}")

    response = agent.delete(f"/categories/{category['id']}").json()
    assert response["reassigned_expenses"] == 1  # only visible rows are counted

    history = agent.get("/audit", params={"entity_type": "expense", "entity_id": live["id"]}).json()
    assert history[0]["action"] == "expense.recategorize"
    assert history[0]["before"] == {"category_id": category["id"]}
    assert history[0]["after"] == {"category_id": general, "reason": "category.delete"}
    # The soft-deleted row moved too (its category is gone), and that is recorded.
    gone_history = agent.get("/audit", params={"entity_type": "expense", "entity_id": gone["id"]}).json()
    assert gone_history[0]["action"] == "expense.recategorize"
    summary = agent.get("/audit", params={"action": "category.delete"}).json()[0]
    assert {c["id"]: c["deleted"] for c in summary["after"]["changes"]} == {live["id"]: False, gone["id"]: True}


def test_recategorize_moves_show_up_in_each_transactions_history(engine, owner):
    _, browser = owner
    general = category_id(engine, "general")
    browser.post("/categories", json={"name": "Bakery", "patterns": ["panaderia"]})
    expense = browser.post("/expenses", json={"commerce": "PANADERIA", "amount": 1, "category_id": general}).json()
    browser.post("/categories/recategorize")
    history = browser.get("/audit", params={"entity_type": "expense", "entity_id": expense["id"]}).json()
    assert [e["action"] for e in history] == ["expense.recategorize", "expense.create"]
    assert history[0]["after"]["reason"] == "category.recategorize"


def test_category_writes_commit_once_with_complete_entries(engine, owner):
    user_id, browser = owner
    category = browser.post("/categories", json={"name": "Gym", "patterns": ["gym"]}).json()
    [entry] = audit_rows(engine, user_id)
    assert entry.entity_id == category["id"]
    assert '"slug"' in (entry.after or "")  # the stored result, not the request payload


def test_snapshots_match_what_reads_return(engine, owner):
    _, browser = owner
    general = category_id(engine, "general")
    created = browser.post(
        "/expenses", json={"commerce": "x", "amount": 1, "category_id": general, "date": "2026-01-01T12:00:00Z"}
    ).json()
    entry = browser.get("/audit", params={"action": "expense.create"}).json()[0]
    assert entry["after"]["date"] == browser.get(f"/expenses/{created['id']}").json()["date"]
