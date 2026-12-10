"""API smoke test: authentication, roles, rate limits, slave enrollment and
input validation. Needs no root and no BIND (zone writes are covered by
tests/integration).

    cd web-manager && pip install -r requirements.txt
    python ../tests/api_smoke.py
"""
import base64, os, sys, tempfile, json, time
d = tempfile.mkdtemp()
os.environ['DATABASE_URL'] = f'sqlite:///{d}/t.db'
os.environ['ADMIN_INITIAL_PASSWORD'] = 'InitialPassw0rd!!'
os.environ['TRUSTED_PROXY_HOPS'] = '1'
os.environ.pop('FLASK_SECRET_KEY', None)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'web-manager'))
import jwt as pyjwt
from app import app
from models import db, User
c = app.test_client()
R = []
def check(name, cond, extra=''):
    cond = bool(cond)
    R.append(cond); print(('PASS' if cond else 'FAIL'), name, extra)
def login(u, p, ip='198.51.100.1', code=None):
    body = {'username': u, 'password': p}
    if code: body['totp_code'] = code
    return c.post('/api/auth/login', json=body, headers={'X-Forwarded-For': ip})
def H(t): return {'Authorization': f'Bearer {t}'}

r = login('admin', 'admin'); check('admin/admin rejected', r.status_code == 401)
r = login('admin', 'InitialPassw0rd!!'); check('admin initial login', r.status_code == 200, r.status_code)
tok = r.json['token']
r = c.get('/api/users', headers=H(tok)); check('must_change_password blocks API', r.status_code == 403 and r.json.get('must_change_password'), r.status_code)
r = c.get('/api/auth/me', headers=H(tok)); check('/me allowed while pending', r.status_code == 200)
r = c.post('/api/auth/change-password', json={'current_password':'InitialPassw0rd!!','new_password':'short'}, headers=H(tok)); check('short password refused', r.status_code == 400, r.json)
r = c.post('/api/auth/change-password', json={'current_password':'InitialPassw0rd!!','new_password':'A-much-longer-pass1'}, headers=H(tok)); check('password changed', r.status_code == 200, r.json.get('message'))
new = r.json['token']
r = c.post('/api/auth/change-password', json={'current_password':'A-much-longer-pass1','new_password':'A-much-longer-pass1'}, headers=H(new)); check('password reuse refused', r.status_code == 400, r.json)
r = c.get('/api/users', headers=H(tok)); check('old token dead after password change', r.status_code == 401, r.status_code)
r = c.get('/api/users', headers=H(new)); check('new token works', r.status_code == 200, r.status_code)

# forged tokens
for label, key in [('default key','change-me-in-production-please'), ('empty key','')]:
    try:
        f = pyjwt.encode({'username':'admin','user_id':1,'jti':'x','ep':1,'exp':int(time.time())+600}, key, algorithm='HS256')
    except Exception as e:
        f = None
    r = c.get('/api/users', headers=H(f)) if f else None
    check(f'forged token ({label}) rejected', (r is None) or r.status_code == 401)
none = pyjwt.encode({'username':'admin','user_id':1,'jti':'x','ep':1,'exp':int(time.time())+600}, None, algorithm='none')
r = c.get('/api/users', headers=H(none)); check('alg none rejected', r.status_code == 401)

# users + roles
r = c.post('/api/users', json={'username':'op','email':'op@example.com','password':'Operator-pass-123','role':'operator'}, headers=H(new)); check('create operator', r.status_code == 201, r.json)
opid = r.json['user']['id']
r = c.post('/api/users', json={'username':'vw','email':'vw@example.com','password':'Viewer-pass-12345','role':'viewer'}, headers=H(new)); check('create viewer', r.status_code == 201)
with app.app_context():
    for u in User.query.filter(User.username.in_(['op','vw'])): u.must_change_password = False
    db.session.commit()
op = login('op','Operator-pass-123', ip='198.51.100.2').json['token']
vw = login('vw','Viewer-pass-12345', ip='198.51.100.3').json['token']
check('operator cannot list users', c.get('/api/users', headers=H(op)).status_code == 403)
check('viewer cannot create zone', c.post('/api/zones', json={'name':'x.example','primary_ns':'ns1.x.example','admin_email':'a@x.example'}, headers=H(vw)).status_code == 403)
r = c.get('/api/dashboard/activity', headers=H(vw)); acts = r.json['activity']
check('viewer audit redacted', all(a['ip_address'] is None and a['new_value'] is None for a in acts) and not any(a['type']=='login_failed' for a in acts))
r = c.get('/api/dashboard/activity', headers=H(new)); check('admin audit has real client IP', any(a['ip_address'] == '198.51.100.1' for a in r.json['activity']), set(a['ip_address'] for a in r.json['activity']))
check('viewer cannot read backup settings', c.get('/api/backup/settings', headers=H(vw)).status_code == 403)

