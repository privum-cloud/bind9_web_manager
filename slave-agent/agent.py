"""
PRIVUM DNS Manager - Slave Agent

Lightweight HTTP server that runs on slave DNS nodes. Receives zone CRUD
push from the master and applies it to BIND9 by editing named.conf.local
and running rndc reconfig.

On startup, performs full reconciliation by fetching the current zone list
from the master so a slave that was offline still converges.

Copyright (C) 2024-2026 PRIVUM
SPDX-License-Identifier: AGPL-3.0-or-later
"""
import hmac
import ipaddress
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
from typing import Optional

import requests
from flask import Flask, jsonify, request

# ---------------------------------------------------------------------------
# Configuration (loaded from /opt/dns-manager/slave.conf at startup)
# ---------------------------------------------------------------------------
CONF_PATH = "/opt/dns-manager/slave.conf"
TOKEN_PATH = "/opt/dns-manager/slave-agent.token"
BIND_GROUP = "bind"

DEFAULTS = {
    "MASTER_IP": "",
    "MASTER_URL": "",
    "NAMED_CONF_LOCAL": "/etc/bind/named.conf.local",
    "ZONES_DIR": "/var/lib/bind/zones",
    "AGENT_BIND": "0.0.0.0",
    "AGENT_PORT": "5001",
}


def load_conf() -> dict:
    conf = dict(DEFAULTS)
    if os.path.isfile(CONF_PATH):
        with open(CONF_PATH) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    k, v = line.split("=", 1)
                    conf[k.strip()] = v.strip().strip('"').strip("'")
    if not conf["MASTER_URL"] and conf["MASTER_IP"]:
        conf["MASTER_URL"] = f"http://{conf['MASTER_IP']}"
    return conf


def load_token() -> str:
    """Shared secret with the master. Generated on master install and
    distributed to slave via /api/slaves/config during slave install."""
    if not os.path.isfile(TOKEN_PATH):
        logging.error("Token file %s missing — slave-agent refusing to start", TOKEN_PATH)
        sys.exit(2)
    with open(TOKEN_PATH) as f:
        return f.read().strip()


CONF = load_conf()
TOKEN = load_token()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("slave-agent")

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
def _allowed_sources() -> set:
    """Addresses allowed to drive this agent: the master and loopback.

    The bearer token is shared by every slave of a master, so on its own it is
    not enough -- a token lifted from one node must not be usable from an
    arbitrary host. MASTER_IP is normally a literal address; if it is a
    hostname we cannot compare against it and fall back to token-only auth.
    Extra sources (e.g. a NATed master) go in AGENT_ALLOW_FROM, comma separated.
    """
    allowed = set()
    candidates = [CONF.get("MASTER_IP", "")]
    candidates += CONF.get("AGENT_ALLOW_FROM", "").split(",")
    for raw in candidates:
        raw = raw.strip()
        if not raw:
            continue
        try:
            allowed.add(ipaddress.ip_address(raw))
        except ValueError:
            log.warning("ignoring non-literal address %r in source allowlist", raw)
    return allowed


def source_allowed() -> bool:
    allowed = _allowed_sources()
    if not allowed:
        return True
    try:
        peer = ipaddress.ip_address(request.remote_addr or "")
    except ValueError:
        return False
    if getattr(peer, "ipv4_mapped", None):
        peer = peer.ipv4_mapped
    return peer.is_loopback or peer in allowed


def authorized() -> bool:
    if not source_allowed():
        log.warning("rejected request from %s: not the master", request.remote_addr)
        return False
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return False
    presented = auth[len("Bearer "):].strip()
    return hmac.compare_digest(presented.encode(), TOKEN.encode())


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------
# Both values are interpolated into named.conf.local, which named parses as
# root-owned configuration, and the file name is also a path component. Anything
# outside a plain DNS name could close the zone block and declare new config.
_LABEL = r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?"
ZONE_NAME_RE = re.compile(rf"^(?:{_LABEL}\.)*{_LABEL}\Z")
ZONE_FILE_RE = re.compile(r"^db\.[A-Za-z0-9_][A-Za-z0-9._-]*\Z")


def valid_zone_name(name) -> bool:
    return (
        isinstance(name, str)
        and 0 < len(name) <= 253
        and ZONE_NAME_RE.match(name) is not None
    )


def valid_zone_file(zone_file) -> bool:
    return (
        isinstance(zone_file, str)
        and len(zone_file) <= 255
        and ".." not in zone_file
        and ZONE_FILE_RE.match(zone_file) is not None
    )


