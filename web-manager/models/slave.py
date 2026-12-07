"""
DNS Web Manager - Slave Model
SQLAlchemy model for DNS slave server management
"""
from datetime import datetime, timedelta
from .database import db
import hashlib
import secrets


def _hash_token(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Slave(db.Model):
    """Slave DNS server model"""
    __tablename__ = 'slaves'

    id = db.Column(db.Integer, primary_key=True)
    hostname = db.Column(db.String(255), nullable=True)
    ip_address = db.Column(db.String(45), unique=True, nullable=False)
    status = db.Column(db.String(20), default='pending')  # pending, active, inactive, error
    registered_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_seen = db.Column(db.DateTime, nullable=True)
    last_sync = db.Column(db.DateTime, nullable=True)
    notes = db.Column(db.Text, nullable=True)

    def __repr__(self):
        return f'<Slave {self.ip_address} ({self.status})>'

    def to_dict(self):
        """Convert to dictionary for API responses"""
        return {
            'id': self.id,
            'hostname': self.hostname,
            'ip_address': self.ip_address,
            'status': self.status,
            'registered_at': self.registered_at.isoformat() if self.registered_at else None,
            'last_seen': self.last_seen.isoformat() if self.last_seen else None,
            'last_sync': self.last_sync.isoformat() if self.last_sync else None,
            'notes': self.notes
        }

    def update_last_seen(self):
        """Update last seen timestamp"""
        self.last_seen = datetime.utcnow()
        db.session.commit()

    def update_last_sync(self):
        """Update last sync timestamp"""
        self.last_sync = datetime.utcnow()
        db.session.commit()

    def set_status(self, status):
        """Update slave status"""
        self.status = status
        db.session.commit()

    @classmethod
    def get_by_ip(cls, ip_address):
        """Get slave by IP address"""
        return cls.query.filter_by(ip_address=ip_address).first()

    @classmethod
    def get_all(cls):
        """Get all slaves"""
        return cls.query.order_by(cls.registered_at.desc()).all()

    @classmethod
    def get_active(cls):
        """Get all active slaves"""
        return cls.query.filter_by(status='active').all()

    @classmethod
    def create(cls, ip_address, hostname=None, notes=None):
        """Create a new slave"""
        slave = cls(
            ip_address=ip_address,
            hostname=hostname,
            notes=notes,
            status='active'
        )
        db.session.add(slave)
        db.session.commit()
        return slave

    def delete(self):
        """Delete slave"""
        db.session.delete(self)
        db.session.commit()


class SlaveToken(db.Model):
    """Integration token for slave registration.

    Only the SHA-256 of the token is stored (in the `token` column, kept under
    its old name because there are no migrations). The value itself exists in
    `plaintext` on the object returned by generate() and nowhere else.
    """
    __tablename__ = 'slave_tokens'

    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), unique=True, nullable=False)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    used = db.Column(db.Boolean, default=False)
    used_at = db.Column(db.DateTime, nullable=True)
    # While the token is unused this holds the address it is pinned to (the
    # first one that fetched the slave config with it); once used, the address
    # of the slave it registered.
    used_by_ip = db.Column(db.String(45), nullable=True)

    # Set by generate(); never persisted.
    plaintext = None

    def __repr__(self):
        return f'<SlaveToken #{self.id} expires={self.expires_at}>'

    def to_dict(self):
        """Convert to dictionary. The token value is not recoverable."""
        return {
            'id': self.id,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'expires_at': self.expires_at.isoformat() if self.expires_at else None,
            'used': self.used,
            'used_at': self.used_at.isoformat() if self.used_at else None,
            'used_by_ip': self.used_by_ip
        }

    def is_valid(self):
        """Check if token is still valid"""
        if self.used:
            return False
        if datetime.utcnow() > self.expires_at:
            return False
        return True

    def bound_ip_matches(self, ip_address):
        """True if the token is not pinned yet, or is pinned to this address."""
        return not self.used_by_ip or self.used_by_ip == ip_address

    def bind_to_ip(self, ip_address):
        """Pin an unused token to the first address that presents it.

        Returns False if it is already pinned to a different address. The
        update is conditional so two addresses racing for the same token
        cannot both win.
        """
        if not ip_address:
            return False
        if self.used_by_ip:
            return self.used_by_ip == ip_address
        rows = SlaveToken.query.filter(
            SlaveToken.id == self.id,
            SlaveToken.used == False,  # noqa: E712
            SlaveToken.used_by_ip.is_(None),
        ).update({'used_by_ip': ip_address}, synchronize_session=False)
        db.session.commit()
        db.session.refresh(self)
        return rows == 1 or self.used_by_ip == ip_address

    def consume(self, ip_address):
        """Mark the token used, atomically. Returns False if it already was."""
        rows = SlaveToken.query.filter(
            SlaveToken.id == self.id,
            SlaveToken.used == False,  # noqa: E712
        ).update(
            {'used': True, 'used_at': datetime.utcnow(), 'used_by_ip': ip_address},
            synchronize_session=False,
        )
        db.session.commit()
        db.session.refresh(self)
        return rows == 1

    def mark_used(self, ip_address):
        """Mark token as used"""
        return self.consume(ip_address)

    @classmethod
    def generate(cls, user_id, expiry_minutes=10):
        """Generate a new integration token.

        The returned object carries the value in `.plaintext`; read it now, it
        cannot be recovered later.
        """
        value = secrets.token_urlsafe(32)
        expires_at = datetime.utcnow() + timedelta(minutes=expiry_minutes)

        slave_token = cls(
            token=_hash_token(value),
            created_by=user_id,
            expires_at=expires_at
        )
        db.session.add(slave_token)
        db.session.commit()
        slave_token.plaintext = value
        return slave_token

    @classmethod
    def get_by_token(cls, token):
        """Get token by its value."""
        if not token or not isinstance(token, str):
            return None
        found = cls.query.filter_by(token=_hash_token(token)).first()
        if found:
            return found
        # Tokens issued before hashing was introduced are stored as-is. They
        # live for at most 24 hours, so this branch only matters right after
        # an upgrade.
        return cls.query.filter_by(token=token).first()

    @classmethod
    def cleanup_expired(cls):
        """Remove expired tokens"""
        expired = cls.query.filter(cls.expires_at < datetime.utcnow()).all()
        for token in expired:
            db.session.delete(token)
        db.session.commit()
        return len(expired)

    @classmethod
    def get_active(cls):
        """Get all active (unused, not expired) tokens"""
        return cls.query.filter(
            cls.used == False,  # noqa: E712
            cls.expires_at > datetime.utcnow()
        ).all()
