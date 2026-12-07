"""Zone write path against a real BIND 9: record CRUD as the SPA sends it,
zone-file injection, rollback, slave ACL, backup/restore, slave agent.
Runs inside the container started by tests/integration/run.sh.
"""
import os, sys, re, io, tarfile, subprocess, json, importlib.util, time
from urllib.parse import quote
sys.path.insert(0, os.getcwd())
from app import app
from models import db, User
c = app.test_client(); R = []
CONF = '/etc/bind/named.conf.local'
def check(n, cond, x=''):
    R.append(bool(cond)); print('PASS' if cond else 'FAIL', n, x if not cond else '')
def dig(name, t): return subprocess.run(['dig', '+short', '@127.0.0.1', name, t], capture_output=True, text=True).stdout.strip().splitlines()
def serial(z): return int(dig(z, 'SOA')[0].split()[2])
def checkconf(): return subprocess.run(['named-checkconf'], capture_output=True).returncode == 0
r = c.post('/api/auth/login', json={'username':'admin','password':'InitialPassw0rd!!'}); t = r.json['token']
r = c.post('/api/auth/change-password', json={'current_password':'InitialPassw0rd!!','new_password':'A-much-longer-pass1'}, headers={'Authorization':'Bearer '+t})
H = {'Authorization': 'Bearer ' + r.json['token']}
Z = 'it-zone.example'
base_conf = open(CONF).read()
r = c.post('/api/zones', json={'name': Z, 'primary_ns': 'ns1.'+Z, 'admin_email': 'hostmaster@'+Z}, headers=H)
check('zone create', r.status_code in (200, 201), (r.status_code, r.json))
check('zone served by named', len(dig(Z, 'SOA')) == 1, dig(Z, 'SOA'))
check('config valid after create', checkconf())
s0 = serial(Z)
r = c.post('/api/zones', json={'name': Z.upper(), 'primary_ns': 'ns1.'+Z, 'admin_email': 'a@'+Z}, headers=H)
check('duplicate zone (case-insensitive) refused', r.status_code == 409, (r.status_code, r.json))
check('single declaration in config', open(CONF).read().lower().count(f'zone "{Z}"') == 1)
def add(body): return c.post(f'/api/zones/{Z}/records', json=body, headers=H)
for body in [{'name':'www','type':'A','value':'192.0.2.1'},{'name':'www','type':'A','value':'192.0.2.2'},{'name':'www2','type':'A','value':'192.0.2.3'},
             {'name':'@','type':'MX','value':'mail.'+Z+'.','priority':10},{'name':'mail','type':'A','value':'192.0.2.4'},
             {'name':'@','type':'TXT','value':'v=spf1 mx -all'},{'name':'alias','type':'CNAME','value':'www'},{'name':'v6','type':'AAAA','value':'2001:db8::1'},
             {'name':'*.wild','type':'A','value':'192.0.2.9'},{'name':'_sip._tcp','type':'SRV','value':'10 5060 mail.'+Z+'.','priority':5},
             {'name':'long','type':'TXT','value':'x'*600}]:
    r = add(body); check(f"add {body['type']} {body['name']}", r.status_code in (200,201), (r.status_code, r.json))
check('A round robin served', sorted(dig('www.'+Z,'A')) == ['192.0.2.1','192.0.2.2'], dig('www.'+Z,'A'))
check('MX served', dig(Z,'MX') == ['10 mail.'+Z+'.'], dig(Z,'MX'))
check('TXT served', dig(Z,'TXT') == ['"v=spf1 mx -all"'], dig(Z,'TXT'))
check('long TXT served (chunked)', ''.join(dig('long.'+Z,'TXT')).replace('" "','').strip('"') == 'x'*600)
check('AAAA served', dig('v6.'+Z,'AAAA') == ['2001:db8::1'])
check('wildcard served', dig('a.wild.'+Z,'A') == ['192.0.2.9'])
check('SRV served', len(dig('_sip._tcp.'+Z,'SRV')) == 1, dig('_sip._tcp.'+Z,'SRV'))
check('serial advanced on every change', serial(Z) >= s0 + 11, (s0, serial(Z)))
before = open(f'/var/lib/bind/zones/db.{Z}').read(); sb = serial(Z)
for body in [{'name':'x','type':'A','value':'192.0.2.50\n$GENERATE 1-99 h$ A 192.0.2.1'},{'name':'x\n$INCLUDE /etc/passwd','type':'A','value':'192.0.2.1'},
             {'name':'x','type':'TXT','value':'a"\nevil 60 IN A 192.0.2.66'},{'name':'x','type':'A','value':'192.0.2.1 ; x\nevil IN A 192.0.2.66'},
             {'name':'x','type':'CNAME','value':'a.example.\nevil IN NS ns.evil.example.'},{'name':'$ORIGIN evil.example.','type':'A','value':'192.0.2.1'},
             {'name':'x','type':'A','value':'999.1.1.1'},{'name':'x','type':'NOPE','value':'1'},{'name':'x','type':'MX','value':'mail.example.','priority':'10\nevil IN A 192.0.2.66'}]:
    r = add(body); check(f"injection refused: {json.dumps(body)[:50]}", r.status_code == 400, (r.status_code, r.json))
