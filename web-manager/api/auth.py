"""
Auth API - JWT Authentication endpoints
Supports both local authentication and Keycloak SSO
"""
from flask import Blueprint, request, jsonify, current_app, g
from functools import wraps
import bcrypt
import calendar
import jwt
import datetime
import secrets

from models import User, UserSecurity, RevokedToken, LoginThrottle, Settings, audit_log

auth_api = Blueprint('auth_api', __name__, url_prefix='/api/auth')


# Local sessions: how long one token lives, and for how long it can be renewed
# through /refresh before the user has to log in again.
TOKEN_LIFETIME = datetime.timedelta(hours=12)
MAX_SESSION_AGE = datetime.timedelta(days=7)

MIN_PASSWORD_LENGTH = 12

# Reachable while a password change is pending -- and nothing else is.
PASSWORD_CHANGE_EXEMPT = frozenset({
    'auth_api.change_password',
    'auth_api.get_current_user',
    'auth_api.logout',
})

# Compared against when the user does not exist, so that an unknown user name
# costs the same bcrypt round as a wrong password.
_DUMMY_HASH = bcrypt.hashpw(b'dns-manager-timing-equalizer', bcrypt.gensalt()).decode()


def get_limiter():
    """Get the rate limiter instance from app module"""
    from app import limiter
    return limiter


def password_policy_error(password, username=None):
    """Reason a new password is not acceptable, or None."""
    if not isinstance(password, str):
        return 'Password must be a string'
    if len(password) < MIN_PASSWORD_LENGTH:
        return f'Password must be at least {MIN_PASSWORD_LENGTH} characters'
    if len(password.encode('utf-8')) > 72:
        # bcrypt ignores everything past 72 bytes.
        return 'Password must be at most 72 bytes'
    if username and password.lower() == str(username).lower():
        return 'Password must not be the user name'
    return None


def issue_token(user, auth_type='local', session_started=None):
    """Sign an API token for `user`."""
    now = datetime.datetime.utcnow()
    return jwt.encode({
        'username': user.username,
        'user_id': user.id,
        'role': user.role,
        'auth_type': auth_type,
        'jti': secrets.token_urlsafe(16),
        # Tokens issued before the user's current epoch are no longer valid.
        'ep': UserSecurity.epoch_of(user.id),
        'iat': now,
        # When the login this token descends from happened; caps /refresh.
        'sst': int((session_started or now).timestamp()),
        'exp': now + TOKEN_LIFETIME,
    }, current_app.config['SECRET_KEY'], algorithm='HS256')


def decode_local_token(token):
    return jwt.decode(
        token,
        current_app.config['SECRET_KEY'],
        algorithms=['HS256'],
        options={'require': ['exp', 'iat', 'jti', 'user_id']},
    )


def validate_local_token(token):
    """Validate local HS256 JWT token"""
    data = decode_local_token(token)

    # By id, not by name: a deleted account whose name is re-used must not
    # inherit the old account's outstanding tokens.
    user = User.get_by_id(data['user_id'])
    if not user or user.username != data.get('username'):
        return None

    # SQLite hands a deleted account's id to the next account created; a token
    # older than the account it names belongs to the previous holder.
    if user.created_at and data.get('iat', 0) < calendar.timegm(user.created_at.utctimetuple()):
        raise jwt.InvalidTokenError('Token predates this account')

    if RevokedToken.is_revoked(data['jti']):
        raise jwt.InvalidTokenError('Token has been revoked')
    if data.get('ep') != UserSecurity.epoch_of(user.id):
        raise jwt.InvalidTokenError('Token is no longer valid')

    g.token_claims = data
    return user


def validate_keycloak_token(token):
    """Validate Keycloak RS256 JWT token and auto-provision user"""
    from api.keycloak_service import KeycloakService
    from models import db

    payload = KeycloakService.validate_token(token)
    user_info = KeycloakService.extract_user_info(payload)

    if not user_info['keycloak_id']:
        raise ValueError('SSO token has no subject')

    # The Keycloak subject is the only identity that is trusted outright.
    user = User.get_by_keycloak_id(user_info['keycloak_id'])

    if not user and user_info['email']:
        # An account that existed before SSO can be adopted by e-mail, but only
        # on the identity provider's word that the address is verified, and
        # never an administrator or an account that is already linked:
        # otherwise anyone able to set their own e-mail in the realm could
        # take over the account that owns it here.
        existing = User.get_by_email(user_info['email'])
        if existing:
            adoptable = (
                user_info['email_verified'] is True
                and not existing.keycloak_id
                and not existing.is_local_admin
                and existing.role != 'admin'
            )
            if not adoptable:
                current_app.logger.warning(
                    'SSO login for subject %s refused: e-mail belongs to an '
                    'account that cannot be linked automatically',
                    user_info['keycloak_id'],
                )
                raise ValueError('SSO account conflicts with an existing user')
            user = existing

    if not user:
        # Create new user from Keycloak
        role = KeycloakService.map_groups_to_role(user_info['groups'])
        user = User.create_from_keycloak(
            keycloak_id=user_info['keycloak_id'],
            username=user_info['username'],
            email=user_info['email'],
            role=role
        )
    else:
        # Update existing user
        if not user.keycloak_id:
            user.keycloak_id = user_info['keycloak_id']
            user.auth_source = 'keycloak'

        # Update role based on groups (unless is_local_admin)
        if not user.is_local_admin:
            new_role = KeycloakService.map_groups_to_role(user_info['groups'])
            if user.role != new_role:
                user.role = new_role

        user.update_last_login()
        db.session.commit()

    return user


