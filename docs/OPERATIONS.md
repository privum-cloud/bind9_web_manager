# Operations

Day-to-day running of a PRIVUM DNS Manager install: services, logs, where things live, and how to
get out of trouble.

## Services

| Service | What it is |
|---|---|
| `dns-manager-api` | The Flask API under gunicorn, bound to `127.0.0.1:5000` |
| `named` | BIND 9 itself |
| `nginx` | Serves the web UI and reverse-proxies `/api` |

```bash
sudo systemctl status dns-manager-api named nginx
sudo systemctl restart dns-manager-api
sudo systemctl restart named
sudo systemctl restart nginx
```

On a secondary server only `named` runs, plus the zone-sync agent (`slave-agent`).

## Logs

```bash
# API
journalctl -u dns-manager-api -f
tail -f /var/log/dns-manager/error.log

# BIND 9
tail -f /var/log/named/named.log

# nginx
tail -f /var/log/nginx/access.log
```

## File locations

| Path | What's there |
|---|---|
| `/opt/dns-manager/` | Application install |
| `/opt/dns-manager/.env` | Configuration, including `FLASK_SECRET_KEY` and `MFA_ENCRYPTION_KEY` (keep a copy of the latter off the server: see [Back up the 2FA encryption key](#back-up-the-2fa-encryption-key)) |
| `/opt/dns-manager/data/` | SQLite database |
| `/opt/dns-manager/backups/` | Backups |
| `/opt/dns-manager/admin-password.txt` | Admin password from install time |
| `/opt/dns-manager/slave-token.txt` | Secondary-server token from install time |
| `/var/www/dns-manager/` | Built web UI |
| `/var/lib/bind/zones/` | Zone files (Ubuntu/Debian) |
| `/var/named/zones/` | Zone files (RHEL/Rocky) |
| `/etc/bind/` | BIND 9 config (Ubuntu/Debian) |
| `/etc/named/` | BIND 9 config (RHEL/Rocky) |

The database is at `/opt/dns-manager/data/dns_manager.db` on a default install. **Back it up
before any manual change.**

## Firewall

The installer adds these rules to ufw or firewalld but does not switch the firewall on. Nothing
else needs to be reachable from the network:

| Host | Port | From | What |
|---|---|---|---|
| both | 22/tcp (or sshd's port) | admins | SSH |
| both | 53/tcp, 53/udp | clients, the other DNS servers | DNS, zone transfers (TCP), NOTIFY (UDP) |
| primary | 80/tcp (443/tcp with TLS) | users, secondaries | web UI and API; secondaries call it for enrollment, heartbeat and the zone list |
| secondary | 5001/tcp | the primary only | slave agent: it edits BIND's configuration |

The API (`127.0.0.1:5000`) and `rndc` (`127.0.0.1:953`) listen on loopback only. Everything the
servers start themselves (zone transfers from the secondary, pushes from the primary) is
outbound and needs no inbound rule on the side that starts it.

To switch ufw on remotely without risking your own session, schedule an automatic undo first,
check from a **new** SSH connection, then cancel it:

```bash
sudo systemd-run --on-active=300 --unit=ufw-safety ufw disable   # undo in 5 minutes
sudo ufw enable
# new terminal: ssh in again, dig @server, open the UI...
sudo systemctl stop ufw-safety.timer                              # keep the firewall on
```

Check the address list in the agent rule (`ufw status`) if the primary ever changes address.

## Secondary-server tokens

The master installer generates a 24-hour token and writes it to
`/opt/dns-manager/slave-token.txt`. To mint another one later, call the API as an admin:

```bash
curl -X POST http://<primary-ip>/api/slaves/tokens \
  -H "Authorization: Bearer <JWT>" \
  -H "Content-Type: application/json"
```

Tokens are single-use and expire. List or revoke them with `GET` and
`DELETE /api/slaves/tokens/<id>`.

## Troubleshooting

### Zone changes aren't reaching the secondary

Check, in order:

1. `rndc reload` succeeded on the primary — the API reports "updated but reload failed" if not.
2. The zone's serial actually incremented (`dig @<primary> <zone> SOA`).
3. The secondary has the zone in its `named.conf.local`.
4. AXFR is permitted: the secondary's IP is in `allow-transfer` on the primary.

```bash
# Ask the secondary what it thinks the serial is
dig @<secondary-ip> <zone> SOA +short

# Force a transfer
sudo rndc retransfer <zone>
```

### A secondary's "last seen" never changes

Each secondary reports in every 5 minutes from root's crontab. Earlier versions of the installer
left that crontab **empty** on a host that had none, so freshly installed secondaries never
sent a heartbeat on their own. On the secondary:

```bash
sudo crontab -l | grep dns-manager-heartbeat     # nothing printed = not scheduled
( sudo crontab -l 2>/dev/null; echo "*/5 * * * * /usr/local/bin/dns-manager-heartbeat.sh" ) | sudo crontab -
sudo /usr/local/bin/dns-manager-heartbeat.sh     # report in now
```

Only the "last seen" time depends on this; zone sync does not.

### Reset a user's 2FA

If someone loses access to their authenticator app:

```bash
sudo /opt/dns-manager/venv/bin/python3 -c "
import sys
sys.path.insert(0, '/opt/dns-manager')
from app import app
from models import User, db
with app.app_context():
    user = User.get_by_username('USERNAME')
    user.totp_enabled = False
    user.totp_secret = None
    user.backup_codes = None
    db.session.commit()
    print('2FA reset for user:', user.username)
"
```

### Reset the admin password

```bash
sudo /opt/dns-manager/venv/bin/python3 -c "
import sys
sys.path.insert(0, '/opt/dns-manager')
from app import app
from models import User, UserSecurity, LoginThrottle, db
with app.app_context():
    user = User.get_by_username('admin')
    user.set_password('NEW_PASSWORD')
    db.session.commit()
    # Sign out every session of the old password and clear any lockout.
    UserSecurity.revoke_all_tokens(user.id)
    LoginThrottle.clear(user.id)
    print('Password reset for admin')
"
```

### Unlock an account

Lockout clears by itself after `lockout_duration` minutes. To clear it now:

```bash
sudo /opt/dns-manager/venv/bin/python3 -c "
import sys
sys.path.insert(0, '/opt/dns-manager')
from app import app
from models import User, LoginThrottle
with app.app_context():
    user = User.get_by_username('USERNAME')
    LoginThrottle.clear(user.id)
    print('Unlocked', user.username)
"
```

### The API won't start

```bash
journalctl -u dns-manager-api -n 50 --no-pager
```

Most common causes: a missing or too-short `FLASK_SECRET_KEY` or `MFA_ENCRYPTION_KEY` in
`/opt/dns-manager/.env` (an upgrade from a version before 2FA encryption needs the latter:
re-run the installer, or add `MFA_ENCRYPTION_KEY=` followed by the output of
`python3 -c "import secrets; print(secrets.token_hex(32))"`), a database file the
`dns-manager` user can't write, or port 5000 already taken.

### Back up the 2FA encryption key

A database backup alone does not bring 2FA back: the TOTP secrets and backup codes in it only
open with the `MFA_ENCRYPTION_KEY` they were written under. Keep a copy of the key off the
server, and **apart from the database backups** (a password manager or secret store), so that a
single stolen backup never holds both.

```bash
# The key itself
sudo grep '^MFA_ENCRYPTION_KEY=' /opt/dns-manager/.env
# A fingerprint, to check a stored copy against the server without showing the key
sudo grep '^MFA_ENCRYPTION_KEY=' /opt/dns-manager/.env | cut -d= -f2- | tr -d '\n' | sha256sum | cut -c1-12
```

On a rebuilt server, put the line back in `/opt/dns-manager/.env` before the API starts. The
installer keeps an existing key and only generates one when it is missing. Copy the key again
after every rotation.

### Rotate the 2FA encryption key

TOTP secrets and backup codes are stored encrypted under `MFA_ENCRYPTION_KEY`. To change the
key without disabling anyone's 2FA:

1. In `/opt/dns-manager/.env`, add `MFA_ENCRYPTION_OLD_KEYS=<current key>` and set
   `MFA_ENCRYPTION_KEY` to a new random value.
2. `sudo systemctl restart dns-manager-api`. At startup everything is re-encrypted under the
   new key.
3. Remove the `MFA_ENCRYPTION_OLD_KEYS` line and restart again.

If the key is lost, the API logs `cannot be decrypted` for each user with 2FA. Those users
cannot log in until their 2FA is reset (below), after which they enrol again.

`FLASK_SECRET_KEY` is independent of it: rotating that one only ends every session.

### Health check

```bash
curl -s http://127.0.0.1:5000/health
```

Returns `healthy` when the API is up and BIND responds, `degraded` otherwise. It always returns
HTTP 200 — read the body, not the status code.
