import os
from datetime import datetime, UTC
import json
from typing import Annotated, Any, ClassVar, Optional

from google.oauth2.credentials import Credentials
from db.service import get_session
from utils.logger import get_logger

from pydantic import EmailStr, field_validator
from pydantic import Field as PydField
from pydantic import StringConstraints
from sqlmodel import Field, Relationship, SQLModel, select, or_, Text, Column
from parsers.base import Currency

from pwdlib import PasswordHash

pwd_context = PasswordHash.recommended()
logger = get_logger()


def minimum_date_factory() -> datetime:
    """Default to now - new users won't fetch historical emails."""
    return datetime.now(UTC)


class User(SQLModel, table=True):
    __tablename__ = "users"
    id: int | None = Field(default=None, primary_key=True)
    username: str = Field(unique=True, index=True)
    password: str | None = Field(default=None)
    email: EmailStr = Field(unique=True, index=True)
    bank: str = Field(default="banco_chile")
    last_update: datetime = Field(default_factory=minimum_date_factory)
    # Per-user inbound forwarding token. Address is u-<ingest_token>@in.<domain>.
    # Generated lazily on first request to GET /ingest/address.
    ingest_token: str | None = Field(default=None, unique=True, index=True)
    google_credentials: Optional["UserGoogleCredential"] = Relationship(back_populates="user")

    @staticmethod
    def generate_ingest_token() -> str:
        """Short, URL-safe, lowercased token for the per-user ingest address."""
        import secrets

        return secrets.token_urlsafe(8).lower()

    def set_password(self, password: str) -> None:
        self.password = pwd_context.hash(password)

    def verify_password(self, password: str) -> bool:
        if not self.password:
            return False
        return pwd_context.verify(password, self.password)

    @classmethod
    def create(cls, username: str, email: str, password: str) -> "User":
        user = cls(username=username, email=email)
        user.set_password(password)
        return user

    @classmethod
    def get_user(cls, username: str) -> "User | None":
        with next(get_session()) as session:
            return session.exec(select(User).where(or_(User.email == username, User.username == username))).first()


class UserGoogleCredential(SQLModel, table=True):
    __tablename__ = "user_google_credentials"
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id")
    user: "User" = Relationship(back_populates="google_credentials", sa_relationship_kwargs={"uselist": False})

    token: str | None = Field(default=None, sa_column=Column(Text))  # access token (optional to persist), encrypted
    refresh_token: str = Field(sa_column=Column(Text))  # long, encrypted
    token_uri: str = Field(sa_column=Column(Text))
    client_id: str = Field(sa_column=Column(Text))

    # store JSON arrays as TEXT; parse on load/save
    scopes_json: str = Field(sa_column=Column(Text))
    granted_scopes_json: str = Field(sa_column=Column(Text))

    expiry: datetime | None = None
    id_token: str | None = Field(default=None, sa_column=Column(Text))
    is_valid: bool = Field(default=True)  # False when refresh token expired/revoked

    def scopes(self) -> list[str]:
        try:
            v = json.loads(self.scopes_json)
            return v if isinstance(v, list) else []
        except Exception:
            return []

    def granted_scopes(self) -> list[str]:
        try:
            v = json.loads(self.granted_scopes_json)
            return v if isinstance(v, list) else []
        except Exception:
            return []


class Expense(SQLModel, table=True):
    __tablename__ = "expenses"
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id")
    commerce: str = Field(index=True)
    amount: float = Field()
    currency: Currency = Field(default=Currency.CLP)
    category_id: int = Field(foreign_key="categories.id", index=True)
    date: datetime = Field(default_factory=minimum_date_factory)
    description: str | None = Field(default=None)
    # Soft delete: deleted rows are hidden from every read but kept so the
    # deletion can be audited and undone.
    deleted_at: datetime | None = Field(default=None, index=True)


