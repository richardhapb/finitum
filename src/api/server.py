import json
import math
import os
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

import google.auth.transport.requests
import redis
from fastapi import Depends, FastAPI, Query, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import HTTPException, RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from google.auth.exceptions import GoogleAuthError
from google.oauth2 import id_token as google_id_token
from oauthlib.oauth2.rfc6749.errors import OAuth2Error
from slowapi import Limiter, _rate_limit_exceeded_handler  # noqa: PLC2701
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from sqlmodel import Session, col, func, or_, select
from starlette.middleware.cors import CORSMiddleware

from api.auth import (
    SCOPE_READ,
    VALID_SCOPES,
    Principal,
    client_ips,
    generate_api_key,
    require_read,
    require_session,
    require_write,
)
from api.jwt import Token, get_current_user, set_access_cookie, set_refresh_cookie
from db import audit
from db.categories import (
    CategoryNotFoundError,
    CategoryView,
    create_custom_category,
    delete_custom_category,
    get_category_name_overrides,
    get_category_view,
    get_visible_category,
    list_category_views,
    recategorize_transactions,
    reset_builtin_category,
    update_category,
)
from db.models import (
    ApiKey,
    ApiKeyCreate,
    ApiKeyCreated,
    ApiKeyRead,
    AuditLog,
    AuditLogRead,
    Category,
    CategoryCreate,
    CategoryRead,
    CategoryUpdate,
    Expense as DBExpense,
    ExpenseRead,
    ExpenseUpdate,
    Transference as DBTransference,
    TransferenceCreate,
    TransferenceRead,
    TransferenceUpdate,
)
from db.models import (
    ExpenseCreate,
    User,
    UserCreate,
    UserGoogleCredential,
    UserLogin,
    UserLoginResponse,
    UserResponse,
    UserUpdate,
)
from db.service import get_session
from email_service import ingest
from oauth_service import google_oauth
from tasks.email_fetch import get_user_messages
from utils.config import (
    ACCESS_TOKEN_KEY,
    DEBUG,
    GMAIL_POLLING_ENABLED,
    INGEST_DOMAIN,
    INGEST_WEBHOOK_SECRET,
    REDIS_HOST,
    REDIS_PORT,
    REFRESH_TOKEN_KEY,
    WEB_ADDRESS,
)
from utils.crypto import encrypt
from utils.logger import get_logger

if TYPE_CHECKING:
    from starlette.middleware import _MiddlewareFactory

logger = get_logger()


@asynccontextmanager
async def lifespan(_app_service: FastAPI) -> AsyncGenerator[None]:  # noqa: RUF029
    """Application lifespan manager"""
    # Startup
    os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1" if DEBUG else "0"
    # Allow Google to grant fewer scopes than requested (e.g. user unchecks Gmail)
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"  # noqa: S105
    logger.info("Finance manager started")
    yield

    # Shutdown
    logger.info("Finance manager shutdown")


app = FastAPI(
    title="Finitum - Finance manager",
    description="Handle the expenses and manage finance elements",
    version="1.0.0",
    lifespan=lifespan,
)

# Rate limiting (per client IP) for sensitive auth endpoints.
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


def _json_safe(value: object) -> object:
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:  # noqa: RUF029
    """The default 422 echoes the input back, and NaN/Infinity cannot be encoded (500)."""
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"detail": jsonable_encoder(_json_safe(exc.errors()))},
    )


# CORS: Must use explicit origins when credentials are enabled (not "*")
_default_origins = "http://localhost:5173 http://localhost:9090 http://localhost:8081"
_allowed_origins = os.getenv("ALLOWED_ORIGINS", _default_origins).split()

app.add_middleware(
    cast("_MiddlewareFactory", CORSMiddleware),
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "OPTIONS", "DELETE"],
    allow_headers=["Content-Type", "Authorization"],
)


redis_client = redis.Redis(host=REDIS_HOST, port=REDIS_PORT)


def serialize_category(view: CategoryView) -> CategoryRead:
    return CategoryRead(
        id=view.id,
        slug=view.slug,
        name=view.name,
        name_en=view.name_en,
        name_es=view.name_es,
        is_custom=view.is_custom,
        is_modified=view.is_modified,
        patterns=view.patterns,
    )


def category_display_name(category: Category, name_overrides: Mapping[int, str] | None = None) -> str:
    """The category name as the current user renamed it, if they did."""
    if name_overrides and category.id is not None:
        return name_overrides.get(category.id, category.name_es)
    return category.name_es


def serialize_expense(
    expense: DBExpense, category: Category, name_overrides: Mapping[int, str] | None = None
) -> ExpenseRead:
    return ExpenseRead(
        id=expense.id,
        user_id=expense.user_id,
        commerce=expense.commerce,
        amount=expense.amount,
        currency=expense.currency,
        category_id=expense.category_id,
        category_slug=category.slug,
        category_name=category_display_name(category, name_overrides),
        category_is_custom=category.user_id is not None,
        date=expense.date,
        description=expense.description,
    )


def serialize_transference(
    transference: DBTransference, category: Category, name_overrides: Mapping[int, str] | None = None
) -> TransferenceRead:
    return TransferenceRead(
        id=transference.id,
        user_id=transference.user_id,
        recipient=transference.recipient,
        amount=transference.amount,
        currency=transference.currency,
        category=category.slug,
        category_id=transference.category_id,
        category_slug=category.slug,
        category_name=category_display_name(category, name_overrides),
        category_is_custom=category.user_id is not None,
        date=transference.date,
        description=transference.description,
    )


