#!/usr/bin/env python3
"""Checks for tests/e2e/run.sh, one stage per call (master, slave, fingerprint, rerun).

HTTP goes from the Docker host to the master's bridge address, through nginx
as a browser would. Service state, files and DNS answers are read inside the
containers with `docker exec`. Replication is asynchronous, so those checks
poll until a deadline instead of sleeping. Prints PASS/FAIL lines and exits
non-zero on any failure, like the other test scripts. State shared between
stages (the admin password, secret fingerprints) lives in --state.
"""
import argparse
import hashlib
import json
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request

ZONE = 'e2e.example'          # created on the master before the slave joins
PUSH_ZONE = 'e2e-push.example'    # created after the join: reaches the slave by push
RERUN_ZONE = 'e2e-rerun.example'  # created after the installer re-run

failures = []


def check(name, ok, detail: object = ''):
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f' ({detail})' if detail and not ok else ''))
    if not ok:
        failures.append(name)
    return ok


def run(container, *cmd):
    p = subprocess.run(['docker', 'exec', container, *cmd], capture_output=True, text=True)
    return p.returncode, p.stdout.strip()


def http(method, url, token=None, body=None) -> tuple[int, dict]:
    """Returns the status and the JSON object, or {'_text': body} for anything else."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', f'Bearer {token}')
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    return status, parsed if isinstance(parsed, dict) else {'_text': raw.decode(errors='replace')}


def wait_for(fn, timeout=120, interval=2):
    """Poll fn until it returns something truthy; return the last value."""
    deadline = time.monotonic() + timeout
    while True:
        value = fn()
        if value or time.monotonic() > deadline:
            return value
        time.sleep(interval)


def dig(container, name, rtype='A'):
    return run(container, 'dig', '+short', '+time=2', '+tries=1', '@127.0.0.1', name, rtype)[1]


def services_active(container, units):
    for unit in units:
        rc, out = run(container, 'systemctl', 'is-active', unit)
        check(f'{container.rsplit("-", 1)[-1]}: {unit} active', out == 'active', out)


class Stage:
    def __init__(self, args):
        self.a = args
        self.base = f'http://{args.master_ip}'
        self.state = {}
        try:
            with open(args.state) as f:
                self.state = json.load(f)
        except FileNotFoundError:
            pass

    def save(self):
        with open(self.a.state, 'w') as f:
            json.dump(self.state, f)

    def api(self, method, path, body=None, token=None):
        return http(method, self.base + path, token or self.state.get('token'), body)

    def login(self):
        status, body = http('POST', self.base + '/api/auth/login', body={
            'username': 'admin', 'password': self.state['password']})
        check('admin logs in with the changed password', status == 200 and 'token' in body,
              f'{status} {body}')
        if status == 200:
            self.state['token'] = body['token']
            check('no password change demanded', not (body.get('user') or {}).get('must_change_password'))
        return status == 200

    def create_zone(self, zone, address):
        status, body = self.api('POST', '/api/zones', {
            'name': zone, 'primary_ns': f'ns1.{zone}', 'admin_email': f'hostmaster@{zone}'})
        check(f'create zone {zone}', status in (200, 201), f'{status} {body}')
        status, body = self.api('POST', f'/api/zones/{zone}/records', {
            'name': 'www', 'type': 'A', 'value': address, 'ttl': 300})
        check(f'add www.{zone} A {address}', status in (200, 201), f'{status} {body}')

    def slave_answers(self, name, address, label):
        got = wait_for(lambda: dig(self.a.slave, name) == address)
        check(label, got, f'slave answers {dig(self.a.slave, name)!r}')

    def slave_record(self):
        status, body = self.api('GET', '/api/slaves')
        if status != 200:
            return None
        return next((s for s in body.get('slaves', []) if s.get('ip_address') == self.a.slave_ip), None)

    def secrets_fingerprint(self):
        _, env = run(self.a.master, 'grep', '-E', '^(FLASK_SECRET_KEY|MFA_ENCRYPTION_KEY)=',
                     '/opt/dns-manager/.env')
        _, agent = run(self.a.master, 'cat', '/opt/dns-manager/slave-agent.token')
        lines = sorted(env.splitlines())
        ok = len(lines) == 2 and all(len(line.split('=', 1)[1]) >= 32 for line in lines) and agent
        return hashlib.sha256('\n'.join(lines + [agent]).encode()).hexdigest() if ok else None

    # --- stages ------------------------------------------------------------

    def master(self):
        m = self.a.master
        services_active(m, ['dns-manager-api', 'named', 'nginx'])

        status, body = self.api('GET', '/health')
        check('health endpoint healthy', status == 200 and body.get('status') == 'healthy',
              f'{status} {body}')
        status, body = self.api('GET', '/')
        check('web interface served', status == 200 and '<div id="root">' in body.get('_text', ''), status)
        status, body = self.api('GET', '/api')
        check('API advertises its source (AGPL)', status == 200 and body.get('source'),
              f'{status} {body}')

        rc, password = run(m, 'cat', '/opt/dns-manager/admin-password.txt')
        check('installer wrote the admin password', rc == 0 and len(password) >= 12)
        status, body = http('POST', self.base + '/api/auth/login',
                            body={'username': 'admin', 'password': password})
        check('admin logs in with the generated password', status == 200 and 'token' in body,
              f'{status} {body}')
        if status != 200:
            return
        first = body['token']
        check('first login demands a password change',
              (body.get('user') or {}).get('must_change_password') is True)
        status, _ = self.api('GET', '/api/zones', token=first)
        check('API refused until the password is changed', status == 403, status)

        new_password = 'E2e-' + secrets.token_urlsafe(18)
        status, body = self.api('POST', '/api/auth/change-password', {
            'current_password': password, 'new_password': new_password}, token=first)
        check('password changed', status == 200 and 'token' in body, f'{status} {body}')
        if status != 200:
            return
        self.state.update(password=new_password, token=body['token'])

        self.create_zone(ZONE, '192.0.2.80')
        status, body = self.api('POST', f'/api/zones/{ZONE}/records', {
            'name': 'evil', 'type': 'TXT', 'value': 'x"\n$INCLUDE /etc/passwd'})
        check('zone-file injection refused', status == 400, f'{status} {body}')
        got = wait_for(lambda: dig(m, f'www.{ZONE}') == '192.0.2.80', timeout=30)
        check('master answers for the new zone', got, dig(m, f'www.{ZONE}'))

        rc, token = run(m, 'cat', '/opt/dns-manager/slave-token.txt')
        check('installer created a slave join token', rc == 0 and len(token) >= 32)

    def slave(self):
        s = self.a.slave
        services_active(s, ['named', 'slave-agent', 'cron'])
        rc, crontab = run(s, 'crontab', '-l')
        check('heartbeat scheduled in root crontab', rc == 0 and
              '*/5 * * * * /usr/local/bin/dns-manager-heartbeat.sh' in crontab.splitlines(), crontab)

        record = self.slave_record()
        check('master lists the slave at its address', record is not None
              and record.get('status') == 'active', record)

        self.slave_answers(f'www.{ZONE}', '192.0.2.80', 'slave serves the zone that existed at join')

        self.create_zone(PUSH_ZONE, '192.0.2.81')
        self.slave_answers(f'www.{PUSH_ZONE}', '192.0.2.81', 'zone created after the join reaches the slave')

        status, body = self.api('POST', f'/api/zones/{ZONE}/records', {
            'name': 'late', 'type': 'A', 'value': '192.0.2.82', 'ttl': 300})
        check(f'add late.{ZONE}', status in (200, 201), f'{status} {body}')
        self.slave_answers(f'late.{ZONE}', '192.0.2.82', 'record change reaches the slave (NOTIFY)')

        before = (record or {}).get('last_seen')
        time.sleep(1)
        rc, _ = run(s, '/usr/local/bin/dns-manager-heartbeat.sh')
        after = (self.slave_record() or {}).get('last_seen')
        check('heartbeat updates last seen on the master', rc == 0 and after and after != before,
              f'{before} -> {after}')

        status, body = self.api('DELETE', f'/api/zones/{PUSH_ZONE}')
        check(f'delete zone {PUSH_ZONE}', status == 200, f'{status} {body}')
        gone = wait_for(lambda: PUSH_ZONE not in run(s, 'cat', '/etc/bind/named.conf.local')[1])
        check('deleted zone removed from the slave', gone)

    def fingerprint(self):
        fp = self.secrets_fingerprint()
        check('secrets present before the re-run', fp is not None)
        self.state['secrets'] = fp

    def rerun(self):
        services_active(self.a.master, ['dns-manager-api', 'named', 'nginx'])
        check('FLASK_SECRET_KEY, MFA_ENCRYPTION_KEY and agent token kept',
              self.secrets_fingerprint() == self.state.get('secrets'))
        if not self.login():
            return
        status, body = self.api('GET', '/api/zones')
        names = {z.get('name') for z in body.get('zones', [])} if status == 200 else set()
        check('zones kept', ZONE in names, f'{status} {sorted(names)}')
        check('records kept', dig(self.a.master, f'late.{ZONE}') == '192.0.2.82')
        check('slave still registered', self.slave_record() is not None)
        self.create_zone(RERUN_ZONE, '192.0.2.83')
        self.slave_answers(f'www.{RERUN_ZONE}', '192.0.2.83', 'push to the slave still works after the re-run')


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('stage', choices=['master', 'slave', 'fingerprint', 'rerun'])
    p.add_argument('--state', required=True)
    p.add_argument('--master', required=True, help='master container name')
    p.add_argument('--slave', required=True, help='slave container name')
    p.add_argument('--master-ip', required=True)
    p.add_argument('--slave-ip')
    args = p.parse_args()

    stage = Stage(args)
    try:
        getattr(stage, args.stage)()
    finally:
        stage.save()
    if failures:
        print(f'{len(failures)} check(s) failed in stage {args.stage}')
        sys.exit(1)


if __name__ == '__main__':
    main()