class Transference(SQLModel, table=True):
    __tablename__ = "transferences"
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id")
    recipient: str = Field(index=True)
    amount: float = Field()
    currency: Currency = Field(default=Currency.CLP)
    category_id: int = Field(foreign_key="categories.id", index=True)
    date: datetime = Field(default_factory=minimum_date_factory)
    description: str | None = Field(default=None)
    deleted_at: datetime | None = Field(default=None, index=True)


class ApiKey(SQLModel, table=True):
    """A long-lived credential a user mints for scripts and agents.

    Only the SHA-256 of the secret is stored. ``prefix`` is the public part of
    the key (``fin_<prefix>_<secret>``) used to find the row without scanning.
    """

    __tablename__ = "api_keys"

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    name: str
    prefix: str = Field(unique=True, index=True)
    key_hash: str
    # Space separated, e.g. "read write".
    scopes: str = Field(default="read")
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_used_at: datetime | None = Field(default=None)
    expires_at: datetime | None = Field(default=None)
    revoked_at: datetime | None = Field(default=None)

    def scope_set(self) -> set[str]:
        return set(self.scopes.split())


class AuditLog(SQLModel, table=True):
    """Append-only record of every write made through the API.

    Rows are written in the same transaction as the change they describe and
    no endpoint updates or deletes them.
    """

    __tablename__ = "audit_log"

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC), index=True)
    # "session" (browser login) or "api_key".
    actor_type: str
    api_key_id: int | None = Field(default=None, foreign_key="api_keys.id", index=True)
    action: str = Field(index=True)
    entity_type: str
    entity_id: int | None = Field(default=None)
    before: str | None = Field(default=None, sa_column=Column(Text))
    after: str | None = Field(default=None, sa_column=Column(Text))
    # Best-effort original client address (from a trusted proxy header) and the
    # address that actually connected to the app.
    ip: str | None = Field(default=None)
    peer_ip: str | None = Field(default=None)
    user_agent: str | None = Field(default=None)


class Category(SQLModel, table=True):
    __tablename__ = "categories"

    id: int | None = Field(default=None, primary_key=True)
    # If it is not associated to an user, is a global category
    user_id: int | None = Field(default=None, foreign_key="users.id", index=True)
    slug: str = Field(index=True, unique=True)
    name_en: str
    name_es: str


class CategoryPattern(SQLModel, table=True):
    __tablename__ = "category_patterns"

    id: int | None = Field(default=None, primary_key=True)
    category_id: int = Field(foreign_key="categories.id")
    # NULL for the builtin catalog rows shared by everyone. Set when the row
    # belongs to a user: their own category, or their fork of a builtin one.
    user_id: int | None = Field(default=None, foreign_key="users.id", index=True)
    pattern: str


class CategoryOverride(SQLModel, table=True):
    """Per-user customization of a global (builtin) category.

    Builtin categories are shared rows, so a user cannot edit them in place.
    An override carries the user's rename and marks whether they took over the
    keyword set; once ``patterns_overridden`` is set, only that user's
    ``CategoryPattern`` rows apply for them and the builtin ones are ignored.
    """

    __tablename__ = "category_overrides"

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    category_id: int = Field(foreign_key="categories.id", index=True)
    name: str | None = Field(default=None)
    patterns_overridden: bool = Field(default=False)


# Input bounds for anything a client (or an agent) can write. Amounts must be
# finite and positive: NaN/inf cannot be serialized back and would break reads.
MAX_AMOUNT = 1e15
MAX_NAME_LENGTH = 200
MAX_DESCRIPTION_LENGTH = 2000
MAX_PATTERNS = 200
MAX_PATTERN_LENGTH = 100

Amount = Annotated[float, PydField(gt=0, le=MAX_AMOUNT, allow_inf_nan=False)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_NAME_LENGTH)]
Description = Annotated[str, PydField(max_length=MAX_DESCRIPTION_LENGTH)]
Pattern = Annotated[str, PydField(max_length=MAX_PATTERN_LENGTH)]
Patterns = Annotated[list[Pattern], PydField(max_length=MAX_PATTERNS)]


class CategoryCreate(SQLModel):
    name: Name
    # ``pattern`` is the original single-keyword shape, kept for compatibility.
    pattern: Pattern | None = None
    patterns: Patterns | None = None