def token_required(f):
    """Decorator to require valid JWT token - supports both local and Keycloak tokens"""
    @wraps(f)
    def decorated(*args, **kwargs):
        token = None

        # Check for token in Authorization header
        if 'Authorization' in request.headers:
            auth_header = request.headers['Authorization']
            if auth_header.startswith('Bearer '):
                token = auth_header[len('Bearer '):].strip()

        if not token:
            return jsonify({'error': 'Token is missing'}), 401

        try:
            # The header is read unverified only to choose a validator; each
            # validator pins its own algorithm, so the header cannot pick the
            # key type.
            unverified_header = jwt.get_unverified_header(token)
            algorithm = unverified_header.get('alg', 'HS256')

            if algorithm == 'RS256' and current_app.config.get('KEYCLOAK_ENABLED'):
                # Keycloak token (RS256)
                user = validate_keycloak_token(token)
            else:
                # Local token (HS256)
                user = validate_local_token(token)

            if not user:
                return jsonify({'error': 'Invalid token'}), 401
            if not user.active:
                return jsonify({'error': 'Account is disabled'}), 401

            # Store user in g for audit logging
            g.current_user = user

        except jwt.ExpiredSignatureError:
            return jsonify({'error': 'Token has expired'}), 401
        except jwt.InvalidTokenError:
            return jsonify({'error': 'Invalid token'}), 401
        except ValueError:
            return jsonify({'error': 'Invalid token'}), 401

        # A pending password change (the seeded admin, or an account whose
        # password an administrator reset) is enforced here, not in the UI.
        if user.must_change_password and request.endpoint not in PASSWORD_CHANGE_EXEMPT:
            return jsonify({
                'error': 'Password change required',
                'must_change_password': True
            }), 403

        return f(user, *args, **kwargs)

    return decorated


def admin_required(f):
    """Decorator to require admin role"""
    @wraps(f)
    def decorated(current_user, *args, **kwargs):
        if not current_user.is_admin():
            return jsonify({'error': 'Admin access required'}), 403
        return f(current_user, *args, **kwargs)
    return decorated


def operator_required(f):
    """Decorator to require admin or operator role (backup access)"""
    @wraps(f)
    def decorated(current_user, *args, **kwargs):
        if current_user.role not in ['admin', 'operator']:
            return jsonify({'error': 'Operator access required'}), 403
        return f(current_user, *args, **kwargs)
    return decorated


def permission_required(permission):
    """Decorator to require specific permission"""
    def decorator(f):
        @wraps(f)
        def decorated(current_user, *args, **kwargs):
            if not current_user.has_permission(permission):
                return jsonify({'error': f'Permission "{permission}" required'}), 403
            return f(current_user, *args, **kwargs)
        return decorated
    return decorator


def _setting_int(key, default):
    try:
        return max(0, int(Settings.get(key, default)))
    except (TypeError, ValueError):
        return default


def _rotate_session(user):
    """Revoke every token of `user` and return a fresh one for the caller.

    Used when what a session was authenticated with changes (password, second
    factor): sessions opened before the change must not outlive it.
    """
    UserSecurity.revoke_all_tokens(user.id)
    claims = getattr(g, 'token_claims', None) or {}
    return issue_token(user, claims.get('auth_type', 'local'))


def _login_failed(username, reason, state=None):
    """Record a failed login and answer the same way for every reason."""
    audit_log('login_failed', 'auth', username, new_value={'reason': reason})
    if state is not None:
        locked = state.register_failure(
            _setting_int('max_login_attempts', 5),
            _setting_int('lockout_duration', 15),
        )
        if locked:
            audit_log('account_locked', 'auth', username)
    return jsonify({'error': 'Invalid credentials'}), 401


