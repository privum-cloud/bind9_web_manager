#!/usr/bin/env python3
"""
DNS Web Manager - API Server
REST API for managing BIND9 DNS servers

Copyright (C) 2024-2026 PRIVUM
SPDX-License-Identifier: AGPL-3.0-or-later
"""
import os
import secrets

from dotenv import load_dotenv
load_dotenv()  # Load .env before any other imports

from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.middleware.proxy_fix import ProxyFix

from config import get_config, is_production, validate_secret_key
from models import init_db

# Rate limiter instance (initialized in create_app)
limiter = None


def create_app():
    """Application factory"""
    global limiter

    app = Flask(__name__)

    # Load configuration
    app.config.from_object(get_config())

    # The signing key of every API token. A missing, short or well-known value
    # lets anyone mint an administrator token, so production refuses to start
    # without a real one. Development gets a random key per process instead
    # (sessions end when it restarts).
    if not validate_secret_key(app.config.get('SECRET_KEY')):
        if is_production():
            raise RuntimeError(
                'FLASK_SECRET_KEY is missing or insecure. Set it to at least 32 '
                'random characters, e.g. '
                'python3 -c "import secrets; print(secrets.token_hex(32))"'
            )
        app.logger.warning(
            'FLASK_SECRET_KEY is not set: using a random key for this process.'
        )
        app.config['SECRET_KEY'] = secrets.token_hex(32)

    # 2FA secrets are encrypted with this key (models/mfa_crypto.py). Losing it
    # means every 2FA user has to enrol again, so production will not start
    # without one rather than invent a key that dies with the process.
    if not validate_secret_key(app.config.get('MFA_ENCRYPTION_KEY')):
        if is_production():
            raise RuntimeError(
                'MFA_ENCRYPTION_KEY is missing or insecure. Set it in /opt/dns-manager/.env '
                'to at least 32 random characters (python3 -c "import secrets; '
                'print(secrets.token_hex(32))") and keep a copy: it encrypts every '
                "user's 2FA secret. Re-running install.sh adds one."
            )
        app.logger.warning(
            'MFA_ENCRYPTION_KEY is not set: using a random key for this process '
            '(2FA set up now stops working after a restart).'
        )
        app.config['MFA_ENCRYPTION_KEY'] = secrets.token_hex(32)
        app.config['MFA_ENCRYPTION_KEY_EPHEMERAL'] = True
    elif app.config['MFA_ENCRYPTION_KEY'] == app.config['SECRET_KEY']:
        app.logger.warning(
            'MFA_ENCRYPTION_KEY equals FLASK_SECRET_KEY: rotating the signing key '
            "would then make every 2FA secret unreadable. Give it its own value."
        )

    # Request bodies are small JSON documents.
    app.config.setdefault('MAX_CONTENT_LENGTH', 1024 * 1024)

    # The API sits behind nginx on loopback, so without this every client is
    # 127.0.0.1: one shared rate-limit bucket for the whole install, and an
    # audit log that never shows who did what. Exactly one proxy hop is
    # trusted -- the address nginx appends -- so a client-sent X-Forwarded-For
    # cannot choose its own address. Set TRUSTED_PROXY_HOPS=0 when the API is
    # exposed without a reverse proxy.
    proxy_hops = int(os.environ.get('TRUSTED_PROXY_HOPS', '1'))
    if proxy_hops > 0:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxy_hops, x_proto=proxy_hops)

    # Initialize database
    init_db(app)

    # Initialize Rate Limiter
    # Protege contra brute-force e DDoS. memory:// keeps a separate counter in
    # each gunicorn worker (limits are effectively x4); set
    # RATELIMIT_STORAGE_URI=redis://... for limits shared by all workers. The
    # per-account lockout (models/security.py) is in the database and exact.
    storage_uri = os.environ.get('RATELIMIT_STORAGE_URI', 'memory://')

    limiter = Limiter(
        key_func=get_remote_address,
        app=app,
        default_limits=["200 per minute", "1000 per hour"],
        storage_uri=storage_uri,
        strategy="fixed-window"
    )

    # Log rate limit configuration
    app.logger.info(f"Rate limiter initialized with storage: {storage_uri}")

    # Handler para quando limite é excedido
    @app.errorhandler(429)
    def ratelimit_handler(e):
        return jsonify({
            'error': 'Rate limit exceeded',
            'message': str(e.description),
            'retry_after': e.get_response().headers.get('Retry-After', 60)
        }), 429

    # CORS. The SPA is served by the same nginx as the API, so a production
    # install needs none: it is enabled only for origins listed in CORS_ORIGINS
    # (comma-separated), or for the local dev servers outside production.
    # Authentication is a bearer header, never a cookie, so credentials are
    # not allowed cross-origin.
    cors_origins_env = os.environ.get('CORS_ORIGINS', '')
    if cors_origins_env:
        cors_origins = [origin.strip() for origin in cors_origins_env.split(',') if origin.strip()]
    elif not is_production():
        cors_origins = ["http://localhost:3000", "http://localhost:5173", "http://localhost:8080"]
    else:
        cors_origins = []

    if cors_origins:
        CORS(app, resources={
            r"/api/*": {
                "origins": cors_origins,
                "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"],
                "allow_headers": ["Content-Type", "Authorization"],
                "supports_credentials": False
            }
        })

    # Register API blueprints
    from api.auth import auth_api
    from api.dashboard import dashboard_api
    from api.zones import zones_api
    from api.users import users_api
    from api.backup import backup_api
    from api.settings import settings_api
    from api.slaves import slaves_api

    app.register_blueprint(auth_api)
    app.register_blueprint(dashboard_api)
    app.register_blueprint(zones_api)
    app.register_blueprint(users_api)
    app.register_blueprint(backup_api)
    app.register_blueprint(settings_api)
    app.register_blueprint(slaves_api)

    # Apply specific rate limits to critical endpoints. limiter.limit() returns
    # a wrapped view; it has to be put back into view_functions, otherwise the
    # endpoint ends up with no limit at all (not even the default one).
    def apply_limit(endpoint, limit):
        app.view_functions[endpoint] = limiter.limit(limit)(app.view_functions[endpoint])

    # Login and the other password/code checks: anti brute-force
    apply_limit('auth_api.login', "5 per minute")
    apply_limit('auth_api.change_password', "5 per minute")
    apply_limit('auth_api.verify_2fa', "5 per minute")
    apply_limit('auth_api.disable_2fa', "5 per minute")
    apply_limit('auth_api.regenerate_backup_codes', "5 per minute")
    apply_limit('auth_api.sso_callback', "10 per minute")

    # Slave enrollment: the token is the only credential
    apply_limit('slaves_api.get_slave_config', "10 per minute")
    apply_limit('slaves_api.register_slave', "10 per minute")
    apply_limit('slaves_api.slave_heartbeat', "30 per minute")

    # Backup run: 5 per hour (resource intensive)
    apply_limit('backup_api.run_backup', "5 per hour")

    # Zone creation: 10 per minute (prevent spam)
    apply_limit('zones_api.create_zone', "10 per minute")

    # Health check endpoint (always returns 200 for Docker)
    @app.route('/health')
    def health():
        from services.dns_service import DNSService
        try:
            dns = DNSService()
            server_status = dns.get_server_status()

            status = {
                'status': 'healthy',
                'service': 'dns-web-manager-api',
                'dns_master': server_status['master']['status'] == 'online',
                'dns_slave': server_status['slave']['status'] == 'online'
            }

            if not status['dns_master']:
                status['status'] = 'degraded'
        except Exception as e:
            app.logger.error(f"Health check failed: {e}")
            status = {
                'status': 'degraded',
                'service': 'dns-web-manager-api'
            }

        # Always return 200 for Docker health check
        return jsonify(status), 200

    # API root info
    @app.route('/api')
    def api_info():
        return jsonify({
            'name': 'PRIVUM DNS Manager API',
            'version': '2.0.0',
            # AGPLv3 section 13: users interacting with this service over a
            # network must be offered the Corresponding Source. If you deploy a
            # MODIFIED version, point 'source' at your own published sources.
            'license': 'AGPL-3.0-or-later',
            'source': os.environ.get(
                'SOURCE_URL', 'https://github.com/privum-cloud/bind9_web_manager'
            ),
            'endpoints': {
                'auth': '/api/auth',
                'dashboard': '/api/dashboard',
                'zones': '/api/zones',
                'users': '/api/users',
                'backup': '/api/backup',
                'settings': '/api/settings'
            }
        })

    # Error handlers
    @app.errorhandler(404)
    def not_found(error):
        return jsonify({'error': 'Not found'}), 404

    @app.errorhandler(500)
    def internal_error(error):
        return jsonify({'error': 'Internal server error'}), 500

    return app


# Create app instance
app = create_app()


if __name__ == '__main__':
    # Development server. Loopback only: Werkzeug's debugger executes code for
    # whoever can reach it, so it is opt-in (FLASK_DEBUG=1) and never bound to
    # the network unless DEV_HOST says so.
    host = os.environ.get('DEV_HOST', '127.0.0.1')
    debug = os.environ.get('FLASK_DEBUG', '0') == '1'

    print("=" * 50)
    print("PRIVUM DNS Manager API Server v2.0.0")
    print("=" * 50)
    print(f"Zones path: {app.config['ZONES_PATH']}")
    print(f"DNS Master: {app.config['DNS_MASTER_HOST']}")
    print(f"Running on: http://{host}:5000")
    print("=" * 50)

    app.run(host=host, port=5000, debug=debug)
