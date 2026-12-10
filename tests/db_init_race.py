#!/usr/bin/env python3
"""First start on an empty database, from several processes at once.

gunicorn starts 4 workers without --preload, and each one runs init_db() on
import. On a fresh install the database does not exist yet, so the workers
create the tables at the same moment, and the loser of that race used to die
with "table users already exists": gunicorn then exits (code 3) and the
installer reports "DNS Manager API failed to start".

Each round releases WORKERS processes through a barrier straight into the app
import, on a new SQLite file, and every one of them must come up.
"""
import multiprocessing
import os
import sqlite3
import sys
import tempfile

WORKERS = 4
ROUNDS = 10
WEB_MANAGER = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'web-manager')
R = []


def check(name, cond, extra: object = ''):
    R.append(cond)
    print(('PASS' if cond else 'FAIL'), name, extra)


def worker(db_url, barrier, results):
    # Each app import prints a banner, warnings and the admin password.
    sys.stdout = sys.stderr = open(os.devnull, 'w')
    os.environ['DATABASE_URL'] = db_url
    os.environ['ADMIN_INITIAL_PASSWORD'] = 'InitialPassw0rd!!'
    os.environ.pop('FLASK_SECRET_KEY', None)
    sys.path.insert(0, WEB_MANAGER)
    # Pay for the slow imports before the barrier, so the processes reach
    # init_db() together instead of in import order.
    import flask, flask_sqlalchemy, sqlalchemy, models  # noqa: F401,E401
    barrier.wait()
    try:
        import app  # noqa: F401 - create_app() runs init_db() at import
        results.put('ok')
    except Exception as exc:
        results.put(f'{type(exc).__name__}: {str(exc).splitlines()[0]}')


def main():
    ctx = multiprocessing.get_context('fork')
    failures, admins, settings = [], set(), set()
    for _ in range(ROUNDS):
        d = tempfile.mkdtemp()
        db_file = os.path.join(d, 'dns.db')
        barrier, results = ctx.Barrier(WORKERS), ctx.Queue()
        procs = [ctx.Process(target=worker, args=(f'sqlite:///{db_file}', barrier, results))
                 for _ in range(WORKERS)]
        for p in procs:
            p.start()
        outcomes = [results.get(timeout=120) for _ in procs]
        for p in procs:
            p.join(timeout=30)
        failures += [o for o in outcomes if o != 'ok']
        with sqlite3.connect(db_file) as conn:
            admins.add(conn.execute("SELECT count(*) FROM users WHERE username = 'admin'").fetchone()[0])
            settings.add(conn.execute('SELECT count(*) FROM settings').fetchone()[0])

    check(f'{ROUNDS * WORKERS} processes start together on {ROUNDS} empty databases',
          not failures, sorted(set(failures))[:3])
    check('every database ends with exactly one admin', admins == {1}, admins)
    check('every database ends with all 8 default settings', settings == {8}, settings)
    sys.exit(0 if all(R) else 1)


if __name__ == '__main__':
    main()