check('zone file untouched by refused requests', open(f'/var/lib/bind/zones/db.{Z}').read() == before and serial(Z) == sb)
check('no injected name resolves', dig('evil.'+Z,'A') == [])
# TXT with quote is data, not syntax
r = add({'name':'q','type':'TXT','value':'he said "hi"; ok'}); check('TXT with quotes/semicolon stored as data', r.status_code in (200,201) and dig('q.'+Z,'TXT') == ['"he said \\"hi\\"; ok"'], (r.status_code, dig('q.'+Z,'TXT')))
# ---- round-trip: edit then delete every record exactly as the UI sends it
recs = c.get(f'/api/zones/{Z}/records', headers=H).json
recs = recs.get('records', recs) if isinstance(recs, dict) else recs
print('  records as listed:', [(x['name'], x['type'], x['value'][:40]) for x in recs])
for rec in recs:
    # RecordModal: form = {name,type,value,ttl,priority||10}; PUT body = form + old_value
    body = {'name': rec['name'], 'type': rec['type'], 'value': rec['value'], 'ttl': 1800,
            'priority': rec.get('priority') or 10, 'old_value': rec['value']}
    r = c.put(f"/api/zones/{Z}/records/{quote(rec['name'], safe='')}/{rec['type']}", json=body, headers=H)
    check(f"UI edit (ttl) {rec['type']} {rec['name']}", r.status_code == 200, (r.status_code, r.json))
recs2 = c.get(f'/api/zones/{Z}/records', headers=H).json
recs2 = recs2.get('records', recs2) if isinstance(recs2, dict) else recs2
check('UI edits kept the same record set', sorted((x['name'], x['type'], ' '.join(x['value'].split())) for x in recs2) == sorted((x['name'], x['type'], ' '.join(x['value'].split())) for x in recs),
      (sorted((x['name'], x['type'], x['value'][:30]) for x in recs2)))
