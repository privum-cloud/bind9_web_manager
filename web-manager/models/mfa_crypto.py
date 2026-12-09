"""
PRIVUM DNS Manager - encryption at rest for 2FA material

TOTP secrets and backup codes are stored encrypted (Fernet: AES-128-CBC with
an HMAC-SHA256 tag) under MFA_ENCRYPTION_KEY, so a copy of the database alone
does not give anyone the second factor of every account. The key lives in the
0600 .env next to FLASK_SECRET_KEY but is separate from it: rotating the
signing key (which only ends sessions) must not make every 2FA secret
unreadable.

Key rotation: put the new key in MFA_ENCRYPTION_KEY, the old one in
MFA_ENCRYPTION_OLD_KEYS (comma-separated), and restart. migrate_mfa_storage()
re-encrypts everything under the new key at startup; the old key can then be
removed.
"""
import base64
import json
import logging
import re
from functools import lru_cache
from typing import List, Optional, Tuple

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from flask import current_app

log = logging.getLogger(__name__)

# Operators set the key with `openssl rand -hex 32` or similar, not as a
# Fernet key, so whatever string they give is stretched to one with HKDF.
_HKDF_INFO = b'privum-dns-manager 2fa-at-rest v1'

# What pyotp.random_base32() produces. A Fernet token always starts with
# "gAAAAA" (lower-case g is not in the base32 alphabet), so the two never mix.
_PLAINTEXT_SECRET = re.compile(r'[A-Z2-7]+=*\Z')


def _fernet(key: str) -> Fernet:
    raw = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_HKDF_INFO).derive(key.encode())
    return Fernet(base64.urlsafe_b64encode(raw))


@lru_cache(maxsize=8)
def _keys(primary: str, old: Tuple[str, ...]) -> Tuple[Fernet, MultiFernet]:
    fernets = [_fernet(primary)] + [_fernet(key) for key in old]
    return fernets[0], MultiFernet(fernets)


def _current_keys() -> Tuple[Fernet, MultiFernet]:
    config = current_app.config
    primary = config.get('MFA_ENCRYPTION_KEY') or ''
    if not primary:
        # create_app() refuses to start without a key in production and sets
        # a random one in development, so this is a programming error.
        raise RuntimeError('MFA_ENCRYPTION_KEY is not configured')
    old = tuple(
        key.strip() for key in (config.get('MFA_ENCRYPTION_OLD_KEYS') or '').split(',')
        if key.strip() and key.strip() != primary
    )
    return _keys(primary, old)


def encrypt_text(text: str) -> str:
    primary, _ = _current_keys()
    return primary.encrypt(text.encode()).decode()


def decrypt_text(token: str, what: str) -> Optional[str]:
    """Plaintext of `token`, or None (logged) when no configured key opens it."""
    _, any_key = _current_keys()
    try:
        return any_key.decrypt(token.encode()).decode()
    except (InvalidToken, ValueError, TypeError):
        log.error(
            'Cannot decrypt the %s: MFA_ENCRYPTION_KEY does not match the key it was '
            'stored with. Put the previous key in MFA_ENCRYPTION_OLD_KEYS, or reset '
            "that user's 2FA (docs/OPERATIONS.md).", what,
        )
        return None


def is_plaintext_secret(stored: str) -> bool:
    return bool(_PLAINTEXT_SECRET.match(stored))


# ---------------------------------------------------------------------------
# Column encodings, used by the User model's properties
# ---------------------------------------------------------------------------
def load_secret(stored: Optional[str], user_id) -> Optional[str]:
    if not stored:
        return None
    if is_plaintext_secret(stored):  # written by a version before encryption
        return stored
    return decrypt_text(stored, f'2FA secret of user #{user_id}')


def store_secret(secret: Optional[str]) -> Optional[str]:
    return encrypt_text(secret) if secret else None


def load_codes(stored, user_id) -> Optional[List[str]]:
    if stored is None:
        return None
    if isinstance(stored, list):  # written by a version before encryption
        return stored
    if not isinstance(stored, str):
        return None
    text = decrypt_text(stored, f'2FA backup codes of user #{user_id}')
    if text is None:
        return None
    try:
        codes = json.loads(text)
    except ValueError:
        return None
    if not isinstance(codes, list) or not all(isinstance(code, str) for code in codes):
        return None
    return codes


def store_codes(codes) -> Optional[str]:
    if codes is None:
        return None
    return encrypt_text(json.dumps(list(codes)))


# ---------------------------------------------------------------------------
# Startup migration
# ---------------------------------------------------------------------------
def _reencrypt(stored: str) -> Optional[str]:
    """`stored` under the primary key; None if it is already, or unreadable."""
    primary, any_key = _current_keys()
    token = stored.encode()
    try:
        primary.decrypt(token)
        return None
    except InvalidToken:
        pass
    return any_key.rotate(token).decode()  # raises InvalidToken if no key fits


def migrate_mfa_storage() -> None:
    """Encrypt plaintext 2FA data and move data under an old key to the current one.

    Runs in every gunicorn worker at startup. Rows that are already encrypted
    under the current key are left untouched, so after the first worker has
    done the work the others find nothing to change; two workers converting
    the same row at once both write a valid encryption of the same value.
    """
    from .database import db
    from .user import User

    # A throwaway development key (no MFA_ENCRYPTION_KEY, not production) dies
    # with this process. Encrypting stored plaintext under it would destroy
    # it, for instance when a maintenance one-liner runs outside
    # /opt/dns-manager and so never reads its .env.
    if current_app.config.get('MFA_ENCRYPTION_KEY_EPHEMERAL'):
        log.warning('MFA_ENCRYPTION_KEY is not set: stored 2FA data left as it is')
        return

    changed = unreadable = 0
    for user in User.query.all():
        secret, codes = user._totp_secret, user._backup_codes
        try:
            if secret:
                if is_plaintext_secret(secret):
                    user._totp_secret = encrypt_text(secret)
                    changed += 1
                else:
                    rotated = _reencrypt(secret)
                    if rotated:
                        user._totp_secret = rotated
                        changed += 1
            if isinstance(codes, list):
                user._backup_codes = store_codes(codes)
                changed += 1
            elif isinstance(codes, str):
                rotated = _reencrypt(codes)
                if rotated:
                    user._backup_codes = rotated
                    changed += 1
        except InvalidToken:
            unreadable += 1
            log.error(
                '2FA data of user #%s cannot be decrypted with MFA_ENCRYPTION_KEY or '
                'MFA_ENCRYPTION_OLD_KEYS; that user cannot pass 2FA until the right key is '
                'configured or their 2FA is reset.', user.id,
            )

    if changed:
        try:
            db.session.commit()
            log.info('Encrypted or re-keyed 2FA data in %d field(s)', changed)
        except Exception as exc:  # another worker holds the write lock
            db.session.rollback()
            log.info('2FA storage migration left to another worker: %s', exc)
    if unreadable:
        log.error('%d user(s) have 2FA data no configured key can decrypt', unreadable)
