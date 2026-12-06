"""
Authentication: proving who is calling.                                         (OWASP API2)

  * People log in with a password -> a short-lived JWT access token (15 minutes).
      - passwords are stored as Argon2id hashes (slow + salted: a stolen table is hard to crack)
      - an unknown user costs the same time as a wrong password (no user enumeration by timing)
      - tokens are signed with HS256 and verified with the algorithm PINNED, plus expiry,
        issuer and audience: a token with "alg": "none" or forged elsewhere is rejected
      - the role is read from the database on EVERY request, not trusted from the token, so a
        deactivated user or a changed role takes effect immediately
  * Services (e.g. the AI agent) use an API key: imk_<prefix>_<secret>.
      - only a SHA-256 of the secret is stored; the key is shown once, at creation
      - a fast hash is fine here because the secret is 256 random bits (nothing to brute-force);
        passwords chosen by people are low-entropy, which is why THEY need a slow hash
      - compared in constant time; every key expires and can be revoked
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import jwt
from pwdlib import PasswordHash
from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config
from imari.api.access import Principal, policy

log = logging.getLogger("api.auth")
password_hasher = PasswordHash.recommended()          # Argon2id
_DUMMY_HASH = password_hasher.hash("timing-equaliser-not-a-real-password")
ISSUER, AUDIENCE, ALGORITHM = "imari", "imari-data-api", "HS256"
MIN_PASSWORD_LENGTH = 12

_secret = config.JWT_SECRET
if not _secret:
    _secret = secrets.token_hex(32)
    log.warning("JWT_SECRET not set: using a random secret for this process (tokens die on restart)")


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must have at least {MIN_PASSWORD_LENGTH} characters")
    return password_hasher.hash(password)


# --- people: password -> token ----------------------------------------------------------------
def authenticate_user(engine: Engine, username: str, password: str) -> Principal | None:
    with engine.connect() as conn:
        row = conn.execute(text("SELECT username, password_hash, role, institution_code FROM security.api_user "
                                "WHERE username = :u AND is_active"), {"u": username}).mappings().first()
    if row is None:
        password_hasher.verify(password, _DUMMY_HASH)      # spend the same time as a real check
        return None
    if not password_hasher.verify(password, row["password_hash"]):
        return None
    return Principal(f"user:{row['username']}", row["role"], row["institution_code"])


def create_access_token(username: str, minutes: int | None = None) -> str:
    now = datetime.now(timezone.utc)
    minutes = minutes if minutes is not None else policy()["limits"]["access_token_minutes"]
    claims = {"sub": username, "iat": now, "nbf": now, "exp": now + timedelta(minutes=minutes),
              "iss": ISSUER, "aud": AUDIENCE, "jti": uuid.uuid4().hex}
    return jwt.encode(claims, _secret, algorithm=ALGORITHM)


def principal_from_token(engine: Engine, token: str) -> Principal | None:
    try:
        claims = jwt.decode(token, _secret, algorithms=[ALGORITHM], audience=AUDIENCE, issuer=ISSUER,
                            options={"require": ["exp", "iat", "sub", "iss", "aud"]})
    except jwt.PyJWTError:
        return None
    with engine.connect() as conn:          # current role and status, never the token's word for it
        row = conn.execute(text("SELECT username, role, institution_code FROM security.api_user "
                                "WHERE username = :u AND is_active"), {"u": claims["sub"]}).mappings().first()
    return Principal(f"user:{row['username']}", row["role"], row["institution_code"]) if row else None


# --- services: API keys -----------------------------------------------------------------------
def _sha256(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def new_api_key() -> tuple[str, str, str]:
    """Returns (full key to show once, prefix to store, SHA-256 of the secret to store)."""
    prefix, secret = secrets.token_hex(6), secrets.token_urlsafe(32)
    return f"imk_{prefix}_{secret}", prefix, _sha256(secret)


def principal_from_api_key(engine: Engine, key: str) -> Principal | None:
    parts = key.split("_", 2)
    if len(parts) != 3 or parts[0] != "imk":
        return None
    _, prefix, secret = parts
    with engine.begin() as conn:
        row = conn.execute(text("""
            SELECT key_id, name, role, institution_code, secret_sha256 FROM security.api_key
            WHERE prefix = :p AND revoked_at IS NULL AND expires_at > now()"""), {"p": prefix}).mappings().first()
        if row is None or not hmac.compare_digest(row["secret_sha256"], _sha256(secret)):
            return None
        conn.execute(text("UPDATE security.api_key SET last_used_at = now() WHERE key_id = :k"),
                     {"k": row["key_id"]})
    return Principal(f"key:{row['name']}", row["role"], row["institution_code"])
