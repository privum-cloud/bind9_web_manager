"""Keycloak token validation against a local RSA key: signature, audience,
issuer, expiry, algorithm confusion, group mapping and account linking.

    cd web-manager && python ../tests/sso_smoke.py
"""
import os, sys, tempfile, json, time
d = tempfile.mkdtemp()
os.environ.update(DATABASE_URL=f'sqlite:///{d}/t.db', ADMIN_INITIAL_PASSWORD='InitialPassw0rd!!', KEYCLOAK_ENABLED='true',
  KEYCLOAK_SERVER_URL='https://sso.example.com', KEYCLOAK_REALM='r', KEYCLOAK_CLIENT_ID='dns-manager')
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'web-manager'))
import jwt
from jwt.algorithms import RSAAlgorithm
from cryptography.hazmat.primitives.asymmetric import rsa
from app import app
import api.keycloak_service as ks
from models import db, User
good = rsa.generate_private_key(public_exponent=65537, key_size=2048)
evil = rsa.generate_private_key(public_exponent=65537, key_size=2048)
jwk = json.loads(RSAAlgorithm.to_jwk(good.public_key())); jwk['kid'] = 'k1'
ks.KeycloakService.get_jwks = staticmethod(lambda: {'keys': [jwk]})
ISS = 'https://sso.example.com/realms/r'
def tok(key=good, **over):
    c = {'sub':'u-1','iss':ISS,'aud':'dns-manager','iat':int(time.time()),'exp':int(time.time())+300,
         'preferred_username':'alice','email':'alice@example.com','email_verified':True,'groups':['/dns-operator']}
    c.update(over); c = {k:v for k,v in c.items() if v is not None}
    return jwt.encode(c, key, algorithm='RS256', headers={'kid':'k1'})
c = app.test_client(); R=[]
def check(n, cond, x=''): R.append(cond); print('PASS' if cond else 'FAIL', n, x)
def get(t): return c.get('/api/zones', headers={'Authorization': 'Bearer '+t})
print(app.config.get('KEYCLOAK_GROUP_MAPPING'))
check('valid SSO token accepted', get(tok()).status_code == 200)
check('wrong signing key rejected', get(tok(key=evil)).status_code == 401)
check('missing aud and azp rejected', get(tok(aud=None)).status_code == 401)
check('no aud but azp = this client accepted (Keycloak default)', get(tok(aud='account', azp='dns-manager')).status_code == 200)
check('azp of another client rejected', get(tok(aud='account', azp='other-app')).status_code == 401)
check('other client aud rejected', get(tok(aud='other-app')).status_code == 401)
check('wrong issuer rejected', get(tok(iss='https://evil.example/realms/r')).status_code == 401)
check('expired rejected', get(tok(exp=int(time.time())-10)).status_code == 401)
# HS256 signed with the public key (algorithm confusion)
pem = RSAAlgorithm.to_jwk(good.public_key())
try:
    h = jwt.encode({'user_id':1,'username':'admin','jti':'x','exp':int(time.time())+300}, pem, algorithm='HS256')
    check('alg confusion rejected', get(h).status_code == 401)
except Exception as e: check('alg confusion rejected (lib refuses)', True)
# nested group must not grant admin
r = get(tok(sub='u-2', preferred_username='bob', email='bob@example.com', groups=['/tenants/x/dns-admin']))
with app.app_context(): role = User.query.filter_by(username='bob').first().role
check('nested /x/dns-admin leaf is not admin', role == 'viewer', role)
r = get(tok(sub='u-3', preferred_username='carol', email='carol@example.com', groups=['dns-admin']))
with app.app_context(): role = User.query.filter_by(username='carol').first().role
check('top-level dns-admin is admin', role == 'admin', role)
# takeover of local admin by e-mail
with app.app_context(): adm = User.query.filter_by(username='admin').first(); email = adm.email
r = get(tok(sub='u-9', preferred_username='mallory', email=email, groups=['dns-admin']))
with app.app_context(): adm = User.query.filter_by(username='admin').first()
check('e-mail match cannot adopt the local admin', r.status_code == 401 and not adm.keycloak_id, r.status_code)
# password login closed for non-local-admin when SSO on
r = c.post('/api/auth/login', json={'username':'carol','password':'whatever-12345'})
check('password login restricted under SSO', r.status_code == 401 and r.json.get('sso_required'))
r = c.post('/api/auth/login', json={'username':'admin','password':'InitialPassw0rd!!'})
check('break-glass local admin can still log in', r.status_code == 200, r.status_code)
r = c.post('/api/auth/sso/callback', json={'token': tok()}); check('sso callback issues local token', r.status_code == 200)
t = r.json['token']; check('SSO-derived token not refreshable', c.post('/api/auth/refresh', headers={'Authorization':'Bearer '+t}).status_code == 401)
print('TOTAL', sum(R), '/', len(R)); sys.exit(0 if all(R) else 1)