# last admin guard
r = c.put('/api/users/1', json={'role':'viewer'}, headers=H(new)); check('last admin cannot be demoted', r.status_code == 400, r.json)
r = c.put('/api/users/1', json={'active': False}, headers=H(new)); check('last admin cannot be deactivated', r.status_code == 400)

# role change revokes tokens
r = c.put(f'/api/users/{opid}', json={'role':'viewer'}, headers=H(new)); check('demote operator', r.status_code == 200)
check('operator old token revoked on role change', c.get('/api/zones', headers=H(op)).status_code == 401)

# logout revokes
check('viewer token works', c.get('/api/zones', headers=H(vw)).status_code == 200)
c.post('/api/auth/logout', headers=H(vw))
check('token dead after logout', c.get('/api/zones', headers=H(vw)).status_code == 401)

# refresh
r = c.post('/api/auth/refresh', headers=H(new)); check('refresh ok', r.status_code == 200)
new2 = r.json['token']
check('refreshed-away token revoked', c.get('/api/users', headers=H(new)).status_code == 401)
check('refreshed token works', c.get('/api/users', headers=H(new2)).status_code == 200)

# rate limit per IP + XFF spoof
codes = [login('nobody','x'*12, ip='203.0.113.9').status_code for _ in range(8)]
check('login rate limit enforced (429 after 5)', codes[:5] == [401]*5 and 429 in codes[5:], codes)
r = c.post('/api/auth/login', json={'username':'nobody','password':'x'*12}, headers={'X-Forwarded-For':'1.1.1.1, 203.0.113.9'})
check('client-supplied XFF prefix does not escape the bucket', r.status_code == 429, r.status_code)
check('other client not affected', login('nobody','x'*12, ip='203.0.113.10').status_code == 401)

# lockout per account (different IPs)
codes = [login('vw','wrong-password-xx', ip='203.0.113.20').status_code for i in range(6)]
check('account locks for that address after 5 failures', codes[:5] == [401]*5 and codes[5] == 429, codes)
check('correct password refused from the locked address', login('vw','Viewer-pass-12345', ip='203.0.113.20').status_code == 429)
check('same account still usable from another address', login('vw','Viewer-pass-12345', ip='203.0.113.40').status_code == 200)

# TOTP replay
import pyotp
with app.app_context():
    u = User.query.filter_by(username='admin').first(); u.totp_secret = pyotp.random_base32(); u.totp_enabled = True; db.session.commit(); sec = u.totp_secret
code = pyotp.TOTP(sec).now()
r1 = login('admin','A-much-longer-pass1', ip='203.0.113.50', code=code)
r2 = login('admin','A-much-longer-pass1', ip='203.0.113.51', code=code)
check('TOTP accepted once', r1.status_code == 200, r1.status_code); check('TOTP replay refused', r2.status_code == 401, r2.status_code)

# 2FA enable/disable rotates sessions
r = c.post('/api/users', json={'username':'tf','email':'tf@example.com','password':'Twofactor-pass-123','role':'viewer'}, headers=H(new2))
with app.app_context():
    u = User.query.filter_by(username='tf').first(); u.must_change_password = False; db.session.commit()
a = login('tf','Twofactor-pass-123', ip='203.0.113.81').json['token']
b = login('tf','Twofactor-pass-123', ip='203.0.113.82').json['token']
r = c.post('/api/auth/2fa/setup', headers=H(a)); sec2 = r.json.get('secret')
qr = r.json.get('qr_code') or ''
qr_svg = base64.b64decode(qr.split(',', 1)[1]).decode() if qr.startswith('data:image/svg+xml;base64,') else ''
check('2FA QR code is an SVG with a white background', '<svg' in qr_svg and 'viewBox' in qr_svg
      and 'fill="white"' in qr_svg, qr[:60])
