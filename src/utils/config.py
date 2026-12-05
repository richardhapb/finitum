import os
import pytz

DEBUG = os.getenv("DEBUG", "false") == "true"
REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_URL = os.getenv("REDIS_URL", "redis://$REDIS_HOST:$REDIS_PORT/0")
REFRESH_TOKEN_KEY = os.getenv("REFRESH_TOKEN_KEY", "refresh_token")
ACCESS_TOKEN_KEY = os.getenv("ACCESS_TOKEN_KEY", "access_token")
SECRET_KEY = os.getenv("SECRET_KEY", "insecure-secret")
CREDENTIALS_ENCRYPTION_KEY = os.getenv("CREDENTIALS_ENCRYPTION_KEY", "")
WEB_ADDRESS = os.getenv("WEB_ADDRESS", "http://localhost:5173")
APP_NAME = "finitum"
TZ = pytz.timezone("America/Santiago")

# Inbound forwarding ingestion (Phase 2).
# Full mail domain for per-user ingest addresses: u-<token>@<INGEST_DOMAIN>.
# Use the apex (e.g. finitum.app) with Cloudflare Email Routing on the apex.
INGEST_DOMAIN = os.getenv("INGEST_DOMAIN", "finitum.app")
# Shared secret used to HMAC-sign the inbound webhook body (set on the CF worker too).
INGEST_WEBHOOK_SECRET = os.getenv("INGEST_WEBHOOK_SECRET", "")
# Legacy Gmail API polling path. Disabled by default now that forwarding ingestion exists.
GMAIL_POLLING_ENABLED = os.getenv("GMAIL_POLLING_ENABLED", "false") == "true"

# Audit log client IP. The address that connects to the app is always recorded
# (``peer_ip``). Set TRUSTED_PROXY_IP_HEADER (e.g. "X-Real-IP", or
# "CF-Connecting-IP" behind Cloudflare) to also record the original client
# address from that one header, honored only when the connecting peer is in
# TRUSTED_PROXY_CIDRS. Your proxy must overwrite that header on every request.
TRUSTED_PROXY_IP_HEADER = os.getenv("TRUSTED_PROXY_IP_HEADER", "").strip()
TRUSTED_PROXY_CIDRS = os.getenv("TRUSTED_PROXY_CIDRS", "127.0.0.0/8 ::1/128 172.16.0.0/12 10.0.0.0/8").split()
