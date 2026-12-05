"""Who is calling, and what they may do.

A request is authenticated either by the browser session cookie (full access)
or by an API key sent as ``Authorization: Bearer fin_<prefix>_<secret>``
(access limited to the key's scopes). Endpoints declare what they need with
``require_read`` / ``require_write``; account-level endpoints (minting keys,
profile changes) use ``require_session`` so a leaked key cannot escalate.
"""

import hashlib
import hmac
import ipaddress
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from fastapi import Depends, Request, Response, status
from fastapi.exceptions import HTTPException
from sqlmodel import Session, select

from api.jwt import bearer_scheme, get_current_user
from db.models import ApiKey, User
from db.service import get_session
from utils import config
from utils.logger import get_logger

logger = get_logger()

KEY_PREFIX = "fin_"
SCOPE_READ = "read"
SCOPE_WRITE = "write"
VALID_SCOPES = frozenset({SCOPE_READ, SCOPE_WRITE})
# Avoid a DB write on every request: refresh ``last_used_at`` at most this often.
LAST_USED_RESOLUTION = timedelta(minutes=1)


@dataclass(frozen=True)
class Principal:
    user: User
    api_key: ApiKey | None = None
    scopes: frozenset[str] = field(default=VALID_SCOPES)

    @property
    def user_id(self) -> int:
        if self.user.id is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Authenticated user is invalid"
            )
        return self.user.id

    @property
    def actor_type(self) -> str:
        return "api_key" if self.api_key else "session"

    @classmethod
    def from_session(cls, user: User) -> "Principal":
        return cls(user=user)


@dataclass(frozen=True)
class GeneratedKey:
    key: str
    prefix: str
    key_hash: str


def hash_secret(secret: str) -> str:
    # Keys carry 256 bits of randomness, so a fast hash is enough: there is
    # nothing to brute force, unlike a password.
    return hashlib.sha256(secret.encode()).hexdigest()


def generate_api_key() -> GeneratedKey:
    prefix = secrets.token_hex(6)
    secret = secrets.token_urlsafe(32)
    return GeneratedKey(key=f"{KEY_PREFIX}{prefix}_{secret}", prefix=prefix, key_hash=hash_secret(secret))


def _split_key(raw: str) -> tuple[str, str] | None:
    if not raw.startswith(KEY_PREFIX):
        return None
    prefix, sep, secret = raw[len(KEY_PREFIX) :].partition("_")
    if not sep or not prefix or not secret:
        return None
    return prefix, secret


def authenticate_api_key(session: Session, raw: str, now: datetime | None = None) -> ApiKey | None:
    """Return the active key matching ``raw``, or None."""
    parts = _split_key(raw)
    if parts is None:
        return None
    prefix, secret = parts
    api_key = session.exec(select(ApiKey).where(ApiKey.prefix == prefix)).first()
    if api_key is None:
        return None
    if not hmac.compare_digest(api_key.key_hash, hash_secret(secret)):
        return None
    now = now or datetime.now(UTC)
    if api_key.revoked_at is not None:
        return None
    if api_key.expires_at is not None and _aware(api_key.expires_at) <= now:
        return None
    return api_key


def _aware(value: datetime) -> datetime:
    # SQLite (tests) drops tzinfo; treat naive values as UTC.
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _touch(session: Session, api_key: ApiKey, now: datetime) -> None:
    if api_key.last_used_at is None or now - _aware(api_key.last_used_at) >= LAST_USED_RESOLUTION:
        api_key.last_used_at = now
        session.add(api_key)
        session.commit()
        session.refresh(api_key)


def _parse_ip(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value.split(",")[0].strip()))
    except ValueError:
        return None


def _in_networks(host: str | None, cidrs: list[str]) -> bool:
    address = _parse_ip(host)
    if address is None:
        return False
    ip = ipaddress.ip_address(address)
    for cidr in cidrs:
        try:
            if ip in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            logger.warning("Ignoring invalid TRUSTED_PROXY_CIDRS entry %r", cidr)
    return False


def client_ips(request: Request) -> tuple[str | None, str | None]:
    """``(client_ip, peer_ip)`` for the audit log.

    ``peer_ip`` is whoever connected to the app. ``client_ip`` is the original
    client taken from ``TRUSTED_PROXY_IP_HEADER`` when the peer is a trusted
    proxy and the value is a valid IP, else the peer. Off by default.
    """
    peer = request.client.host if request.client else None
    if config.TRUSTED_PROXY_IP_HEADER and _in_networks(peer, config.TRUSTED_PROXY_CIDRS):
        forwarded = _parse_ip(request.headers.get(config.TRUSTED_PROXY_IP_HEADER))
        if forwarded:
            return forwarded, peer
    return peer, peer


def client_ip(request: Request) -> str | None:
    return client_ips(request)[0]


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("Authorization")
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


async def get_principal(
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> Principal:
    token = _bearer_token(request)
    if token is not None:
        api_key = authenticate_api_key(session, token)
        if api_key is None:
            logger.warning("Rejected API key from %s", client_ip(request))
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired API key",
                headers={"WWW-Authenticate": "Bearer"},
            )
        user = session.get(User, api_key.user_id)
        if user is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired API key")
        _touch(session, api_key, datetime.now(UTC))
        return Principal(user=user, api_key=api_key, scopes=frozenset(api_key.scope_set() & VALID_SCOPES))

    creds = await bearer_scheme(request)
    user = await get_current_user(request, response, creds, session)  # type: ignore[arg-type]
    return Principal.from_session(user)


def _require(scope: str):  # noqa: ANN202
    def dependency(principal: Principal = Depends(get_principal)) -> Principal:
        if scope not in principal.scopes:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"API key lacks the '{scope}' scope")
        return principal

    return dependency


require_read = _require(SCOPE_READ)
require_write = _require(SCOPE_WRITE)


def require_session(principal: Principal = Depends(get_principal)) -> Principal:
    """Only a logged-in browser session, never an API key."""
    if principal.api_key is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This endpoint is not available to API keys")
    return principal