check('UI edits applied the TTL', all(x['ttl'] == 1800 for x in recs2), [(x['name'], x['ttl']) for x in recs2])
snapshot_records = recs2
# update disambiguation
r = c.put(f'/api/zones/{Z}/records/www/A', json={'name':'www','type':'A','value':'192.0.2.22'}, headers=H)
check('ambiguous update refused', r.status_code in (400,409), (r.status_code, r.json))
r = c.put(f'/api/zones/{Z}/records/www/A', json={'name':'www','type':'A','value':'192.0.2.22','old_value':'192.0.2.2'}, headers=H)
check('update with old_value hits one record', r.status_code == 200 and sorted(dig('www.'+Z,'A')) == ['192.0.2.1','192.0.2.22'], (r.status_code, r.json, dig('www.'+Z,'A')))
r = c.delete(f'/api/zones/{Z}/records/www/A?value=192.0.2.1', headers=H)
check('delete one of two', r.status_code == 200 and dig('www.'+Z,'A') == ['192.0.2.22'], (r.status_code, dig('www.'+Z,'A')))
r = c.delete(f'/api/zones/{Z}/records/www/A', headers=H)
check('delete www leaves www2 and alias', r.status_code == 200 and dig('www2.'+Z,'A') == ['192.0.2.3'] and dig('mail.'+Z,'A') == ['192.0.2.4'], (r.status_code, r.json, dig('www2.'+Z,'A')))
r = c.delete(f'/api/zones/{Z}/records/nope/A', headers=H); check('delete missing record -> 404', r.status_code == 404, r.status_code)
r = c.delete(f'/api/zones/{Z}/records/%40/SOA', headers=H); check('SOA cannot be deleted', r.status_code in (400,404), (r.status_code, r.json)); check('zone still served', len(dig(Z,'SOA')) == 1)
r = c.put(f'/api/zones/{Z}', json={'refresh': 7200, 'retry': 900}, headers=H); soa = dig(Z,'SOA')[0].split()
check('SOA update', r.status_code == 200 and soa[3] == '7200' and soa[4] == '900', (r.status_code, r.json, soa))
# rollback on reload failure
from services.dns_service import DNSService
orig = DNSService._run_rndc
DNSService._run_rndc = lambda self, *a: (False, 'simulated failure')
conf_before = open(CONF).read()
r = c.post('/api/zones', json={'name': 'rollback.example', 'primary_ns': 'ns1.rollback.example', 'admin_email': 'a@rollback.example'}, headers=H)
DNSService._run_rndc = orig
check('failed reload reported', r.status_code >= 400, (r.status_code, r.json))
check('config rolled back after failed reload', open(CONF).read() == conf_before and not os.path.exists('/var/lib/bind/zones/db.rollback.example'))
# slave registration writes ACL
r = c.post('/api/slaves/tokens', json={}, headers=H); et = r.json['token']['token']
r = c.post('/api/slaves/register', json={'token': et, 'ip_address': '192.0.2.77', 'hostname': 'ns2.example.com'}, environ_base={'REMOTE_ADDR': '192.0.2.77'}, headers={'X-Forwarded-For':'192.0.2.77'})
conf = open(CONF).read()
check('slave registered and ACL updated', r.status_code == 200 and '192.0.2.77;' in conf, (r.status_code, r.json))
check('config valid after slave registration', checkconf())
r = c.post('/api/zones', json={'name': 'second.example', 'primary_ns': 'ns1.second.example', 'admin_email': 'a@second.example'}, headers=H)
check('zone created with slave present', r.status_code in (200,201) and checkconf() and len(dig('second.example','SOA')) == 1, (r.status_code, r.json))
print('  zone stanza:', re.search(r'zone "second.example".*?\n};', open(CONF).read(), re.S).group(0).replace('\n',' '))
# backup / restore
r = c.post('/api/backup/run', headers=H); check('backup run', r.status_code == 200, (r.status_code, r.json))
name = c.get('/api/backup/list', headers=H).json['backups'][0]['filename']
check('backup file is private', oct(os.stat(f'/var/lib/dns-manager/backups/{name}').st_mode)[-3:] == '600')
add({'name':'afterbackup','type':'A','value':'192.0.2.99'})
r = c.post(f'/api/backup/{name}/restore', headers=H); time.sleep(1)
check('restore ok and data rolled back', r.status_code == 200 and dig('afterbackup.'+Z,'A') == [] and dig('www2.'+Z,'A') == ['192.0.2.3'], (r.status_code, r.json))
evil = '/var/lib/dns-manager/backups/dns-backup-20200101_000000.tar.gz'
with tarfile.open(evil, 'w:gz') as tf:
    for n, data in [('../../../tmp/pwned', b'x'), ('zones/../../../../tmp/pwned2', b'x'), ('zones/db.'+Z, b'garbage not a zone\n')]:
        ti = tarfile.TarInfo(n); ti.size = len(data); tf.addfile(ti, io.BytesIO(data))
    ti = tarfile.TarInfo('zones/db.link'); ti.type = tarfile.SYMTYPE; ti.linkname = '/etc/passwd'; tf.addfile(ti)
r = c.post('/api/backup/dns-backup-20200101_000000.tar.gz/restore', headers=H)
check('malicious archive: refused, nothing escapes, zone intact', r.status_code == 400 and not os.path.exists('/tmp/pwned') and not os.path.exists('/tmp/pwned2') and not os.path.islink('/var/lib/bind/zones/db.link') and len(dig(Z,'SOA')) == 1, (r.status_code, r.json))
print('  malicious restore answered', r.status_code, r.json)
# ---- UI delete of every record (ZoneDetail passes value)
recs3 = c.get(f'/api/zones/{Z}/records', headers=H).json
recs3 = recs3.get('records', recs3) if isinstance(recs3, dict) else recs3
for rec in recs3:
    r = c.delete(f"/api/zones/{Z}/records/{quote(rec['name'], safe='')}/{rec['type']}", query_string={'value': rec['value']}, headers=H)
    if rec['name'] == 'ns1':
        # Glue of the zone's own NS: named-checkzone must refuse its removal.
        check('deleting NS glue refused by named-checkzone', r.status_code == 400, (r.status_code, r.json))
    else:
        check(f"UI delete {rec['type']} {rec['name']}", r.status_code == 200, (r.status_code, r.json))