check('2FA setup works without Pillow', 'PIL' not in sys.modules)
r = c.post('/api/auth/2fa/verify', json={'code': pyotp.TOTP(sec2).now()}, headers=H(a))
check('2FA enable returns a new token', r.status_code == 200 and r.json.get('token'), (r.status_code, r.json))
a2 = r.json.get('token')
tf_codes = r.json.get('backup_codes') or []
check('other session dead after 2FA enable', c.get('/api/zones', headers=H(b)).status_code == 401)
check('rotated session works', c.get('/api/zones', headers=H(a2)).status_code == 200)
check('CORS not offered to a foreign origin', 'Access-Control-Allow-Origin' not in c.get('/api', headers={'Origin':'https://evil.example'}).headers)

# a deleted account's tokens do not pass to a new account that gets its id
r = c.post('/api/users', json={'username':'zz','email':'zz@example.com','password':'Zz-password-12345','role':'viewer'}, headers=H(new2))
zid = r.json['user']['id']
with app.app_context():
    u = db.session.get(User, zid); u.must_change_password = False; db.session.commit()
old_zz = login('zz','Zz-password-12345', ip='203.0.113.90').json['token']
c.delete(f'/api/users/{zid}', headers=H(new2))
time.sleep(1.1)
r = c.post('/api/users', json={'username':'zz','email':'zz@example.com','password':'Zz-password-67890','role':'admin'}, headers=H(new2))
check('recreated user reuses the id', r.status_code == 201 and r.json['user']['id'] == zid, (r.status_code, r.json.get('user', {}).get('id'), zid))
check("old account's token rejected for the new account", c.get('/api/users', headers=H(old_zz)).status_code == 401)

# 2FA material is encrypted at rest
import sqlite3, subprocess, secrets as _secrets
from models import mfa_crypto
dbfile = os.environ['DATABASE_URL'].replace('sqlite:///', '')
def raw(username):
    con = sqlite3.connect(dbfile)
    try:
        return con.execute('select totp_secret, backup_codes from users where username=?', (username,)).fetchone()
    finally:
        con.close()
rs, rb = raw('tf')
check('TOTP secret stored encrypted', rs and rs.startswith('gAAAAA') and sec2 not in rs, (rs or '')[:12])
check('backup codes stored encrypted', rb and isinstance(json.loads(rb), str) and not any(code in rb for code in tf_codes), (rb or '')[:20])
with app.app_context():
    u = User.query.filter_by(username='tf').first()
    check('model still reads the secret and codes', u.totp_secret == sec2 and u.backup_codes == tf_codes and len(tf_codes) == 8)

# rows written in plaintext by older versions are encrypted at startup
legacy_secret = pyotp.random_base32()
app.config['MFA_ENCRYPTION_KEY'] = _secrets.token_hex(32)  # what a configured install has
app.config['MFA_ENCRYPTION_KEY_EPHEMERAL'] = False
con = sqlite3.connect(dbfile)
con.execute("update users set totp_secret=?, backup_codes=?, totp_enabled=1, must_change_password=0 where username='zz'",
            (legacy_secret, json.dumps(['AAAA1111', 'BBBB2222', 'CCCC3333'])))
con.commit(); con.close()
app.config['MFA_ENCRYPTION_KEY_EPHEMERAL'] = True
with app.app_context():
    mfa_crypto.migrate_mfa_storage()
check('throwaway dev key never encrypts stored plaintext', raw('zz')[0] == legacy_secret, raw('zz')[0][:12])
app.config['MFA_ENCRYPTION_KEY_EPHEMERAL'] = False
with app.app_context():
    mfa_crypto.migrate_mfa_storage()
rs, rb = raw('zz')
check('legacy plaintext secret encrypted at startup', rs.startswith('gAAAAA') and legacy_secret not in rs, rs[:12])
check('legacy backup codes encrypted at startup', isinstance(json.loads(rb), str) and 'AAAA1111' not in rb, rb[:20])
with app.app_context():
    mfa_crypto.migrate_mfa_storage()
check('second startup leaves encrypted rows alone', raw('zz') == (rs, rb))
r = login('zz', 'Zz-password-67890', ip='203.0.113.100', code=pyotp.TOTP(legacy_secret).now())
check('TOTP login works after migration', r.status_code == 200, (r.status_code, r.json))
r = login('zz', 'Zz-password-67890', ip='203.0.113.101', code='aaaa-1111')
check('backup code accepted', r.status_code == 200, (r.status_code, r.json))
r = login('zz', 'Zz-password-67890', ip='203.0.113.102', code='AAAA1111')
check('backup code accepted only once', r.status_code == 401, r.status_code)
r = login('zz', 'Zz-password-67890', ip='203.0.113.103', code='\u00e9\u00e9\u00e9\u00e9')
check('non-ASCII code refused without an error', r.status_code == 401, r.status_code)

