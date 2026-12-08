"""
DNS Web Manager - Session security state

Token revocation, login lockout and TOTP replay protection. These live in their
own tables rather than as columns on `users`: the schema is applied with
db.create_all() and there are no migrations, so new tables appear on upgrade
while new columns on an existing table would not.
"""
from datetime import datetime, timedelta

from .database import db


class UserSecurity(db.Model):
    """Per-user security counters."""
    __tablename__ = 'user_security'

    user_id = db.Column(
        db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True
    )
    # Bumped whenever every token issued so far must stop working: password
    # change or reset, role change, deactivation, logout-everywhere.
    token_epoch = db.Column(db.Integer, nullable=False, default=0)
    # Last TOTP time step that was accepted; a code is good for one login.
    totp_last_step = db.Column(db.BigInteger, nullable=True)

    @classmethod
    def for_user(cls, user_id):
        row = db.session.get(cls, user_id)
        if row is None:
            row = cls(user_id=user_id, token_epoch=0)
            db.session.add(row)
            try:
                db.session.commit()
            except Exception:
                # Another worker created it first.
                db.session.rollback()
                row = db.session.get(cls, user_id)
        return row

    @classmethod
    def epoch_of(cls, user_id):
        row = db.session.get(cls, user_id)
        return row.token_epoch if row else 0

    @classmethod
    def revoke_all_tokens(cls, user_id):
        """Invalidate every token issued to this user so far."""
        row = cls.for_user(user_id)
        row.token_epoch = (row.token_epoch or 0) + 1
        db.session.commit()



class LoginThrottle(db.Model):
    """Failed password / second-factor attempts for one account from one address.

    Locking per (account, address) rather than per account: a per-account lock
    lets anyone who knows a user name keep that user -- typically the
    break-glass "admin" -- locked out indefinitely. An attacker spreading
    guesses over many addresses is still slowed by each address's own lock and
    by the per-address rate limit.
    """
    __tablename__ = 'login_throttle'

    user_id = db.Column(
        db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True
    )
    address = db.Column(db.String(45), primary_key=True)
    failed = db.Column(db.Integer, nullable=False, default=0)
    locked_until = db.Column(db.DateTime, nullable=True)

    @classmethod
    def for_attempt(cls, user_id, address):
        address = (address or 'unknown')[:45]
        row = db.session.get(cls, (user_id, address))
        if row is None:
            row = cls(user_id=user_id, address=address, failed=0)
            db.session.add(row)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                row = db.session.get(cls, (user_id, address))
        return row

    @classmethod
    def clear(cls, user_id):
        """Lift every lock on this account (operator action)."""
        cls.query.filter_by(user_id=user_id).delete()
        db.session.commit()

    def is_locked(self):
        return self.locked_until is not None and self.locked_until > datetime.utcnow()

    def register_failure(self, max_attempts, lockout_minutes):
        """Count a failure; lock once the limit is reached. 0 disables locking."""
        self.failed = (self.failed or 0) + 1
        locked = False
        if max_attempts and self.failed >= max_attempts:
            self.locked_until = datetime.utcnow() + timedelta(minutes=lockout_minutes)
            self.failed = 0
            locked = True
        db.session.commit()
        return locked

    def register_success(self):
        if self.failed or self.locked_until:
            self.failed = 0
            self.locked_until = None
            db.session.commit()


class RevokedToken(db.Model):
    """Tokens revoked before their expiry (logout)."""
    __tablename__ = 'revoked_tokens'

    jti = db.Column(db.String(64), primary_key=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)

    @classmethod
    def revoke(cls, jti, expires_at):
        if not jti or db.session.get(cls, jti):
            return
        db.session.add(cls(jti=jti, expires_at=expires_at))
        # Rows are only needed until the token would have expired anyway.
        cls.query.filter(cls.expires_at < datetime.utcnow()).delete()
        db.session.commit()

    @classmethod
    def is_revoked(cls, jti):
        return bool(jti) and db.session.get(cls, jti) is not None