# ---------------------------------------------------------------------------
# BIND config helpers
# ---------------------------------------------------------------------------
ZONE_BLOCK_RE = re.compile(
    r'zone\s+"(?P<name>[^"]+)"\s*\{[^}]*\};\s*',
    re.DOTALL,
)


def _read_named_conf() -> str:
    with open(CONF["NAMED_CONF_LOCAL"]) as f:
        return f.read()


# Serialises read-modify-write of named.conf.local: Flask runs threaded and a
# reconcile can overlap a push.
_CONF_LOCK = threading.RLock()


def _named_checkconf(path: str) -> tuple[bool, str]:
    r = subprocess.run(
        ["named-checkconf", path],
        capture_output=True, text=True,
    )
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def _write_named_conf(content: str) -> tuple[bool, str]:
    """Validate `content` and only then swap it in.

    The candidate goes to a temp file next to the live one and is checked
    there, so a config named would reject never becomes the live file -- a
    broken named.conf.local keeps the running named alive but stops it from
    ever starting again.
    """
    conf_path = CONF["NAMED_CONF_LOCAL"]
    fd, tmp = tempfile.mkstemp(
        prefix=".named.conf.local.", dir=os.path.dirname(conf_path) or "."
    )
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        os.chmod(tmp, 0o644)
        try:
            import grp
            gid = grp.getgrnam(BIND_GROUP).gr_gid
            os.chown(tmp, 0, gid)
        except Exception:
            pass
        ok, msg = _named_checkconf(tmp)
        if not ok:
            return False, msg
        os.replace(tmp, conf_path)
        return True, "ok"
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _rndc_reconfig() -> tuple[bool, str]:
    r = subprocess.run(["rndc", "reconfig"], capture_output=True, text=True)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def zone_block(name: str, zone_file: str) -> str:
    return (
        f'\nzone "{name}" {{\n'
        f'    type slave;\n'
        f'    file "{CONF["ZONES_DIR"]}/{zone_file}";\n'
        f'    primaries {{ {CONF["MASTER_IP"]}; }};\n'
        f'    allow-notify {{ {CONF["MASTER_IP"]}; }};\n'
        f'    allow-transfer {{ none; }};\n'
        f'}};\n'
    )


def add_zone(name: str, zone_file: str) -> tuple[bool, str]:
    if not valid_zone_name(name):
        return False, "invalid zone name"
    if not valid_zone_file(zone_file):
        return False, "invalid zone file name"
    with _CONF_LOCK:
        content = _read_named_conf()
        if re.search(rf'zone\s+"{re.escape(name)}"\s*\{{', content):
            log.info("zone %s already configured, skip", name)
            return True, "already present"
        content = content.rstrip() + "\n" + zone_block(name, zone_file)
        ok, msg = _write_named_conf(content)
        if not ok:
            log.error("named-checkconf rejected config adding %s: %s", name, msg)
            return False, "configuration rejected by named-checkconf"
        ok, msg = _rndc_reconfig()
        if not ok:
            log.error("rndc reconfig failed after adding %s: %s", name, msg)
            return False, "rndc reconfig failed"
    log.info("zone %s added", name)
    return True, "added"


def _find_zone_block(content: str, name: str) -> Optional[tuple[int, int]]:
    """Return (start, end) byte offsets of the `zone "NAME" { ... };` block,
    or None if not found. Handles nested braces (primaries {...}, etc.)."""
    header = re.compile(rf'zone\s+"{re.escape(name)}"\s*\{{')
    m = header.search(content)
    if not m:
        return None
    i = m.end()
    depth = 1
    while i < len(content):
        c = content[i]
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                # Consume the closing `};` and trailing whitespace/newline
                end = i + 1
                if end < len(content) and content[end] == ';':
                    end += 1
                while end < len(content) and content[end] in ' \t':
                    end += 1
                if end < len(content) and content[end] == '\n':
                    end += 1
                return (m.start(), end)
        i += 1
    return None


def remove_zone(name: str) -> tuple[bool, str]:
    if not valid_zone_name(name):
        return False, "invalid zone name"
    with _CONF_LOCK:
        content = _read_named_conf()
        span = _find_zone_block(content, name)
        if span is None:
            return True, "not present"
        new_content = content[:span[0]] + content[span[1]:]
        ok, msg = _write_named_conf(new_content)
        if not ok:
            log.error("named-checkconf rejected config removing %s: %s", name, msg)
            return False, "configuration rejected by named-checkconf"
        ok, msg = _rndc_reconfig()
        if not ok:
            log.error("rndc reconfig failed after removing %s: %s", name, msg)
            return False, "rndc reconfig failed"
    # Drop the slave zone DB file so BIND fetches a fresh copy if re-added
    zone_path = os.path.join(CONF["ZONES_DIR"], f"db.{name}")
    if os.path.isfile(zone_path):
        try:
            os.unlink(zone_path)
        except OSError:
            pass
    log.info("zone %s removed", name)
    return True, "removed"