# key rotation through MFA_ENCRYPTION_OLD_KEYS
old_key = app.config['MFA_ENCRYPTION_KEY']
app.config['MFA_ENCRYPTION_KEY'] = _secrets.token_hex(32)
app.config['MFA_ENCRYPTION_OLD_KEYS'] = old_key
with app.app_context():
    mfa_crypto.migrate_mfa_storage()
rs2, rb2 = raw('zz')
app.config['MFA_ENCRYPTION_OLD_KEYS'] = ''
check('rotation re-encrypts under the new key', rs2 != rs and rb2 != rb)
r = login('zz', 'Zz-password-67890', ip='203.0.113.104', code='BBBB2222')
check('2FA works with only the new key after rotation', r.status_code == 200, (r.status_code, r.json))

# a wrong key locks 2FA users out, cleanly
good_key = app.config['MFA_ENCRYPTION_KEY']
app.config['MFA_ENCRYPTION_KEY'] = _secrets.token_hex(32)
r = login('zz', 'Zz-password-67890', ip='203.0.113.105', code='CCCC3333')
check('undecryptable 2FA data: 401, not 500', r.status_code == 401, r.status_code)
before = raw('zz')
with app.app_context():
    mfa_crypto.migrate_mfa_storage()
check('startup with a wrong key changes nothing', raw('zz') == before)
app.config['MFA_ENCRYPTION_KEY'] = good_key
r = login('zz', 'Zz-password-67890', ip='203.0.113.106', code='CCCC3333')
check('right key back: 2FA works again', r.status_code == 200, (r.status_code, r.json))

# production does not start without the key
env = dict(os.environ, FLASK_ENV='production', FLASK_SECRET_KEY=_secrets.token_hex(32))
env.pop('MFA_ENCRYPTION_KEY', None)
p = subprocess.run([sys.executable, '-c', 'import app'], cwd=os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'web-manager'),
                   env=env, capture_output=True, text=True, timeout=120)
check('production refuses to start without MFA_ENCRYPTION_KEY', p.returncode != 0 and 'MFA_ENCRYPTION_KEY is missing' in p.stderr, p.stderr[-300:])
env['MFA_ENCRYPTION_KEY'] = _secrets.token_hex(32)
p = subprocess.run([sys.executable, '-c', 'import app'], cwd=os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'web-manager'),
                   env=env, capture_output=True, text=True, timeout=120)
check('production starts with it', p.returncode == 0, p.stderr[-300:])

# slave endpoints
check('/api/slaves/zones requires a slave', c.get('/api/slaves/zones', headers={'X-Forwarded-For':'203.0.113.60'}).status_code == 401)
check('/api/slaves/config bad token', c.get('/api/slaves/config?token=bogus', headers={'X-Forwarded-For':'203.0.113.60'}).status_code == 401)
adm = new2
r = c.post('/api/slaves/tokens', json={}, headers=H(adm)); check('enrollment token created', r.status_code == 200 and len(r.json['token']['token']) > 30, r.status_code)
et = r.json['token']['token']
r = c.get('/api/slaves/tokens', headers=H(adm)); check('token list does not expose values', all('token' not in t for t in r.json['tokens']))
r = c.post('/api/slaves/config', headers={'X-Slave-Token': et, 'X-Forwarded-For':'203.0.113.70'}); check('config via header ok, no rndc key', r.status_code == 200 and 'rndc_key' not in r.json, r.status_code)
r = c.get('/api/slaves/config', headers={'X-Slave-Token': et, 'X-Forwarded-For':'203.0.113.71'}); check('token pinned to first IP (replay from other host refused)', r.status_code == 401, r.status_code)
r = c.post('/api/slaves/register', json={'token': et, 'ip_address': '198.51.100.200', 'hostname':'s1'}, headers={'X-Forwarded-For':'203.0.113.70'})
check('register refuses an address other than the connection', r.status_code == 400, (r.status_code, r.json))
for bad in ['192.0.2.1; }; controls { inet * allow { any; } keys {"rndc-key";}; }; acl "z" { none', '203.0.113.5:8080/x#', 'evil.example.com', '0.0.0.0']:
    r = c.post('/api/slaves/register', json={'token': et, 'ip_address': bad, 'hostname':'s1'}, headers={'X-Forwarded-For':'203.0.113.70'})
    check(f'register rejects ip {bad[:24]!r}', r.status_code == 400, r.status_code)