class CategoryUpdate(SQLModel):
    """Partial update: omitted fields are left untouched."""

    name: Name | None = None
    patterns: Patterns | None = None


class CategoryRead(SQLModel):
    id: int
    slug: str
    name: str
    name_en: str
    name_es: str
    is_custom: bool
    # True when the user customized this builtin category (renamed it or took
    # over its keywords), so the UI can offer "reset to defaults".
    is_modified: bool = False
    patterns: list[str] = []

    model_config: ClassVar[dict[str, Any]] = {"from_attributes": True}


class ExpenseCreate(SQLModel):
    """Model for creating a new expense via API."""

    commerce: Name
    amount: Amount
    currency: Currency = Currency.CLP
    category_id: int
    date: datetime | None = None
    description: Description | None = None


class ExpenseUpdate(SQLModel):
    """Partial update: omitted fields are left untouched."""

    commerce: Name | None = None
    amount: Amount | None = None
    currency: Currency | None = None
    category_id: int | None = None
    date: datetime | None = None
    description: Description | None = None


class TransferenceCreate(SQLModel):
    recipient: Name
    amount: Amount
    currency: Currency = Currency.CLP
    category_id: int
    date: datetime | None = None
    description: Description | None = None


class TransferenceUpdate(SQLModel):
    """Partial update: omitted fields are left untouched."""

    recipient: Name | None = None
    amount: Amount | None = None
    currency: Currency | None = None
    category_id: int | None = None
    date: datetime | None = None
    description: Description | None = None


class ApiKeyCreate(SQLModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] = ["read"]
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class ApiKeyRead(SQLModel):
    id: int
    name: str
    prefix: str
    scopes: list[str]
    created_at: datetime
    last_used_at: datetime | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None


class ApiKeyCreated(ApiKeyRead):
    # The full key. Returned exactly once, at creation.
    key: str


class AuditLogRead(SQLModel):
    id: int
    created_at: datetime
    actor_type: str
    api_key_id: int | None = None
    action: str
    entity_type: str
    entity_id: int | None = None
    before: Any | None = None
    after: Any | None = None
    ip: str | None = None
    peer_ip: str | None = None
    user_agent: str | None = None


class ExpenseRead(SQLModel):
    id: int
    user_id: int
    commerce: str
    amount: float
    currency: Currency
    category_id: int
    category_slug: str
    category_name: str
    category_is_custom: bool
    date: datetime
    description: str | None = None


class TransferenceRead(SQLModel):
    id: int
    user_id: int
    recipient: str
    amount: float
    currency: Currency
    # Kept for API compatibility: same value as ``category_slug``.
    category: str
    category_id: int
    category_slug: str
    category_name: str
    category_is_custom: bool = False
    date: datetime
    description: str | None = None


class UserCreate(SQLModel):
    username: str
    email: EmailStr
    password: str
    bank: str = "banco_chile"

    @field_validator("password")
    @classmethod
    def password_strength(cls, v: str) -> str:
        min_len = 8
        if len(v) < min_len:
            msg = "Password must be at least 8 characters"
            raise ValueError(msg)
        return v


class UserUpdate(SQLModel):
    """Model for updating user profile."""

    username: str | None = None
    bank: str | None = None


class UserLogin(SQLModel):
    username: str | None = None
    email: EmailStr | None = None
    password: str

    @field_validator("username", "email")
    @classmethod
    def validate_user_identifier(cls, v: str, values: dict[str, str]) -> str:
        # Ensure at least one identifier is provided
        if not v and not values.get("email") and not values.get("username"):
            msg = "Either email or username must be provided"
            raise ValueError(msg)
        return v


class UserResponse(SQLModel):
    id: int
    username: str
    email: EmailStr
    last_update: datetime
    has_google_credentials: bool = False
    is_google_credentials_valid: bool = False

    model_config: ClassVar[dict[str, Any]] = {"from_attributes": True}


class UserLoginResponse(SQLModel):
    user: UserResponse