# ---------------------------------------------------------------------------
# Boot-time reconciliation
# ---------------------------------------------------------------------------
def reconcile() -> None:
    """Fetch the master's zone list and converge our slave config to it.
    Runs once at startup; recovers from missed pushes while slave was down."""
    url = f"{CONF['MASTER_URL']}/api/slaves/zones"
    try:
        # The master only hands the zone list to a known slave.
        r = requests.get(
            url,
            headers={"Authorization": f"Bearer {TOKEN}"},
            timeout=15,
            allow_redirects=False,
        )
        r.raise_for_status()
        master_zones = r.json().get("zones", [])
    except Exception as exc:
        log.warning("reconcile: cannot fetch master zones: %s", exc)
        return

    content = _read_named_conf()
    local = {m.group("name") for m in ZONE_BLOCK_RE.finditer(content)}
    SYSTEM = {"localhost", "127.in-addr.arpa", "0.in-addr.arpa", "255.in-addr.arpa"}

    if not isinstance(master_zones, list):
        log.warning("reconcile: master returned a malformed zone list, ignoring")
        return

    master_by_name = {}
    for z in master_zones:
        if not isinstance(z, dict) or z.get("type", "master") != "master":
            continue
        name = z.get("name")
        zone_file = z.get("file") or f"db.{name}"
        if not valid_zone_name(name) or not valid_zone_file(zone_file):
            log.warning("reconcile: skipping zone with invalid name/file: %r", name)
            continue
        master_by_name[name] = zone_file

    to_add = set(master_by_name) - local
    to_remove = (local - set(master_by_name)) - SYSTEM

    # This list arrives over an unauthenticated channel, and the master answers
    # with an empty list (HTTP 200) when it fails to parse its own config. An
    # empty answer must therefore never be read as "delete everything": zone
    # removal is left to the master's explicit, authenticated push.
    if to_remove and not master_by_name:
        log.warning(
            "reconcile: master reported no zones while %d are configured here; "
            "refusing to remove them", len(to_remove),
        )
        to_remove = set()

    for name in sorted(to_add):
        ok, msg = add_zone(name, master_by_name[name])
        if not ok:
            log.warning("reconcile add %s failed: %s", name, msg)
    for name in sorted(to_remove):
        ok, msg = remove_zone(name)
        if not ok:
            log.warning("reconcile remove %s failed: %s", name, msg)

    log.info(
        "reconcile done — added=%d removed=%d unchanged=%d",
        len(to_add), len(to_remove), len(local & set(master_by_name)),
    )


def reconcile_async() -> None:
    threading.Thread(target=reconcile, daemon=True).start()


# ---------------------------------------------------------------------------
# HTTP endpoints
# ---------------------------------------------------------------------------
@app.route("/health", methods=["GET"])
def health():
    return jsonify(status="ok"), 200


@app.route("/zones", methods=["POST"])
def http_add_zone():
    if not authorized():
        return jsonify(error="unauthorized"), 401
    data = request.get_json(silent=True) or {}
    name = data.get("name")
    if not name:
        return jsonify(error="name required"), 400
    zone_file = data.get("file") or f"db.{name}"
    if not valid_zone_name(name) or not valid_zone_file(zone_file):
        return jsonify(error="invalid zone name or file"), 400
    ok, msg = add_zone(name, zone_file)
    return (jsonify(zone=name, message=msg), 200) if ok else (jsonify(error=msg), 500)


@app.route("/zones/<name>", methods=["DELETE"])
def http_remove_zone(name: str):
    if not authorized():
        return jsonify(error="unauthorized"), 401
    if not valid_zone_name(name):
        return jsonify(error="invalid zone name"), 400
    ok, msg = remove_zone(name)
    return (jsonify(zone=name, message=msg), 200) if ok else (jsonify(error=msg), 500)


@app.route("/reconcile", methods=["POST"])
def http_reconcile():
    if not authorized():
        return jsonify(error="unauthorized"), 401
    reconcile_async()
    return jsonify(status="started"), 202


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    # Wait a moment for the network/named to be up, then reconcile in bg
    threading.Timer(5.0, reconcile_async).start()
    port = int(CONF["AGENT_PORT"])
    bind = CONF["AGENT_BIND"]
    log.info("slave-agent listening on %s:%d", bind, port)
    app.run(host=bind, port=port, threaded=True)