def serialize_user_info(user: User) -> dict[str, object]:
    """Build the /me payload, including forwarding ingestion status."""
    creds = user.google_credentials
    ingest_address = ingest.build_ingest_address(user.ingest_token, INGEST_DOMAIN) if user.ingest_token else None
    last_email_at = ingest.get_last_email_at(redis_client, user.id) if user.id is not None else None
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "bank": user.bank,
        "last_update": user.last_update.isoformat(),
        "has_google_credentials": creds is not None,
        "is_google_credentials_valid": creds.is_valid if creds else False,
        # Forwarding ingestion status (replaces has_gmail_scope).
        "ingest_address": ingest_address,
        "forwarding_active": last_email_at is not None,
        "last_email_received_at": last_email_at,
    }


def require_user_id(user: User) -> int:
    if user.id is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Authenticated user is invalid")
    return user.id


@app.get("/health", response_class=JSONResponse)
async def health() -> JSONResponse:
    try:
        redis_ok = bool(redis_client.ping())
    except redis.RedisError:
        logger.exception("Redis health check failed")
        redis_ok = False

    if not redis_ok:
        return JSONResponse(status_code=503, content={"message": "FAILED", "redis": "FAILED"})
    return JSONResponse(status_code=200, content={"message": "OK", "redis": "OK"})


@app.get("/banks")
def get_available_banks() -> JSONResponse:
    """Get list of available banks for email parsing."""
    regex_path = os.path.join(os.path.dirname(__file__), "..", "parsers", "regex.json")
    with open(regex_path, encoding="utf-8") as f:
        banks_config = json.load(f)

    banks = [
        {
            "id": bank_id,
            "name": bank_id.replace("_", " ").title(),
            "senders": config.get("remitents", []),
        }
        for bank_id, config in banks_config.items()
    ]
    return JSONResponse(content=banks)


@app.get("/debug/state")
async def debug_session() -> JSONResponse:
    if not DEBUG:
        raise HTTPException(status_code=404, detail="Not found")
    return JSONResponse(content={"state": app.state.__dict__})


@app.post("/signup", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("5/minute")
def signup(request: Request, user_data: UserCreate, session: Session = Depends(get_session)) -> User:  # noqa: ARG001
    """
    Register a new user in the system.

    Args:
        user_data: User registration data containing username, email and password
        session: Database session

    Returns:
        The newly created user object (password excluded)

    Raises:
        HTTPException: If email/username already exists
    """
    # Check if user already exists
    existing_user = session.exec(
        select(User).where(or_(User.email == user_data.email, User.username == user_data.username))
    ).first()

    if existing_user:
        field = "email" if existing_user.email == user_data.email else "username"
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"User with this {field} already exists")

    # Create new user object
    new_user = User(username=user_data.username, email=user_data.email, bank=user_data.bank)
    new_user.set_password(user_data.password)

    # Save to database
    session.add(new_user)
    session.commit()
    session.refresh(new_user)

    return new_user


@app.post("/signin", response_model=UserLoginResponse, status_code=status.HTTP_200_OK)
@limiter.limit("5/minute")
def signin(
    request: Request,  # noqa: ARG001
    response: Response,
    user_data: UserLogin,
    session: Session = Depends(get_session),
) -> dict[str, str | User]:
    invalid_credentials = HTTPException(
        status_code=status.HTTP_403_FORBIDDEN, detail="Invalid credentials"
    )

    existing_user = session.exec(
        select(User).where(or_(User.email == user_data.email, User.username == user_data.username))
    ).first()

    if not existing_user:
        field = "email" if user_data.email else "username"
        logger.error("User with this %s doesn't exist", field)
        raise invalid_credentials

    if not existing_user.password:
        logger.error("User %s registered with google OAuth, init with google account instead", existing_user.username)
        raise invalid_credentials

    logger.debug("Trying to login: %s", existing_user.username)

    if not existing_user.verify_password(user_data.password):
        logger.error("Incorrect password for user %s", existing_user.username)
        raise invalid_credentials

    data = {"sub": str(require_user_id(existing_user))}
    access_token = Token.create_access_token(data=data)
    refresh_token = Token.create_refresh_token(data=data)

    logger.debug("Setting refresh_token cookie")
    set_access_cookie(response, access_token)
    set_refresh_cookie(response, refresh_token)

    logger.debug("Logged in successfully")
    response.status_code = status.HTTP_200_OK

    assert existing_user is not None

    return {
        "user": existing_user,
    }


@app.get("/logout", status_code=status.HTTP_200_OK)
def logout(response: Response) -> dict[str, str]:
    response.delete_cookie(REFRESH_TOKEN_KEY)
    response.delete_cookie(ACCESS_TOKEN_KEY)

    return {"msg": "OK"}


@app.get("/me")
def get_current_user_info(
    principal: Principal = Depends(require_read),
) -> JSONResponse:
    """Get current user info including Google credentials and forwarding status.

    API keys get a trimmed view: no email and no ingest address (the address
    lets anyone feed mail into the user's parser pipeline).
    """
    info = serialize_user_info(principal.user)
    if principal.api_key is not None:
        for field in ("email", "ingest_address"):
            info.pop(field, None)
    return JSONResponse(content=info)


