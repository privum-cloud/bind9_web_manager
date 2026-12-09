# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in PRIVUM DNS Manager, please report it privately:

1. **Do not** open a public issue, pull request or discussion.
2. Report it through GitHub's private vulnerability reporting: open the repository's
   **Security** tab and choose **Report a vulnerability**, or go straight to
   <https://github.com/privum-cloud/bind9_web_manager/security/advisories/new>. Only the maintainers can see the report.
3. Include:
   - Description of the vulnerability
   - Steps to reproduce
   - Potential impact
   - Suggested fix (if any)

We will acknowledge receipt within 48 hours and provide a detailed response within 7 days.

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 2.0.x   | :white_check_mark: |
| < 2.0   | :x:                |

## Security Best Practices

### Installation Security

1. **Use strong secrets**
   ```bash
   # Generate a secure secret key
   python3 -c "import secrets; print(secrets.token_hex(32))"
   ```

2. **Change default passwords immediately**
   - The installer generates a random admin password; the API refuses every call
     except a password change until it has been replaced
   - Delete `/opt/dns-manager/admin-password.txt` after noting the password
   - There is no built-in default password: running the API by hand seeds `admin` with
     `ADMIN_INITIAL_PASSWORD`, or with a random password printed once

3. **Enable HTTPS**
   ```nginx
   # /etc/nginx/sites-available/dns-manager
   server {
       listen 443 ssl;
       ssl_certificate /etc/ssl/certs/dns-manager.crt;
       ssl_certificate_key /etc/ssl/private/dns-manager.key;
       # ... rest of config
   }
   ```

### Network Security

1. **Firewall Configuration**
   ```bash
   # Allow DNS only from trusted networks
   ufw allow from 192.168.0.0/16 to any port 53

   # Allow web interface only from management network
   ufw allow from 10.0.0.0/8 to any port 443
   ```

2. **Restrict zone transfers**
   - Zone transfers (AXFR) should only be allowed to known slave servers
   - The default configuration restricts this in `named.conf.options`

3. **Slave agent port (TCP 5001)**
   - The agent edits BIND's configuration as root. The installer opens 5001 to the master's
     address only, and the agent itself refuses callers other than `MASTER_IP` (plus
     `AGENT_ALLOW_FROM` in `slave.conf`), on top of the bearer token
   - Master ↔ slave traffic is plain HTTP: keep it on a trusted network or a VPN

3. **DNS query logging**
   - Enable query logging for security monitoring
   - Logs are stored in `/var/log/named/named.log`

### Authentication Security

1. **Enable Two-Factor Authentication**
   - Go to Profile > Security > Enable 2FA
   - Use a TOTP app like Google Authenticator or Authy
   - Store backup codes securely
   - Back up `MFA_ENCRYPTION_KEY` from `/opt/dns-manager/.env` whenever you back up the
     database, but keep it apart from those backups: without the key nobody can pass 2FA, and
     every 2FA user has to be reset and enrol again

2. **SSO Integration (Recommended for enterprises)**
   - Configure Keycloak or another OIDC provider
   - Centralized authentication and audit logging
   - Group-based role mapping

3. **Password Policy**
   - Minimum 12 characters, enforced by the API (`MIN_PASSWORD_LENGTH` in `api/auth.py`)
   - A password set by an administrator must be changed at next login

4. **Account lockout**
   - After `max_login_attempts` failures (default 5) from one address, that address is locked
     out of that account for `lockout_duration` minutes (default 15). Wrong 2FA codes and
     wrong current passwords count too. Setting `max_login_attempts` to 0 disables lockout
   - The lock is per (account, address), so nobody can lock another person - or the
     break-glass `admin` - out by guessing from their own machine. See "Unlock an account" in
     `docs/OPERATIONS.md`

### API Security

1. **CORS Configuration**
   - The bundled UI is served from the same origin as the API and needs no CORS. In
     production no cross-origin access is allowed unless you list origins:
   ```bash
   # In .env - only if another site must call the API from a browser
   CORS_ORIGINS=https://dns.example.com,https://admin.example.com
   ```