left = c.get(f'/api/zones/{Z}/records', headers=H).json
left = left.get('records', left) if isinstance(left, dict) else left
check('all but NS glue deleted, zone still served', [x['name'] for x in left] == ['ns1'] and len(dig(Z,'SOA')) == 1, left)
# ---- record data that BIND accepts and the validation must too
for body, owner, rtype, expect in [
    ({'name':'nomail','type':'MX','value':'.','priority':0}, 'nomail', 'MX', ['0 .']),
    ({'name':'@','type':'CAA','value':'0 issue letsencrypt.org'}, Z, 'CAA', ['0 issue "letsencrypt.org"']),
    ({'name':'1.0/26','type':'PTR','value':'host.example.net.'}, '1.0/26', 'PTR', ['host.example.net.']),
    ({'name':'1','type':'CNAME','value':'1.0/26'}, '1', 'CNAME', ['1.0/26.'+Z+'.']),
    ({'name':'case','type':'TXT','value':'Token-ABC'}, 'case', 'TXT', None),
    ({'name':'case','type':'TXT','value':'token-abc'}, 'case', 'TXT', None),
    ({'name':'utf','type':'TXT','value':'é'*200}, 'utf', 'TXT', None),
    ({'name':'mx2','type':'MX','value':'mail.example.net.','priority':10}, 'mx2', 'MX', ['10 mail.example.net.']),
]:
    r = add(body)
    fq = owner if owner == Z else owner + '.' + Z
    got = dig(fq, rtype)
    check(f"accepts {rtype} {body['value'][:20]!r}", r.status_code in (200, 201) and (expect is None or got == expect), (r.status_code, r.json, got))
utf = ''.join(dig('utf.'+Z, 'TXT'))
check('non-ASCII TXT kept whole', utf.count('\\195\\169') == 200, utf[:80])
r = c.delete(f'/api/zones/{Z}/records/case/TXT', query_string={'value': '"Token-ABC"'}, headers=H)
check('TXT match is case-sensitive', r.status_code == 200 and dig('case.'+Z, 'TXT') == ['"token-abc"'], (r.status_code, dig('case.'+Z, 'TXT')))
# MX priority edited the way RecordModal now sends it (value without the number)
r = c.put(f'/api/zones/{Z}/records/mx2/MX', json={'name':'mx2','type':'MX','value':'mail.example.net.','priority':20,'ttl':3600,'old_value':'10 mail.example.net.'}, headers=H)
check('MX priority change applied', r.status_code == 200 and dig('mx2.'+Z, 'MX') == ['20 mail.example.net.'], (r.status_code, r.json, dig('mx2.'+Z, 'MX')))
r = c.post('/api/zones', json={'name':'plus.example','primary_ns':'ns1.plus.example','admin_email':'hostmaster+dns@plus.example'}, headers=H)
soa = dig('plus.example', 'SOA')
check('SOA contact with "+" accepted', r.status_code in (200, 201) and soa and soa[0].split()[1] == 'hostmaster+dns.plus.example.', (r.status_code, r.json, soa))
# an undeclared file left in the zones directory does not block creating the zone
open('/var/lib/bind/zones/db.orphan.example', 'w').write('stale\n')
r = c.post('/api/zones', json={'name':'orphan.example','primary_ns':'ns1.orphan.example','admin_email':'a@orphan.example'}, headers=H)
aside = [f for f in os.listdir('/var/lib/bind/zones') if f.startswith('.orphan-db.orphan.example')]
check('orphan zone file moved aside, zone created', r.status_code in (200, 201) and len(dig('orphan.example', 'SOA')) == 1 and len(aside) == 1, (r.status_code, r.json, aside))
# a backup taken now, restored after the zone is deleted, brings the zone back
open('/var/lib/bind/zones/db.stray.example', 'w').write('$TTL 60\n@ IN SOA ns. h. 1 1 1 1 1\n@ IN NS ns.example.net.\n')
time.sleep(1)
r = c.post('/api/backup/run', headers=H); check('backup before delete', r.status_code == 200, r.json)
backups = [b['filename'] for b in c.get('/api/backup/list', headers=H).json['backups'] if 'pre-restore' not in b['filename']]
pre_delete_backup = sorted(backups)[-1]
# delete
r = c.delete(f'/api/zones/{Z}', headers=H)
check('zone delete', r.status_code == 200 and f'zone "{Z}"' not in open(CONF).read() and checkconf() and dig(Z,'SOA') == [], (r.status_code, r.json))
check('other zone survives delete', len(dig('second.example','SOA')) == 1)
r = c.post(f'/api/backup/{pre_delete_backup}/restore', headers=H)
check('restore re-declares the deleted zone', r.status_code == 200 and Z in r.json.get('redeclared', []) and len(dig(Z, 'SOA')) == 1 and dig('mx2.'+Z, 'MX') == ['20 mail.example.net.'], (r.status_code, r.json))
check('stray file not turned into a zone', 'db.stray.example' in r.json.get('skipped', []) and 'stray.example' not in open(CONF).read(), r.json)
check('config valid after restore', checkconf())
acts = {a['type'] for a in c.get('/api/dashboard/activity', headers=H).json['activity']}
check('zone/record/backup actions audited', {'create','delete'} <= acts or len(acts) > 4, acts)
print('  audit actions:', sorted(acts))