@auth_api.route('/login', methods=['POST'])
def login():
    """Authenticate user and return JWT token

    Rate limited per client address (see app.py) and locked per account after
    repeated failures (max_login_attempts / lockout_duration settings).

    When Keycloak SSO is enabled, only local admin users can use this endpoint.
    """
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({'error': 'No data provided'}), 400

    username = data.get('username')
    password = data.get('password')
    totp_code = data.get('totp_code')  # Optional 2FA code

    if not isinstance(username, str) or not isinstance(password, str) or not username or not password:
        return jsonify({'error': 'Username and password required'}), 400
    if totp_code is not None and not isinstance(totp_code, str):
        totp_code = str(totp_code)

    username = username.strip()[:150]
    user = User.get_by_username(username)

    # With SSO on, password login is the break-glass path for local admins
    # only. The answer is the same for every other name, existing or not.
    if current_app.config.get('KEYCLOAK_ENABLED'):
        local_admin_allowed = current_app.config.get('LOCAL_ADMIN_ENABLED', True)
        if not (user and user.is_local_admin and local_admin_allowed):
            audit_log('login_failed', 'auth', username, new_value={'reason': 'sso_required'})
            return jsonify({
                'error': 'Local login is restricted. Please use SSO.',
                'sso_required': True
            }), 401

    if not user:
        bcrypt.checkpw(password.encode('utf-8')[:72], _DUMMY_HASH.encode())
        return _login_failed(username, 'user_not_found')

    state = LoginThrottle.for_attempt(user.id, request.remote_addr)

    if state.is_locked():
        audit_log('login_failed', 'auth', username, new_value={'reason': 'account_locked'})
        return jsonify({'error': 'Account temporarily locked. Try again later.'}), 429

    if not user.check_password(password):
        return _login_failed(username, 'invalid_password', state)

    if not user.active:
        return _login_failed(username, 'account_disabled')

    # Check 2FA if enabled
    if user.totp_enabled:
        if not totp_code:
            # Return special response indicating 2FA is required
            return jsonify({
                'error': '2FA required',
                'requires_2fa': True,
                'username': username
            }), 401

        # Verify TOTP code or backup code
        if not user.verify_totp(totp_code) and not user.verify_backup_code(totp_code):
            audit_log('login_failed', 'auth', username, new_value={'reason': 'invalid_2fa_code'})
            if state.register_failure(
                _setting_int('max_login_attempts', 5),
                _setting_int('lockout_duration', 15),
            ):
                audit_log('account_locked', 'auth', username)
            return jsonify({'error': 'Invalid 2FA code'}), 401

    state.register_success()

    # Update last login timestamp
    user.update_last_login()

    token = issue_token(user, 'local')

    # Log successful login
    audit_log('login', 'auth', user.username, user=user, new_value={'method': 'local'})

    return jsonify({
        'token': token,
        'user': user.to_dict(include_email=True)
    })


@auth_api.route('/me', methods=['GET'])
@token_required
def get_current_user(current_user):
    """Get current authenticated user info"""
    return jsonify(current_user.to_dict(include_email=True))


@auth_api.route('/refresh', methods=['POST'])
@token_required
def refresh_token(current_user):
    """Refresh JWT token.

    Only local sessions, and only up to MAX_SESSION_AGE after the login they
    started with. An SSO session is renewed by signing in again, so that
    disabling the account or changing its groups in the identity provider
    takes effect within one token lifetime instead of never.
    """
    claims = getattr(g, 'token_claims', None)
    if not claims or claims.get('auth_type') != 'local':
        return jsonify({'error': 'Sign in again to renew this session'}), 401

    started = datetime.datetime.utcfromtimestamp(claims.get('sst') or 0)
    if datetime.datetime.utcnow() - started > MAX_SESSION_AGE:
        return jsonify({'error': 'Session expired. Please log in again.'}), 401

    token = issue_token(current_user, 'local', session_started=started)

    # The token being traded in stops working.
    RevokedToken.revoke(
        claims['jti'], datetime.datetime.utcfromtimestamp(claims['exp'])
    )

    return jsonify({'token': token})


