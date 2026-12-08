"""
DNS Web Manager - User Model
SQLAlchemy model for user management
"""
from datetime import datetime
from .database import db
from . import mfa_crypto
import bcrypt


class User(db.Model):
    """User model for authentication and authorization"""
    __tablename__ = 'users'

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    email = db.Column(db.String(255), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default='viewer')
    active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    last_login = db.Column(db.DateTime, nullable=True)

    # Security fields
    must_change_password = db.Column(db.Boolean, default=True)  # Force password change on first login

    # 2FA/TOTP fields. The secret and the backup codes are stored encrypted
    # (models/mfa_crypto.py); use the totp_secret / backup_codes properties,
    # never the underscored columns. Text, not String(32): a Fernet token is
    # about 120 characters.
    _totp_secret = db.Column('totp_secret', db.Text, nullable=True)
    totp_enabled = db.Column(db.Boolean, default=False)
    _backup_codes = db.Column('backup_codes', db.JSON, nullable=True)

    # SSO/Keycloak fields
    keycloak_id = db.Column(db.String(255), unique=True, nullable=True, index=True)
    auth_source = db.Column(db.String(20), default='local')  # 'local' or 'keycloak'
    is_local_admin = db.Column(db.Boolean, default=False)  # Emergency local admin flag

    # Relationships
    audit_logs = db.relationship('AuditLog', backref='user', lazy='dynamic')

    def __repr__(self):
        return f'<User {self.username}>'

    def set_password(self, password):
        """Hash and set password"""
        salt = bcrypt.gensalt()
        self.password_hash = bcrypt.hashpw(password.encode('utf-8'), salt).decode('utf-8')

    def check_password(self, password):
        """Verify password against hash.

        SSO-provisioned users have no local password (empty hash): for them
        this is always False rather than a bcrypt "invalid salt" error.
        """
        if not self.password_hash or not isinstance(password, str):
            return False
        try:
            return bcrypt.checkpw(
                password.encode('utf-8'),
                self.password_hash.encode('utf-8')
            )
        except ValueError:
            return False

    def update_last_login(self):
        """Update last login timestamp"""
        self.last_login = datetime.utcnow()
        db.session.commit()

    def to_dict(self, include_email=False):
        """Convert to dictionary for API responses"""
        data = {
            'id': self.id,
            'username': self.username,
            'role': self.role,
            'active': self.active,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'last_login': self.last_login.isoformat() if self.last_login else None,
            'totp_enabled': self.totp_enabled or False,
            'must_change_password': self.must_change_password or False,
            'auth_source': self.auth_source or 'local',
            'is_local_admin': self.is_local_admin or False
        }
        if include_email:
            data['email'] = self.email
        return data

    @property
    def totp_secret(self):
        """The base32 TOTP secret, or None (not set up, or not decryptable)."""
        return mfa_crypto.load_secret(self._totp_secret, self.id)

    @totp_secret.setter
    def totp_secret(self, value):
        self._totp_secret = mfa_crypto.store_secret(value)

    @property
    def backup_codes(self):
        """Remaining backup codes as a list, or None."""
        return mfa_crypto.load_codes(self._backup_codes, self.id)

    @backup_codes.setter
    def backup_codes(self, value):
        self._backup_codes = mfa_crypto.store_codes(value)

    def generate_totp_secret(self):
        """Generate a new TOTP secret"""
        import pyotp
        self.totp_secret = pyotp.random_base32()
        self.totp_enabled = False  # Not enabled until verified
        db.session.commit()
        return self.totp_secret

    def get_totp_uri(self):
        """Get the TOTP URI for QR code generation"""
        import pyotp
        if not self.totp_secret:
            return None
        totp = pyotp.TOTP(self.totp_secret)
        return totp.provisioning_uri(name=self.email, issuer_name="DNS Web Manager")

    def verify_totp(self, code, consume=True):
        """Verify a TOTP code (one time step of tolerance either side).

        A code is accepted once: the time step it belongs to is remembered and
        that step or any earlier one is refused afterwards, so a code observed
        on the wire or over a shoulder cannot be replayed within its window.
        """
        import hmac
        import time
        import pyotp
        from .security import UserSecurity

        if not self.totp_secret or not isinstance(code, str):
            return False
        code = code.strip().replace(' ', '')
        totp = pyotp.TOTP(self.totp_secret)
        current_step = int(time.time()) // totp.interval

        matched_step = None
        for step in (current_step - 1, current_step, current_step + 1):
            expected = totp.at(step * totp.interval)
            if hmac.compare_digest(expected.encode(), code.encode()):
                matched_step = step
                break
        if matched_step is None:
            return False

        state = UserSecurity.for_user(self.id)
        if state.totp_last_step is not None and matched_step <= state.totp_last_step:
            return False
        if consume:
            state.totp_last_step = matched_step
            db.session.commit()
        return True

    def enable_totp(self):
        """Enable TOTP after verification"""
        self.totp_enabled = True
        self.generate_backup_codes()
        db.session.commit()

    def disable_totp(self):
        """Disable TOTP"""
        self.totp_enabled = False
        self.totp_secret = None
        self.backup_codes = None
        db.session.commit()

    def generate_backup_codes(self):
        """Generate backup codes for account recovery"""
        import secrets
        codes = [secrets.token_hex(4).upper() for _ in range(8)]
        self.backup_codes = codes
        db.session.commit()
        return codes

    def verify_backup_code(self, code):
        """Verify and consume a backup code"""
        import hmac

        codes = self.backup_codes
        if not codes or not isinstance(code, str):
            return False
        code = code.upper().replace('-', '').replace(' ', '')
        # Bytes: compare_digest refuses str with non-ASCII characters.
        given = code.encode()
        match = next((stored for stored in codes if hmac.compare_digest(stored.encode(), given)), None)
        if match is None:
            return False
        codes.remove(match)
        self.backup_codes = codes
        db.session.commit()
        return True

    def has_permission(self, action):
        """Check if user has permission for action"""
        permissions = {
            'admin': ['create', 'edit', 'delete', 'view', 'manage_users', 'backup', 'settings'],
            'operator': ['create', 'edit', 'view', 'backup'],
            'viewer': ['view']
        }
        return action in permissions.get(self.role, [])

    def is_admin(self):
        """Check if user is admin"""
        return self.role == 'admin'

    @classmethod
    def get_by_id(cls, user_id):
        """Get user by ID"""
        return cls.query.get(user_id)

    @classmethod
    def get_by_username(cls, username):
        """Get user by username"""
        return cls.query.filter_by(username=username).first()

    @classmethod
    def get_by_email(cls, email):
        """Get user by email"""
        return cls.query.filter_by(email=email).first()

    @classmethod
    def get_all_active(cls):
        """Get all active users"""
        return cls.query.filter_by(active=True).all()

    @classmethod
    def get_all(cls):
        """Get all users"""
        return cls.query.order_by(cls.created_at.desc()).all()

    @classmethod
    def create(cls, username, email, password, role='viewer'):
        """Create a new user"""
        user = cls(
            username=username,
            email=email,
            role=role
        )
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        return user

    def update(self, **kwargs):
        """Update user fields"""
        allowed_fields = ['username', 'email', 'role', 'active']
        for field in allowed_fields:
            if field in kwargs:
                setattr(self, field, kwargs[field])
        if 'password' in kwargs and kwargs['password']:
            self.set_password(kwargs['password'])
        db.session.commit()
        return self

    def delete(self):
        """Soft delete - deactivate user"""
        self.active = False
        db.session.commit()

    def hard_delete(self):
        """Permanently delete user"""
        db.session.delete(self)
        db.session.commit()

    @classmethod
    def get_by_keycloak_id(cls, keycloak_id):
        """Get user by Keycloak subject ID"""
        if not keycloak_id:
            return None  # Don't search for NULL keycloak_id
        return cls.query.filter_by(keycloak_id=keycloak_id).first()

    @classmethod
    def create_from_keycloak(cls, keycloak_id, username, email, role='viewer'):
        """Create a new user from Keycloak authentication"""
        from sqlalchemy.exc import IntegrityError

        if not keycloak_id or not username or not email:
            raise ValueError('SSO account is missing a required attribute')

        user = cls(
            keycloak_id=keycloak_id,
            username=username,
            email=email,
            role=role,
            auth_source='keycloak',
            password_hash='',  # No password for SSO users
            must_change_password=False,
            active=True
        )
        db.session.add(user)
        try:
            db.session.commit()
        except IntegrityError:
            # The username or e-mail belongs to another account. That account
            # is never handed over: an administrator has to resolve it.
            db.session.rollback()
            raise ValueError('SSO account conflicts with an existing user')
        return user