# ---- slave agent against its own config fragment
os.makedirs('/tmp/agent', exist_ok=True)
open('/tmp/agent/named.conf.local','w').write('// slave\n')
open('/opt/dns-manager/slave.conf','w').write('MASTER_IP=192.0.2.10\nMASTER_URL=http://192.0.2.10\nNAMED_CONF_LOCAL=/tmp/agent/named.conf.local\nZONES_DIR=/var/lib/bind/zones\n')
open('/opt/dns-manager/slave-agent.token','w').write('t'*64)
spec = importlib.util.spec_from_file_location('agent', '/work/slave-agent/agent.py'); agent = importlib.util.module_from_spec(spec); spec.loader.exec_module(agent)
agent._rndc_reconfig = lambda: (True, '')
ac = agent.app.test_client(); A = {'Authorization': 'Bearer ' + 't'*64}
M = {'REMOTE_ADDR': '192.0.2.10'}
check('agent: no token -> 401', ac.post('/zones', json={'name':'a.example','file':'db.a.example'}, environ_base=M).status_code == 401)
check('agent: right token from other host -> 403', ac.post('/zones', json={'name':'a.example','file':'db.a.example'}, headers=A, environ_base={'REMOTE_ADDR':'203.0.113.5'}).status_code in (401,403))
r = ac.post('/zones', json={'name':'a.example','file':'db.a.example'}, headers=A, environ_base=M); check('agent: add zone', r.status_code == 200 and 'zone "a.example"' in open('/tmp/agent/named.conf.local').read(), (r.status_code, r.json))
snap = open('/tmp/agent/named.conf.local').read()
for body in [{'name':'b.example" { type master; file "/etc/shadow"; }; zone "c','file':'db.b'},{'name':'b.example','file':'../../etc/cron.d/x'},{'name':'b.example','file':'db.b"; }; options { directory "/tmp"; }; //'},{'name':'b\n.example','file':'db.b'}]:
    r = ac.post('/zones', json=body, headers=A, environ_base=M); check(f'agent: refuses {json.dumps(body)[:45]}', r.status_code == 400, r.status_code)
check('agent: config untouched by refused requests', open('/tmp/agent/named.conf.local').read() == snap)
check('agent: fragment passes named-checkconf', subprocess.run(['named-checkconf','/tmp/agent/named.conf.local']).returncode == 0)
r = ac.delete('/zones/a.example', headers=A, environ_base=M); check('agent: remove zone', r.status_code == 200 and 'a.example' not in open('/tmp/agent/named.conf.local').read(), r.status_code)
print('\nTOTAL', sum(R), '/', len(R)); sys.exit(0 if all(R) else 1)