@auth_api.route('/change-password', methods=['POST'])
@token_required
def change_password(current_user):
    """Change current user's password"""
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({'error': 'No data provided'}), 400

    current_password = data.get('current_password')
    new_password = data.get('new_password')

    if not current_password or not new_password:
        return jsonify({'error': 'Current and new password required'}), 400

    policy_error = password_policy_error(new_password, current_user.username)
    if policy_error:
        return jsonify({'error': policy_error}), 400

    state = LoginThrottle.for_attempt(current_user.id, request.remote_addr)
    if state.is_locked():
        return jsonify({'error': 'Account temporarily locked. Try again later.'}), 429

    if not current_user.check_password(current_password):
        # Counted like a failed login: a stolen token must not be a way to
        # guess the password without limit.
        state.register_failure(
            _setting_int('max_login_attempts', 5),
            _setting_int('lockout_duration', 15),
        )
        return jsonify({'error': 'Current password is incorrect'}), 401

    if current_user.check_password(new_password):
        return jsonify({'error': 'New password must be different from the current one'}), 400

    current_user.set_password(new_password)
    current_user.must_change_password = False  # Clear the flag after password change
    from models import db
    db.session.commit()

    # Every token issued under the old password stops working; the caller gets
    # a fresh one so this session carries on.
    token = _rotate_session(current_user)

    audit_log('password_change', 'user', current_user.username, user=current_user)

    return jsonify({'message': 'Password changed successfully', 'token': token})


@auth_api.route('/logout', methods=['POST'])
@token_required
def logout(current_user):
    """Logout user: the presented token is revoked server-side."""
    claims = getattr(g, 'token_claims', None)
    if claims:
        RevokedToken.revoke(
            claims['jti'], datetime.datetime.utcfromtimestamp(claims['exp'])
        )
    audit_log('logout', 'auth', current_user.username, user=current_user)
    return jsonify({'message': 'Logged out successfully'})


# ============================================
# 2FA/TOTP Endpoints
# ============================================

@auth_api.route('/2fa/setup', methods=['POST'])
@token_required
def setup_2fa(current_user):
    """Initialize 2FA setup - generates secret and returns QR code"""
    import qrcode
    import qrcode.image.svg
    import io
    import base64

    if current_user.totp_enabled:
        return jsonify({'error': '2FA is already enabled'}), 400

    # Generate new TOTP secret
    secret = current_user.generate_totp_secret()
    totp_uri = current_user.get_totp_uri()

    # SVG drawn by qrcode itself, black on white. A PNG needed Pillow, an image
    # library used for nothing else here, whose fixed releases no longer
    # install on Python 3.10 (Ubuntu 22.04).
    qr = qrcode.QRCode(version=1, box_size=10, border=5,
                       image_factory=qrcode.image.svg.SvgPathFillImage)
    qr.add_data(totp_uri)
    qr.make(fit=True)
    buffer = io.BytesIO()
    qr.make_image().save(buffer)
    qr_base64 = base64.b64encode(buffer.getvalue()).decode()

    return jsonify({
        'secret': secret,
        'qr_code': f'data:image/svg+xml;base64,{qr_base64}',
        'uri': totp_uri
    })


@auth_api.route('/2fa/verify', methods=['POST'])
@token_required
def verify_2fa(current_user):
    """Verify TOTP code and enable 2FA"""
    data = request.get_json(silent=True)

    if not isinstance(data, dict) or 'code' not in data:
        return jsonify({'error': 'Verification code required'}), 400

    code = str(data['code'])

    if not current_user.totp_secret:
        return jsonify({'error': '2FA setup not initialized'}), 400

    if current_user.totp_enabled:
        return jsonify({'error': '2FA is already enabled'}), 400

    if not current_user.verify_totp(code):
        return jsonify({'error': 'Invalid verification code'}), 401

    # Enable 2FA and generate backup codes
    current_user.enable_totp()

    # Sessions opened with the password alone end here; this one continues
    # with the token returned below.
    token = _rotate_session(current_user)

    audit_log('2fa_enabled', 'security', current_user.username, user=current_user)

    return jsonify({
        'message': '2FA enabled successfully',
        'backup_codes': current_user.backup_codes,
        'token': token,
    })


@auth_api.route('/2fa/disable', methods=['POST'])
@token_required
def disable_2fa(current_user):
    """Disable 2FA for current user"""
    data = request.get_json(silent=True)

    if not current_user.totp_enabled:
        return jsonify({'error': '2FA is not enabled'}), 400

    # Require password confirmation
    if not data or 'password' not in data:
        return jsonify({'error': 'Password confirmation required'}), 400

    if not isinstance(data.get('password'), str) or not current_user.check_password(data['password']):
        LoginThrottle.for_attempt(current_user.id, request.remote_addr).register_failure(
            _setting_int('max_login_attempts', 5),
            _setting_int('lockout_duration', 15),
        )
        return jsonify({'error': 'Invalid password'}), 401

    current_user.disable_totp()

    token = _rotate_session(current_user)

    audit_log('2fa_disabled', 'security', current_user.username, user=current_user)

    return jsonify({'message': '2FA disabled successfully', 'token': token})