@app.patch("/me")
def update_current_user(
    request: Request,
    user_update: UserUpdate,
    principal: Principal = Depends(require_session),
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Update current user's profile. Browser session only: API keys cannot change the account."""
    current_user = principal.user
    before = {"username": current_user.username, "bank": current_user.bank}
    if user_update.username:
        # Check if username is taken
        existing = session.exec(
            select(User).where(User.username == user_update.username, User.id != current_user.id)
        ).first()
        if existing:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Username already taken")
        current_user.username = user_update.username

    if user_update.bank:
        current_user.bank = user_update.bank

    session.add(current_user)
    audit_write(
        session, principal, request, action="user.update", entity_type="user", entity_id=current_user.id,
        before=before, after={"username": current_user.username, "bank": current_user.bank},
    )
    session.commit()
    session.refresh(current_user)

    return JSONResponse(content=serialize_user_info(current_user))


@app.get("/ingest/address")
def get_ingest_address(
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Return the user's inbound forwarding address, generating the token lazily."""
    if not current_user.ingest_token:
        # Generate a unique token, retrying on the rare collision.
        for _ in range(5):
            candidate = User.generate_ingest_token()
            if session.exec(select(User).where(User.ingest_token == candidate)).first() is None:
                current_user.ingest_token = candidate
                break
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Could not allocate ingest token"
            )
        session.add(current_user)
        session.commit()
        session.refresh(current_user)

    address = ingest.build_ingest_address(current_user.ingest_token, INGEST_DOMAIN)
    return JSONResponse(content={"address": address})


@app.get("/ingest/confirmation")
def get_ingest_confirmation(current_user: User = Depends(get_current_user)) -> JSONResponse:
    """Return the captured Gmail forwarding confirmation link/code, if any."""
    if not current_user.ingest_token:
        return JSONResponse(content={"confirmation": None})
    confirmation = ingest.get_confirmation(redis_client, current_user.ingest_token)
    return JSONResponse(content={"confirmation": confirmation})


@app.post("/ingest/email")
async def ingest_email(
    request: Request,
    recipient: str = Query(..., description="Destination ingest address u-<token>@in.<domain>"),
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Inbound webhook for forwarded bank emails (called by the CF Email worker).

    The body is the raw MIME message; ``X-Finitum-Signature`` is its HMAC-SHA256.
    Always returns 200 on a valid signature (even for unknown tokens) so the
    worker never retries in a way that leaks which tokens are valid.
    """
    body = await request.body()
    signature = request.headers.get("X-Finitum-Signature")
    if not ingest.verify_signature(INGEST_WEBHOOK_SECRET, body, signature):
        logger.warning("Rejected inbound email with invalid signature for recipient %r", recipient)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")

    result = ingest.process_inbound_email(body, recipient, session=session, redis_client=redis_client)
    return JSONResponse(content={"status": result.outcome.value})


def audit_write(
    session: Session,
    principal: Principal,
    request: Request,
    *,
    action: str,
    entity_type: str,
    entity_id: int | None,
    before: object = None,
    after: object = None,
) -> AuditLog:
    """Stage an audit entry in ``session``; it commits with the change."""
    ip, peer_ip = client_ips(request)
    return audit.record(
        session,
        user_id=principal.user_id,
        actor_type=principal.actor_type,
        api_key_id=principal.api_key.id if principal.api_key else None,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before=before,
        after=after,
        ip=ip,
        peer_ip=peer_ip,
        user_agent=request.headers.get("User-Agent"),
    )


def audit_moves(
    session: Session, principal: Principal, request: Request, changes: list[dict[str, object]], reason: str
) -> None:
    """One entry per transaction a bulk category operation moved, so each record's history is complete."""
    for change in changes:
        entity_id = change["id"]
        audit_write(
            session,
            principal,
            request,
            action=f"{change['type']}.recategorize",
            entity_type=str(change["type"]),
            entity_id=entity_id if isinstance(entity_id, int) else None,
            before={"category_id": change["from"]},
            after={"category_id": change["to"], "reason": reason},
        )


def visible_category_view(session: Session, user_id: int, category_id: int) -> CategoryRead | None:
    category = get_visible_category(session, category_id, user_id)
    if category is None:
        return None
    return serialize_category(get_category_view(session, user_id, category))


@app.get("/categories", response_model=list[CategoryRead])
def get_categories(
    principal: Principal = Depends(require_read),
    session: Session = Depends(get_session),
) -> list[CategoryRead]:
    views = list_category_views(session, principal.user_id)
    return [serialize_category(view) for view in views]


# The category helpers run with ``commit=False``: the route stages the audit
# entry and commits once, so a change is never stored without its entry.


@app.post("/categories", response_model=CategoryRead, status_code=status.HTTP_201_CREATED)
def create_category(
    request: Request,
    category_data: CategoryCreate,
    principal: Principal = Depends(require_write),
    session: Session = Depends(get_session),
) -> CategoryRead:
    user_id = principal.user_id
    try:
        category = create_custom_category(session, user_id, category_data, commit=False)
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    result = serialize_category(get_category_view(session, user_id, category))
    audit_write(
        session, principal, request, action="category.create", entity_type="category", entity_id=result.id,
        after=result,
    )
    session.commit()
    return result


@app.post("/categories/recategorize")
def recategorize_categories(
    request: Request,
    principal: Principal = Depends(require_write),
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Re-apply the current keywords to already stored transactions.

    Transactions that match no keyword keep their category, so manual choices
    survive the backfill.
    """
    changes: list[dict[str, object]] = []
    updated = recategorize_transactions(session, principal.user_id, changes, commit=False)
    audit_write(
        session, principal, request, action="category.recategorize", entity_type="category", entity_id=None,
        after={"changes": changes},
    )
    audit_moves(session, principal, request, changes, "category.recategorize")
    session.commit()
    return JSONResponse(
        content={
            "msg": "OK",
            "expenses_updated": updated["expenses"],
            "transferences_updated": updated["transferences"],
        }
    )


@app.patch("/categories/{category_id}", response_model=CategoryRead)
def patch_category(
    request: Request,
    category_id: int,
    category_data: CategoryUpdate,
    principal: Principal = Depends(require_write),
    session: Session = Depends(get_session),
) -> CategoryRead:
    """Rename a category and/or replace its keywords.

    Builtin categories are shared, so edits are stored as a private override
    for the current user only.
    """
    user_id = principal.user_id
    before = visible_category_view(session, user_id, category_id)
    if before is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
    try:
        category = update_category(session, user_id, category_id, category_data, commit=False)
    except CategoryNotFoundError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    result = serialize_category(get_category_view(session, user_id, category))
    audit_write(
        session, principal, request, action="category.update", entity_type="category", entity_id=category_id,
        before=before, after=result,
    )
    session.commit()
    return result


@app.post("/categories/{category_id}/reset", response_model=CategoryRead)
def reset_category(
    request: Request,
    category_id: int,
    principal: Principal = Depends(require_write),
    session: Session = Depends(get_session),
) -> CategoryRead:
    """Restore a builtin category to its default name and keywords."""
    user_id = principal.user_id
    before = visible_category_view(session, user_id, category_id)
    if before is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
    try:
        category = reset_builtin_category(session, user_id, category_id, commit=False)
    except CategoryNotFoundError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    result = serialize_category(get_category_view(session, user_id, category))
    audit_write(
        session, principal, request, action="category.reset", entity_type="category", entity_id=category_id,
        before=before, after=result,
    )
    session.commit()
    return result


@app.delete("/categories/{category_id}")
def delete_category(
    request: Request,
    category_id: int,
    principal: Principal = Depends(require_write),
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Delete a custom category; its expenses fall back to the general one."""
    user_id = principal.user_id
    before = visible_category_view(session, user_id, category_id)
    if before is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
    changes: list[dict[str, object]] = []
    try:
        reassigned = delete_custom_category(session, user_id, category_id, changes, commit=False)
    except CategoryNotFoundError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    audit_write(
        session, principal, request, action="category.delete", entity_type="category", entity_id=category_id,
        before=before, after={"changes": changes},
    )
    audit_moves(session, principal, request, changes, "category.delete")
    session.commit()
    return JSONResponse(content={"msg": "OK", "reassigned_expenses": reassigned})


# --- Transactions -----------------------------------------------------------
#
# Expenses and transferences share the same shape of endpoints: list with
# filters, get one, create, partial update, soft delete and restore. Every write
# stages an audit entry that commits in the same transaction as the change.


MAX_OFFSET = 1_000_000


def _like_pattern(text: str) -> str:
    """Match ``text`` literally inside a LIKE pattern."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _transaction_filters(
    model: type[DBExpense] | type[DBTransference],
    text_column: object,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    category_id: int | None = None,
    q: str | None = None,
) -> list[object]:
    clauses: list[object] = []
    if since is not None:
        clauses.append(model.date >= since)
    if until is not None:
        clauses.append(model.date < until)
    if category_id is not None:
        clauses.append(model.category_id == category_id)
    if q:
        clauses.append(col(text_column).ilike(_like_pattern(q), escape="\\"))
    return clauses


def _require_category(session: Session, category_id: int, user_id: int) -> Category:
    category = get_visible_category(session, category_id, user_id)
    if category is None or category.id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
    return category


def _get_expense(session: Session, user_id: int, expense_id: int, *, deleted: bool = False) -> DBExpense:
    query = select(DBExpense).where(DBExpense.user_id == user_id, DBExpense.id == expense_id)
    query = query.where(col(DBExpense.deleted_at).is_not(None) if deleted else col(DBExpense.deleted_at).is_(None))
    expense = session.exec(query).first()
    if not expense:
        raise HTTPException(detail=f"Expense not found: {expense_id}", status_code=status.HTTP_404_NOT_FOUND)
    return expense


def _get_transference(session: Session, user_id: int, transference_id: int, *, deleted: bool = False) -> DBTransference:
    query = select(DBTransference).where(DBTransference.user_id == user_id, DBTransference.id == transference_id)
    query = query.where(
        col(DBTransference.deleted_at).is_not(None) if deleted else col(DBTransference.deleted_at).is_(None)
    )
    transference = session.exec(query).first()
    if not transference:
        raise HTTPException(detail=f"Transference not found: {transference_id}", status_code=status.HTTP_404_NOT_FOUND)
    return transference


def _read_expense(session: Session, user_id: int, expense: DBExpense) -> ExpenseRead:
    category = session.get(Category, expense.category_id)
    assert category is not None
    return serialize_expense(expense, category, get_category_name_overrides(session, user_id))


def _read_transference(session: Session, user_id: int, transference: DBTransference) -> TransferenceRead:
    category = session.get(Category, transference.category_id)
    assert category is not None
    return serialize_transference(transference, category, get_category_name_overrides(session, user_id))


@app.get("/expenses", response_model=list[ExpenseRead])
def get_expenses(
    principal: Principal = Depends(require_read),
    session: Session = Depends(get_session),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
    since: datetime | None = Query(default=None, description="Only expenses on or after this date"),
    until: datetime | None = Query(default=None, description="Only expenses before this date"),
    category_id: int | None = Query(default=None),
    q: str | None = Query(default=None, max_length=100, description="Case-insensitive match on commerce"),
) -> list[ExpenseRead]:
    """Get expenses for the current user, most recent first."""
    user_id = principal.user_id
    filters = _transaction_filters(
        DBExpense, DBExpense.commerce, since=since, until=until, category_id=category_id, q=q
    )
    expenses = session.exec(
        select(DBExpense, Category)
        .join(Category, DBExpense.category_id == Category.id)
        .where(DBExpense.user_id == user_id, col(DBExpense.deleted_at).is_(None), *filters)
        .order_by(col(DBExpense.date).desc(), col(DBExpense.id).desc())
        .limit(limit)
        .offset(offset)
    ).all()
    name_overrides = get_category_name_overrides(session, user_id)
    return [serialize_expense(expense, category, name_overrides) for expense, category in expenses]


@app.get("/expenses/{id}", response_model=ExpenseRead)
def get_expense(
    id: int, principal: Principal = Depends(require_read), session: Session = Depends(get_session)
) -> ExpenseRead:
    return _read_expense(session, principal.user_id, _get_expense(session, principal.user_id, id))


@app.post("/expenses", response_model=ExpenseRead, status_code=status.HTTP_201_CREATED)
def create_expense(
    request: Request,
    expense_data: ExpenseCreate,
    principal: Principal = Depends(require_write),
    session: Session = Depends(get_session),
) -> ExpenseRead:
    """Create a new expense for the current user."""
    user_id = principal.user_id
    category = _require_category(session, expense_data.category_id, user_id)

    new_expense = DBExpense(
        user_id=user_id,
        commerce=expense_data.commerce,
        amount=expense_data.amount,
        currency=expense_data.currency,
        category_id=category.id,  # type: ignore[arg-type]
        date=expense_data.date if expense_data.date else datetime.now(UTC),
        description=expense_data.description,
    )
    session.add(new_expense)
    session.flush()
    session.refresh(new_expense)  # snapshot what the DB stored, not what was sent
    result = _read_expense(session, user_id, new_expense)
    audit_write(
        session, principal, request, action="expense.create", entity_type="expense", entity_id=new_expense.id,
        after=result,
    )
    session.commit()
    return result


@app.patch("/expenses/{id}", response_model=ExpenseRead)
def update_expense(
    request: Request,
    id: int,
    expense_data: ExpenseUpdate,
    principal: Principal = Depends(require_write),
    session: Session = Depends(get_session),
) -> ExpenseRead:
    """Partially update an expense: only the fields sent change."""
    user_id = principal.user_id
    expense = _get_expense(session, user_id, id)
    before = _read_expense(session, user_id, expense)
    changes = expense_data.model_dump(exclude_unset=True)
    if changes.get("category_id") is not None:
        _require_category(session, changes["category_id"], user_id)
    for key, value in changes.items():
        if value is None and key != "description":
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"'{key}' cannot be null")
        setattr(expense, key, value)
    session.add(expense)
    session.flush()
    session.refresh(expense)
    result = _read_expense(session, user_id, expense)
    audit_write(
        session, principal, request, action="expense.update", entity_type="expense", entity_id=id,
        before=before, after=result,
    )
    session.commit()
    return result


@app.delete("/expenses/{id}")
def delete_expense(
    request: Request,
    id: int,
    principal: Principal = Depends(require_write),
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Soft-delete an expense; it can be restored with POST /expenses/{id}/restore."""
    user_id = principal.user_id
    expense = _get_expense(session, user_id, id)
    before = _read_expense(session, user_id, expense)
    expense.deleted_at = datetime.now(UTC)
    session.add(expense)
    audit_write(
        session, principal, request, action="expense.delete", entity_type="expense", entity_id=id, before=before
    )
    session.commit()
    return JSONResponse(content={"msg": "OK"})


@app.post("/expenses/{id}/restore", response_model=ExpenseRead)
def restore_expense(
    request: Request,
    id: int,
    principal: Principal = Depends(require_write),
    session: Session = Depends(get_session),
) -> ExpenseRead:
    """Undo a soft delete."""
    user_id = principal.user_id
    expense = _get_expense(session, user_id, id, deleted=True)
    expense.deleted_at = None
    session.add(expense)
    session.flush()
    session.refresh(expense)
    result = _read_expense(session, user_id, expense)
    audit_write(
        session, principal, request, action="expense.restore", entity_type="expense", entity_id=id, after=result
    )
    session.commit()
    return result


@app.get("/transferences", response_model=list[TransferenceRead])
def get_transferences(
    principal: Principal = Depends(require_read),
    session: Session = Depends(get_session),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
    since: datetime | None = Query(default=None, description="Only transferences on or after this date"),
    until: datetime | None = Query(default=None, description="Only transferences before this date"),
    category_id: int | None = Query(default=None),
    q: str | None = Query(default=None, max_length=100, description="Case-insensitive match on recipient"),
) -> list[TransferenceRead]:
    """Get transferences for the current user, most recent first."""
    user_id = principal.user_id
    filters = _transaction_filters(
        DBTransference, DBTransference.recipient, since=since, until=until, category_id=category_id, q=q
    )
    transferences = session.exec(
        select(DBTransference, Category)
        .join(Category, DBTransference.category_id == Category.id)
        .where(DBTransference.user_id == user_id, col(DBTransference.deleted_at).is_(None), *filters)
        .order_by(col(DBTransference.date).desc(), col(DBTransference.id).desc())
        .limit(limit)
        .offset(offset)
    ).all()
    name_overrides = get_category_name_overrides(session, user_id)
    return [
        serialize_transference(transference, category, name_overrides)
        for transference, category in transferences
    ]


@app.get("/transferences/{id}", response_model=TransferenceRead)
def get_transference(
    id: int, principal: Principal = Depends(require_read), session: Session = Depends(get_session)
) -> TransferenceRead:
    return _read_transference(session, principal.user_id, _get_transference(session, principal.user_id, id))


@app.post("/transferences", response_model=TransferenceRead, status_code=status.HTTP_201_CREATED)
def create_transference(
    request: Request,
    transference_data: TransferenceCreate,
    principal: Principal = Depends(require_write),
    session: Session = Depends(get_session),
) -> TransferenceRead:
    """Record a transference by hand."""
    user_id = principal.user_id
    category = _require_category(session, transference_data.category_id, user_id)
    transference = DBTransference(
        user_id=user_id,
        recipient=transference_data.recipient,
        amount=transference_data.amount,
        currency=transference_data.currency,
        category_id=category.id,  # type: ignore[arg-type]
        date=transference_data.date if transference_data.date else datetime.now(UTC),
        description=transference_data.description,
    )
    session.add(transference)
    session.flush()
    session.refresh(transference)
    result = _read_transference(session, user_id, transference)
    audit_write(
        session, principal, request, action="transference.create", entity_type="transference",
        entity_id=transference.id, after=result,
    )
    session.commit()
    return result


@app.patch("/transferences/{id}", response_model=TransferenceRead)
def update_transference(
    request: Request,
    id: int,
    transference_data: TransferenceUpdate,
    principal: Principal = Depends(require_write),
    session: Session = Depends(get_session),
) -> TransferenceRead:
    """Partially update a transference: only the fields sent change."""
    user_id = principal.user_id
    transference = _get_transference(session, user_id, id)
    before = _read_transference(session, user_id, transference)
    changes = transference_data.model_dump(exclude_unset=True)
    if changes.get("category_id") is not None:
        _require_category(session, changes["category_id"], user_id)
    for key, value in changes.items():
        if value is None and key != "description":
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"'{key}' cannot be null")
        setattr(transference, key, value)
    session.add(transference)
    session.flush()
    session.refresh(transference)
    result = _read_transference(session, user_id, transference)
    audit_write(
        session, principal, request, action="transference.update", entity_type="transference", entity_id=id,
        before=before, after=result,
    )
    session.commit()
    return result


@app.delete("/transferences/{id}")
def delete_transference(
    request: Request,
    id: int,
    principal: Principal = Depends(require_write),
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Soft-delete a transference; restore it with POST /transferences/{id}/restore."""
    user_id = principal.user_id
    transference = _get_transference(session, user_id, id)
    before = _read_transference(session, user_id, transference)
    transference.deleted_at = datetime.now(UTC)
    session.add(transference)
    audit_write(
        session, principal, request, action="transference.delete", entity_type="transference", entity_id=id,
        before=before,
    )
    session.commit()
    return JSONResponse(content={"msg": "OK"})


@app.post("/transferences/{id}/restore", response_model=TransferenceRead)
def restore_transference(
    request: Request,
    id: int,
    principal: Principal = Depends(require_write),
    session: Session = Depends(get_session),
) -> TransferenceRead:
    """Undo a soft delete."""
    user_id = principal.user_id
    transference = _get_transference(session, user_id, id, deleted=True)
    transference.deleted_at = None
    session.add(transference)
    session.flush()
    session.refresh(transference)
    result = _read_transference(session, user_id, transference)
    audit_write(
        session, principal, request, action="transference.restore", entity_type="transference", entity_id=id,
        after=result,
    )
    session.commit()
    return result


@app.get("/summary")
def get_summary(
    principal: Principal = Depends(require_read),
    session: Session = Depends(get_session),
    since: datetime | None = Query(default=None),
    until: datetime | None = Query(default=None),
) -> JSONResponse:
    """Totals per category and currency over a date range, for expenses and transferences."""
    user_id = principal.user_id
    name_overrides = get_category_name_overrides(session, user_id)

    def totals(model: type[DBExpense] | type[DBTransference], text_column) -> list[dict[str, object]]:  # noqa: ANN001
        filters = _transaction_filters(model, text_column, since=since, until=until)
        rows = session.exec(
            select(Category, model.currency, func.sum(model.amount), func.count())
            .join(Category, model.category_id == Category.id)
            .where(model.user_id == user_id, col(model.deleted_at).is_(None), *filters)
            .group_by(Category.id, model.currency)
            .order_by(func.sum(model.amount).desc())
        ).all()
        return [
            {
                "category_id": category.id,
                "category_slug": category.slug,
                "category_name": category_display_name(category, name_overrides),
                "currency": currency.value if hasattr(currency, "value") else str(currency).lower(),
                "total": float(total or 0),
                "count": int(count),
            }
            for category, currency, total, count in rows
        ]

    return JSONResponse(
        content={
            "since": since.isoformat() if since else None,
            "until": until.isoformat() if until else None,
            "expenses": totals(DBExpense, DBExpense.commerce),
            "transferences": totals(DBTransference, DBTransference.recipient),
        }
    )


# --- Audit log and API keys -------------------------------------------------


@app.get("/audit", response_model=list[AuditLogRead])
def get_audit_log(
    principal: Principal = Depends(require_read),
    session: Session = Depends(get_session),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
    action: str | None = Query(default=None, description="e.g. expense.update"),
    entity_type: str | None = Query(default=None, description="expense, transference, category, api_key, user"),
    entity_id: int | None = Query(default=None),
    api_key_id: int | None = Query(default=None),
) -> list[AuditLogRead]:
    """The user's audit trail, newest first. Read-only: there is no way to edit it."""
    entries = audit.list_entries(
        session,
        principal.user_id,
        limit=limit,
        offset=offset,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        api_key_id=api_key_id,
    )
    # Keys (and the agents behind them) do not get browsing IPs and user agents.
    include_client = principal.api_key is None
    return [audit.to_read(entry, include_client=include_client) for entry in entries]


MAX_ACTIVE_API_KEYS = 20


def serialize_api_key(api_key: ApiKey) -> ApiKeyRead:
    assert api_key.id is not None
    return ApiKeyRead(
        id=api_key.id,
        name=api_key.name,
        prefix=api_key.prefix,
        scopes=sorted(api_key.scope_set()),
        created_at=api_key.created_at,
        last_used_at=api_key.last_used_at,
        expires_at=api_key.expires_at,
        revoked_at=api_key.revoked_at,
    )


@app.get("/api-keys", response_model=list[ApiKeyRead])
def list_api_keys(
    principal: Principal = Depends(require_session),
    session: Session = Depends(get_session),
) -> list[ApiKeyRead]:
    keys = session.exec(
        select(ApiKey).where(ApiKey.user_id == principal.user_id).order_by(col(ApiKey.created_at).desc())
    ).all()
    return [serialize_api_key(key) for key in keys]


@app.post("/api-keys", response_model=ApiKeyCreated, status_code=status.HTTP_201_CREATED)
def create_api_key(
    request: Request,
    key_data: ApiKeyCreate,
    principal: Principal = Depends(require_session),
    session: Session = Depends(get_session),
) -> ApiKeyCreated:
    """Mint a key. The full key is in this response only; it is never shown again."""
    name = key_data.name.strip()
    if not name:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Name is required")
    scopes = set(key_data.scopes)
    if not scopes or not scopes <= VALID_SCOPES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Scopes must be a non-empty subset of {sorted(VALID_SCOPES)}",
        )
    # Writing without reading is not useful and makes the audit harder to follow.
    scopes.add(SCOPE_READ)

    now = datetime.now(UTC)
    active = session.exec(
        select(func.count()).select_from(ApiKey).where(
            ApiKey.user_id == principal.user_id,
            col(ApiKey.revoked_at).is_(None),
            or_(col(ApiKey.expires_at).is_(None), col(ApiKey.expires_at) > now),
        )
    ).one()
    if active >= MAX_ACTIVE_API_KEYS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=f"At most {MAX_ACTIVE_API_KEYS} active keys; revoke one first"
        )

    generated = generate_api_key()
    api_key = ApiKey(
        user_id=principal.user_id,
        name=name,
        prefix=generated.prefix,
        key_hash=generated.key_hash,
        scopes=" ".join(sorted(scopes)),
        created_at=now,
        expires_at=now + timedelta(days=key_data.expires_in_days) if key_data.expires_in_days else None,
    )
    session.add(api_key)
    session.flush()
    read = serialize_api_key(api_key)
    audit_write(
        session, principal, request, action="api_key.create", entity_type="api_key", entity_id=api_key.id, after=read
    )
    session.commit()
    return ApiKeyCreated(**read.model_dump(), key=generated.key)


@app.delete("/api-keys/{key_id}", response_model=ApiKeyRead)
def revoke_api_key(
    request: Request,
    key_id: int,
    principal: Principal = Depends(require_session),
    session: Session = Depends(get_session),
) -> ApiKeyRead:
    """Revoke a key. The row is kept so audit entries still point at it."""
    api_key = session.exec(select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == principal.user_id)).first()
    if api_key is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found")
    if api_key.revoked_at is None:
        before = serialize_api_key(api_key)
        api_key.revoked_at = datetime.now(UTC)
        session.add(api_key)
        session.flush()
        audit_write(
            session, principal, request, action="api_key.revoke", entity_type="api_key", entity_id=key_id,
            before=before, after=serialize_api_key(api_key),
        )
        session.commit()
        session.refresh(api_key)
    return serialize_api_key(api_key)


