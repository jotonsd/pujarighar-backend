import hashlib
import secrets

from django.core import signing

TOKEN_TTL_SECONDS = 3600
_TOKEN_SALT = 'partner-api-access-token'


def generate_client_id() -> str:
    return 'pgc_' + secrets.token_hex(10)


def generate_client_secret() -> tuple[str, str]:
    """Returns (secret, sha256_hash). The secret is shown once; only the hash
    is stored."""
    secret = 'pgs_' + secrets.token_urlsafe(32)
    return secret, hash_secret(secret)


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def generate_portal_password() -> str:
    return secrets.token_urlsafe(9)


def issue_access_token(partner) -> str:
    """Signed (SECRET_KEY), timestamped, stateless token. Carries the
    partner's secret_version so rotating the secret revokes it."""
    return signing.dumps({'p': str(partner.pk), 'v': partner.secret_version}, salt=_TOKEN_SALT, compress=True)


def read_access_token(token: str) -> dict | None:
    try:
        return signing.loads(token, salt=_TOKEN_SALT, max_age=TOKEN_TTL_SECONDS)
    except signing.BadSignature:  # includes SignatureExpired
        return None