@auth_api.route('/2fa/backup-codes', methods=['POST'])
@token_required
def regenerate_backup_codes(current_user):
    """Regenerate backup codes (requires password)"""
    data = request.get_json(silent=True)

    if not current_user.totp_enabled:
        return jsonify({'error': '2FA is not enabled'}), 400

    # Require password confirmation
    if not data or 'password' not in data:
        return jsonify({'error': 'Password confirmation required'}), 400

    if not current_user.check_password(data['password']):
        return jsonify({'error': 'Invalid password'}), 401

    codes = current_user.generate_backup_codes()

    audit_log('2fa_backup_codes_regenerated', 'security', current_user.username, user=current_user)

    return jsonify({
        'message': 'Backup codes regenerated',
        'backup_codes': codes
    })


@auth_api.route('/2fa/status', methods=['GET'])
@token_required
def get_2fa_status(current_user):
    """Get 2FA status for current user"""
    return jsonify({
        'enabled': current_user.totp_enabled,
        'backup_codes_remaining': len(current_user.backup_codes) if current_user.backup_codes else 0
    })


# ============================================
# SSO/Keycloak Endpoints
# ============================================

@auth_api.route('/sso/config', methods=['GET'])
def sso_config():
    """Return SSO configuration for frontend

    This endpoint is public (no auth required) so the frontend
    can determine if SSO is available before login.
    """
    if not current_app.config.get('KEYCLOAK_ENABLED'):
        return jsonify({
            'enabled': False
        })

    return jsonify({
        'enabled': True,
        'server_url': current_app.config['KEYCLOAK_SERVER_URL'],
        'realm': current_app.config['KEYCLOAK_REALM'],
        'client_id': current_app.config['KEYCLOAK_CLIENT_ID'],
        'local_admin_enabled': current_app.config.get('LOCAL_ADMIN_ENABLED', True)
    })


@auth_api.route('/sso/callback', methods=['POST'])
def sso_callback():
    """Handle Keycloak SSO callback - exchanges code for token and returns internal session

    The frontend can send either:
    - 'code': Authorization code from Keycloak redirect (preferred)
    - 'token': Direct Keycloak access token (legacy)

    We validate the token, provision/update the user, and return our own JWT for API calls.
    """
    if not current_app.config.get('KEYCLOAK_ENABLED'):
        return jsonify({'error': 'SSO is not enabled'}), 400

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({'error': 'Request body required'}), 400

    auth_code = data.get('token')  # Frontend sends code as 'token' field
    redirect_uri = data.get('redirect_uri', 'http://localhost:3000/login/callback')

    if not isinstance(auth_code, str) or not auth_code:
        return jsonify({'error': 'Authorization code required'}), 400
    if not isinstance(redirect_uri, str):
        return jsonify({'error': 'Invalid redirect_uri'}), 400

    try:
        # A JWT is three base64url segments separated by dots; a Keycloak
        # authorization code is not. (Hyphens do not tell them apart: base64url
        # uses them too.)
        looks_like_jwt = auth_code.count('.') == 2 and auth_code.startswith('eyJ')

        if looks_like_jwt:
            keycloak_token = auth_code
        else:
            from .keycloak_service import KeycloakService
            token_response = KeycloakService.exchange_code_for_token(auth_code, redirect_uri)
            keycloak_token = token_response.get('access_token')

            if not keycloak_token:
                return jsonify({'error': 'SSO authentication failed'}), 401

        # Validate Keycloak token and get/create user
        user = validate_keycloak_token(keycloak_token)

        if not user:
            return jsonify({'error': 'SSO authentication failed'}), 401

        if not user.active:
            return jsonify({'error': 'Account is disabled'}), 401

        # Generate internal JWT for API calls
        internal_token = issue_token(user, 'keycloak')

        # Log SSO login
        audit_log('login', 'auth', user.username, user=user, new_value={'method': 'sso'})

        return jsonify({
            'token': internal_token,
            'user': user.to_dict(include_email=True)
        })

    except ValueError as e:
        # Details (which may name internal hosts) go to the log, not the caller.
        current_app.logger.warning('SSO login failed: %s', e)
        audit_log('sso_login_failed', 'auth', 'unknown', new_value={'error': str(e)[:200]})
        return jsonify({'error': 'SSO authentication failed'}), 401
    except Exception:
        current_app.logger.exception('SSO login failed unexpectedly')
        audit_log('sso_login_failed', 'auth', 'unknown', new_value={'error': 'internal error'})
        return jsonify({'error': 'SSO authentication failed'}), 500