@app.get("/google-authorize")
def auth_google() -> RedirectResponse:
    state = google_oauth.generate_oauth_state()
    client = google_oauth.GoogleClient()
    auth_url, returned_state, code_verifier = client.authorize_oauth2(state=state)
    google_oauth.store_oauth_state(redis_client, returned_state, code_verifier)
    return RedirectResponse(auth_url)


def verify_google_id_token(raw_id_token: str | list[str] | None) -> str:
    """Verify a Google id_token and return the verified, email-verified email.

    Raises HTTPException(400) if the token is missing, fails signature/audience
    verification, the email is not verified, or the email claim is absent.
    """
    if not raw_id_token:
        raise HTTPException(status_code=400, detail="Missing id_token from Google")
    if not isinstance(raw_id_token, str):
        raise HTTPException(status_code=400, detail="Invalid id_token from Google")

    try:
        decoded = google_id_token.verify_oauth2_token(
            raw_id_token,
            google.auth.transport.requests.Request(),
            google_oauth.CLIENT_ID,
            clock_skew_in_seconds=10,
        )
    except (GoogleAuthError, ValueError) as exc:
        logger.exception("Google id_token verification failed")
        raise HTTPException(status_code=400, detail="Invalid Google token") from exc

    if decoded.get("email_verified") is not True:
        raise HTTPException(status_code=400, detail="Google email is not verified")

    email = decoded.get("email")
    if not email:
        raise HTTPException(status_code=400, detail="Email not present in Google token")
    return str(email)