r = c.post('/api/slaves/register', json={'token': et, 'ip_address': '203.0.113.70', 'hostname':'s1; evil'}, headers={'X-Forwarded-For':'203.0.113.70'}); check('register rejects bad hostname', r.status_code == 400)
r = c.post('/api/slaves/register', json={'token': et, 'ip_address': '203.0.113.99', 'hostname':'s1.example.com'}, headers={'X-Forwarded-For':'203.0.113.99'}); check('register from non-pinned IP refused', r.status_code == 401, r.status_code)
r = c.post('/api/slaves/register', json={'token': et, 'ip_address': '203.0.113.70', 'hostname':'s1.example.com'}, headers={'X-Forwarded-For':'203.0.113.70'}); check('register ok', r.status_code == 200, (r.status_code, r.json))
r = c.post('/api/slaves/register', json={'token': et, 'ip_address': '203.0.113.70'}, headers={'X-Forwarded-For':'203.0.113.70'}); check('token single use', r.status_code == 401)
check('registered slave may read zone list', c.get('/api/slaves/zones', headers={'X-Forwarded-For':'203.0.113.70'}).status_code == 200)
r = c.post('/api/slaves/heartbeat', json={'ip_address':'203.0.113.70'}, headers={'X-Forwarded-For':'203.0.113.88'}); check('heartbeat spoof from other IP refused', r.status_code == 404, r.status_code)
r = c.post('/api/slaves/heartbeat', json={}, headers={'X-Forwarded-For':'203.0.113.70'}); check('heartbeat ok, minimal body', r.status_code == 200 and r.json == {'status':'ok'}, r.json)
# zone pushes run in threads after the request has committed (and expired
# its ORM objects): they must not touch the database
import threading as _threading
import services.slave_notifier as notifier
thread_errors, pushed = [], []
_threading.excepthook = lambda args: thread_errors.append(repr(args.exc_value))
class _Resp:
    status_code = 200
    text = 'ok'
def _slow_post(url, **kw):
    time.sleep(0.3)  # the request commits and leaves its context meanwhile
    pushed.append(url)
    return _Resp()
notifier.requests.post = _slow_post
notifier._load_token = lambda: 't' * 64
with app.app_context():
    notifier.notify_zone_added('push-check.example')
    db.session.commit()  # what audit_log() does right after, in the request
    db.session.expire_all()
time.sleep(1.0)
check('zone push reaches the registered slave', any('203.0.113.70:5001/zones' in u for u in pushed), pushed)
check('push thread does not touch the database', thread_errors == [], thread_errors)

# zone/record validation at API (no BIND here)
for body in [{'name':'a"b.com','primary_ns':'ns1.a.com','admin_email':'a@a.com'}, {'name':'ok.example','primary_ns':'ns1.ok.example','admin_email':'a@a.com','ttl':'3600\n$INCLUDE /etc/passwd'}, {'name':'localhost','primary_ns':'ns1.x.com','admin_email':'a@a.com'}]:
    r = c.post('/api/zones', json=body, headers=H(adm)); check(f"zone create rejects {body['name']!r}", r.status_code == 400, (r.status_code, r.json))
r = c.post('/api/zones/example.com/records', json={'name':'x','type':'A','value':'192.0.2.50\n$GENERATE 1-2000000 h$ A 192.0.2.1'}, headers=H(adm)); check('record injection rejected with 400', r.status_code == 400, r.json)
r = c.put('/api/zones/example.com', json={'refresh':'3600 ; Refresh\n$INCLUDE /x\n; 1'}, headers=H(adm)); check('SOA injection rejected', r.status_code == 400, r.json)
check('backup traversal name 404', c.get('/api/backup/..%2F..%2Fetc%2Fpasswd/download', headers=H(adm)).status_code == 404)
check('backup odd name 404', c.delete('/api/backup/t.db', headers=H(adm)).status_code == 404)
# seeding never brings back a deleted admin
from models.database import seed_initial_data
with app.app_context():
    adm_user = User.query.filter_by(username='admin').first()
    db.session.delete(adm_user); db.session.commit()
    seed_initial_data()
    check('seed does not recreate a deleted admin', User.query.filter_by(username='admin').first() is None)

print('\nTOTAL', sum(R), '/', len(R)); sys.exit(0 if all(R) else 1)