class UpdateError(Exception):
    def __init__(self, *args: object) -> None:
        super().__init__(*args)


def update_or_create_user(user_data: User) -> None:
    from db.service import get_session

    with next(get_session()) as session:
        # Check if user exists
        statement = select(User).where(User.email == user_data.email)
        existing_user = session.exec(statement).first()

        if existing_user:
            # Update existing user
            for key, val in user_data.__dict__.items():
                if key != "_sa_instance_state" and hasattr(existing_user, key):
                    setattr(existing_user, key, val)
            logger.info("Updated user: %s", user_data.email)
        else:
            # Create new user
            session.add(user_data)
            logger.info("Created user: %s", user_data.email)

        session.commit()


def _normalize_scopes(scopes_val: list | str | None) -> list[str]:
    import json

    if scopes_val is None:
        return []
    if isinstance(scopes_val, list):
        return [s for s in scopes_val if isinstance(s, str)]
    if isinstance(scopes_val, str):
        # Try JSON first; if not JSON, try comma-splitting; finally treat as single scope
        try:
            v = json.loads(scopes_val)
            if isinstance(v, list):
                return [s for s in v if isinstance(s, str)]
        except Exception:
            logger.error("Cannot load scopes from json, trying to load as string")
        if "," in scopes_val:
            return [s.strip() for s in scopes_val.split(",") if s.strip()]
        return [scopes_val.strip()]
    return []


def rebuild_credentials(credentials: dict[str, Any] | UserGoogleCredential) -> Credentials:
    if isinstance(credentials, UserGoogleCredential) and not credentials.is_valid:
        raise ValueError("Credentials are marked as invalid")

    def _to_naive_utc(dt: datetime | None) -> datetime | None:
        """Convert datetime to naive UTC for Google's auth library compatibility.

        Google's auth library compares expiry against _helpers.utcnow() which
        returns a naive datetime. We must provide a naive UTC datetime to avoid
        'can't compare offset-naive and offset-aware datetimes' errors.
        """
        if not dt:
            return None
        if dt.tzinfo is None:
            # Already naive, assume it's UTC
            return dt
        # Convert to UTC and strip tzinfo for naive comparison
        return dt.astimezone(UTC).replace(tzinfo=None)

    def _to_scopes(sc: str | None) -> list[str] | None:
        if not sc:
            return None
        if isinstance(sc, str):
            # accept comma/space separated
            parts = [s for s in (p.strip() for p in sc.replace(",", " ").split()) if s]
            return parts or None
        return None

    token_uri = getattr(credentials, "token_uri", None) or "https://oauth2.googleapis.com/token"
    client_id = getattr(credentials, "client_id", None) or os.environ.get("GOOGLE_CLIENT")
    client_secret = getattr(credentials, "client_secret", None) or os.environ.get("GOOGLE_SECRET")
    refresh_token = getattr(credentials, "refresh_token", None)
    token = getattr(credentials, "token", None)
    sc_attr = getattr(credentials, "scopes", None)
    scopes = _to_scopes(sc_attr or getattr(credentials, "granted_scopes", None))
    id_token = getattr(credentials, "id_token", None)

    # Stored credentials persist token/refresh_token/id_token encrypted at rest.
    if isinstance(credentials, UserGoogleCredential):
        from utils.crypto import decrypt

        refresh_token = decrypt(refresh_token)
        token = decrypt(token)
        id_token = decrypt(id_token)
    expiry = _to_naive_utc(getattr(credentials, "expiry", None))

    missing = [
        name
        for name, val in [
            ("refresh_token", refresh_token),
            ("client_id", client_id),
            ("client_secret", client_secret),
            ("token_uri", token_uri),
        ]
        if not val
    ]
    if missing:
        msg = f"Missing OAuth fields for refresh: {', '.join(missing)}"
        raise ValueError(msg)

    return Credentials(
        token=token,
        refresh_token=refresh_token,
        token_uri=token_uri,
        client_id=client_id,
        client_secret=client_secret,
        scopes=scopes,
        id_token=id_token,
        expiry=expiry,
    )