@app.get("/google_oauth2callback")
def google_callback(
    request: Request,
    state: str,
    error: str | None = None,
    session: Session = Depends(get_session),
) -> Response:
    if error:
        logger.error("OAuth error: %s", error)
        raise HTTPException(status_code=400, detail=error)

    oauth_state = google_oauth.consume_oauth_state(state, redis_client) if state else None
    if not state or oauth_state is None:
        logger.debug("Invalid state: %s", state)
        raise HTTPException(status_code=400, detail="Invalid state parameter")

    client = google_oauth.GoogleClient()
    authorization_url = str(request.url)
    try:
        credentials_dict = client.get_credentials(
            state,
            authorization_url,
            code_verifier=oauth_state.get("code_verifier"),
        )
    except OAuth2Error as exc:
        logger.exception("OAuth token exchange failed")
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    email = verify_google_id_token(credentials_dict.get("id_token"))
    user = session.exec(select(User).where(User.email == email)).first()

    granted_scopes = credentials_dict.get("granted_scopes") or []
    gmail_granted = "https://www.googleapis.com/auth/gmail.readonly" in granted_scopes

    if not user:
        user = User(username=email, email=email)
        session.add(user)
        session.commit()
        session.refresh(user)

    save_credentials(user, credentials_dict, session)

    sub = {"sub": str(require_user_id(user))}
    access = Token.create_access_token(sub)
    refresh = Token.create_refresh_token(sub)
    # Gmail API polling is disabled by default; ingestion happens via forwarding.
    scan_status = "skipped_scope"
    if GMAIL_POLLING_ENABLED and gmail_granted:
        try:
            get_user_messages.delay(user.id)
            scan_status = "queued"
        except Exception:
            logger.exception("Unable to queue post-login scan for user %s", user.username)
            scan_status = "queue_error"

    response = RedirectResponse(f"{WEB_ADDRESS if DEBUG else ''}/dashboard?gmail_scan={scan_status}")
    set_access_cookie(response, access)
    set_refresh_cookie(response, refresh)

    return response