2. **Rate Limiting** (per client address, as seen by nginx)
   - Login, password change, 2FA: 5 per minute
   - Slave enrollment endpoints: 10 per minute
   - API: 200 per minute, 1000 per hour
   - Backup: 5 per hour
   - Counters live in each gunicorn worker's memory, so the effective limit is the configured
     one times the number of workers (4). Point `RATELIMIT_STORAGE_URI` at Redis for exact limits

3. **API tokens**
   - HS256 JWTs signed with `FLASK_SECRET_KEY`; the API refuses to start in production without
     a key of at least 32 characters
   - Valid for 12 hours; local sessions can be renewed with `/api/auth/refresh` for up to 7 days
     from the login, SSO sessions cannot (sign in again)
   - Revoked server-side on logout and on refresh; every token of a user is revoked when their
     password, role, status or user name changes
   - Kept by the browser in `localStorage`. The Content-Security-Policy in the nginx config is
     what keeps injected script from reading it: keep it when customising the site config

4. **Slave enrollment tokens**
   - Single use, short-lived, stored hashed, and bound to the first address that presents them
   - Sent in the `X-Slave-Token` header; never returned by the API after creation

### Database Security

1. **SQLite (default)**
   - Database file has 600 permissions, its directory 750, owned by the service user
   - Located in `/opt/dns-manager/data/`
   - Holds password hashes, the slave enrollment token hashes, and the users' TOTP secrets and
     backup codes, which are encrypted (Fernet: AES-128-CBC with HMAC-SHA256) under
     `MFA_ENCRYPTION_KEY` from the 0600 `.env`. A copy of the database file alone does not
     reveal anyone's second factor. Someone with root on the server can read both the key and
     the database, so this does not protect against that.
   - Regular backups recommended

2. **PostgreSQL (optional)**
   - Use strong database passwords
   - Enable SSL connections
   - Restrict network access

### Backup Security

1. **Protect backups**
   - Backup archives contain the zone files and named.conf.local; they are written 0600
   - Backups are not encrypted: copy them off the host only to storage with restricted access
   - A restore only accepts regular `zones/db.*` files from the archive, validates each with
     `named-checkzone`, and takes a `-pre-restore` snapshot first

2. **Retention Policy**
   - Default: 7 daily, 4 weekly, 12 monthly
   - Old backups are automatically deleted

### Audit Logging

All administrative actions are logged including:
- User authentication (success/failure)
- Zone creation, modification, deletion
- Record changes
- User management
- Configuration changes

Logs are stored in the database and can be viewed in the web interface under **Audit Log**.

## Security Checklist

### Before Going to Production

- [ ] Changed admin password from installation default
- [ ] Deleted `/opt/dns-manager/admin-password.txt`
- [ ] Enabled HTTPS with valid SSL certificate
- [ ] Configured firewall rules
- [ ] Enabled 2FA for all admin accounts
- [ ] Reviewed CORS origins in `.env`
- [ ] Set up backup schedule
- [ ] Tested backup restoration
- [ ] Configured log monitoring/alerting

### Regular Maintenance

- [ ] Review audit logs weekly
- [ ] Rotate SSL certificates before expiration
- [ ] Update system packages monthly
- [ ] Test backups quarterly
- [ ] Review user access annually

## Known Security Considerations

1. **DNS Amplification**
   - Recursion is disabled by default
   - Only authoritative queries are served

2. **Zone File Injection**
   - Zone names, record names, types, values and SOA fields are parsed and validated per
     record type (`web-manager/services/validation.py`); anything carrying a newline, a `$`
     directive or a value that does not parse is refused before it reaches a zone file
   - TXT data is quoted and escaped by the server
   - Every change is checked with `named-checkzone` / `named-checkconf` before it is written,
     and rolled back if BIND does not load it

3. **Session Management**
   - Stateless JWTs with a server-side revocation list (see "API tokens")
   - The web UI is served over plain HTTP until HTTPS is configured: until then passwords and
     tokens cross the network unencrypted

## Compliance

This software can be configured to meet common compliance requirements:

- **Access Control**: RBAC with Admin/Operator/Viewer roles
- **Audit Trail**: Complete logging of all changes
- **Data Protection**: Encryption in transit (HTTPS), secure storage
- **Authentication**: 2FA, SSO support

---

For other security questions, use the same private reporting form: <https://github.com/privum-cloud/bind9_web_manager/security/advisories/new>.