@app.get("/session", response_model=dict, status_code=status.HTTP_200_OK)
def validate_session(_user: User = Depends(get_current_user)) -> dict[str, str]:
    return {"msg": "OK"}


@app.post("/refresh", response_model=dict)
async def refresh_token(
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> dict[str, str]:
    """Refresh access token using refresh token from cookie."""
    refresh_token = request.cookies.get(REFRESH_TOKEN_KEY)
    if not refresh_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token not found")

    new_access = await Token.refresh_access_token(refresh_token, session)
    set_access_cookie(response, new_access)

    return {}


def save_credentials(user: User, credentials: dict[str, str | list[str] | None], session: Session) -> None:
    logger.debug("Saving credentials to user: %s", user.username)

    # Prepare new credential data

    new_cred_data = {
        "user_id": user.id,
        "user": user,
        "token": encrypt(str(credentials.get("token", ""))),
        "refresh_token": encrypt(str(credentials.get("refresh_token", ""))),
        "token_uri": str(credentials.get("token_uri", "")),
        "client_id": str(credentials.get("client_id", "")),
        "scopes_json": json.dumps(credentials.get("scopes", [])),
        "granted_scopes_json": json.dumps(credentials.get("granted_scopes", [])),
        "expiry": datetime.fromisoformat(str(credentials["expiry"])) if credentials.get("expiry") else None,
        "id_token": encrypt(str(credentials.get("id_token"))) if credentials.get("id_token") else None,
        "is_valid": True,
    }

    # Check for existing credentials
    existing_cred = session.exec(select(UserGoogleCredential).where(UserGoogleCredential.user_id == user.id)).first()

    if existing_cred:
        logger.debug("Updating existing credentials for user: %s", user.username)
        for key, value in new_cred_data.items():
            if key != "user":  # Skip relationship field update to avoid conflicts
                setattr(existing_cred, key, value)
        session.add(existing_cred)
    else:
        logger.debug("Creating new credentials for user: %s", user.username)
        new_cred = UserGoogleCredential(**new_cred_data)
        session.add(new_cred)

    session.commit()
