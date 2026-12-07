"""
PRIVUM DNS Manager - input validation and safe BIND config writes

Everything that ends up inside named.conf.local or a zone file is interpolated
into text that named parses, so the values have to be constrained before they
get there: named has no notion of escaping, and a quote, brace, semicolon or
newline in the wrong place is new configuration.

Copyright (C) 2024-2026 PRIVUM
SPDX-License-Identifier: AGPL-3.0-or-later
"""
import fcntl
import ipaddress
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from typing import Optional, Tuple

log = logging.getLogger(__name__)

# One DNS label: letters, digits, hyphen and underscore (underscore is needed for
# service labels such as _dmarc), not starting or ending with a hyphen.
_LABEL = r'[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?'
# Labels inside a zone (record owners and targets) may also contain "/", for
# RFC 2317 classless reverse delegation ("0/26", "1.0/26"). Zone names may
# not: the zone name is part of the zone file's name. Use the RFC 2317 "-"
# form ("0-26.2.0.192.in-addr.arpa") for the delegated zone itself.
_RECORD_LABEL = r'[A-Za-z0-9_](?:[A-Za-z0-9_/-]{0,61}[A-Za-z0-9_])?'

ZONE_NAME_RE = re.compile(rf'^(?:{_LABEL}\.)*{_LABEL}\Z')
ZONE_FILE_RE = re.compile(r'^db\.[A-Za-z0-9_][A-Za-z0-9._-]*\Z')
HOSTNAME_RE = re.compile(rf'^(?:{_LABEL}\.)*{_LABEL}\.?\Z')

MAX_NAME_LENGTH = 253


def is_valid_zone_name(name) -> bool:
    """A zone name safe to use as a path component, a named.conf string and a
    regex-free lookup key."""
    return (
        isinstance(name, str)
        and 0 < len(name) <= MAX_NAME_LENGTH
        and ZONE_NAME_RE.match(name) is not None
    )


def is_valid_zone_file(name) -> bool:
    """A zone file *basename* (db.<zone>), never a path."""
    return (
        isinstance(name, str)
        and len(name) <= 255
        and '..' not in name
        and ZONE_FILE_RE.match(name) is not None
    )


def is_valid_hostname(name) -> bool:
    return (
        isinstance(name, str)
        and 0 < len(name) <= MAX_NAME_LENGTH + 1
        and HOSTNAME_RE.match(name) is not None
    )


def normalize_ip(value) -> Optional[str]:
    """Return the canonical form of an IPv4/IPv6 literal, or None.

    Used for anything written into an ACL, also-notify or a URL: only a bare
    address is acceptable there, never a hostname, a port or a path.
    """
    if not isinstance(value, str):
        return None
    try:
        addr = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    mapped = getattr(addr, 'ipv4_mapped', None)
    return str(mapped or addr)


def named_checkconf(path: str) -> Tuple[bool, str]:
    """Run named-checkconf on a config fragment, or on the main configuration
    when `path` is empty.

    Returns (True, '') when the binary is not installed: that only happens off
    a real install (development, tests), where there is no named to break.
    """
    binary = shutil.which('named-checkconf')
    if not binary:
        for candidate in ('/usr/sbin/named-checkconf', '/usr/bin/named-checkconf'):
            if os.path.exists(candidate):
                binary = candidate
                break
    if not binary:
        log.warning('named-checkconf not found; config written unchecked')
        return True, ''
    try:
        # No path: named-checkconf checks the server's main configuration.
        command = [binary, path] if path else [binary]
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=30
        )
    except subprocess.TimeoutExpired:
        return False, 'named-checkconf timed out'
    return result.returncode == 0, (result.stderr or result.stdout).strip()


_held_locks = threading.local()


@contextmanager
def named_conf_lock(named_conf_path: str):
    """Serialise read-modify-write cycles on named.conf.local.

    gunicorn runs several workers and each request rewrites the whole file, so
    two concurrent zone or slave changes would otherwise drop one of them. The
    lock file lives in the system temp dir because the service user cannot
    create files in the BIND config directory.
    """
    lock_name = 'dns-manager-%s.lock' % re.sub(r'[^A-Za-z0-9]', '_', named_conf_path)
    lock_path = os.path.join(tempfile.gettempdir(), lock_name)

    # flock is per open file description, so taking it twice from the same
    # thread through two descriptors would deadlock. Nested use is a no-op.
    held = getattr(_held_locks, 'paths', None)
    if held is None:
        held = _held_locks.paths = set()
    if lock_path in held:
        yield
        return

    with open(lock_path, 'w') as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        held.add(lock_path)
        try:
            yield
        finally:
            held.discard(lock_path)
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def _check_fragment(content: str, label: str) -> Tuple[bool, str]:
    fd, candidate = tempfile.mkstemp(prefix='named.conf.local.', suffix='.candidate')
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(content)
        ok, message = named_checkconf(candidate)
        return ok, message.replace(candidate, label)
    finally:
        try:
            os.unlink(candidate)
        except OSError:
            pass


def write_named_conf_checked(named_conf_path: str, content: str) -> Tuple[bool, str]:
    """Validate a new named.conf.local with named-checkconf, then write it.

    A config named rejects must never stay on disk: the running named would
    keep serving, but the next reload or restart would fail and take DNS down.

    The candidate is checked on its own in the temp dir before it is written
    (the service user owns the file but not its directory, so it cannot be
    swapped in atomically). That only works when the file is self-contained,
    as the installer writes it. If the *current* file does not pass on its own
    either -- it leans on an ACL or key defined in another file -- the new
    content is written and the whole configuration is checked instead, with
    the previous content restored on failure.
    """
    try:
        with open(named_conf_path, 'r') as handle:
            previous = handle.read()
    except OSError:
        previous = None

    self_contained = previous is None or _check_fragment(previous, named_conf_path)[0]

    if self_contained:
        ok, message = _check_fragment(content, named_conf_path)
        if not ok:
            return False, message
        with open(named_conf_path, 'w') as handle:
            handle.write(content)
        return True, ''

    with open(named_conf_path, 'w') as handle:
        handle.write(content)
    ok, message = named_checkconf('')
    if not ok:
        with open(named_conf_path, 'w') as handle:
            handle.write(previous)
        return False, message
    return True, ''


# ---------------------------------------------------------------------------
# Zone and record data
# ---------------------------------------------------------------------------

class ValidationError(ValueError):
    """Input that must not reach a zone file or named.conf.local."""


RECORD_TYPES = ('A', 'AAAA', 'CNAME', 'MX', 'TXT', 'NS', 'PTR', 'SRV', 'CAA')

# Zones BIND ships in its default configuration. Declaring one again makes
# named refuse the whole config on the next reload.
RESERVED_ZONE_NAMES = frozenset({
    'localhost', '127.in-addr.arpa', '0.in-addr.arpa', '255.in-addr.arpa',
})

MAX_TTL = 2147483647

# Owner name of a record: "@", a bare "*", or a relative/absolute name whose
# leftmost label may be a wildcard.
_RECORD_NAME_RE = re.compile(
    rf'^(?:@|\*|(?:\*\.)?(?:{_RECORD_LABEL}\.)*{_RECORD_LABEL}\.?)\Z'
)
_TARGET_NAME_RE = re.compile(rf'^(?:{_RECORD_LABEL}\.)*{_RECORD_LABEL}\.?\Z')
_CONTROL_CHARS_RE = re.compile(r'[\x00-\x1f\x7f]')
_EMAIL_RE = re.compile(
    rf'^(?P<local>[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*)@(?P<domain>(?:{_LABEL}\.)*{_LABEL})\.?\Z'
)
_QUOTED_STRINGS_RE = re.compile(r'^"(?:[^"\\]|\\.)*"(?:\s+"(?:[^"\\]|\\.)*")*\Z')
# flag tag value; the value quoted, or a single bare token as BIND also accepts
_CAA_RE = re.compile(
    r'^(\d{1,3})\s+([A-Za-z0-9]{1,15})\s+(?:"([^"\\]*)"|([^\s"\\;()]+))\Z'
)


def normalize_zone_name(name) -> str:
    """Canonical zone name (lower case, no trailing dot) or ValidationError."""
    if not isinstance(name, str):
        raise ValidationError('Zone name must be a string')
    name = name.strip().lower().rstrip('.')
    if not is_valid_zone_name(name):
        raise ValidationError(
            'Invalid zone name: use letters, digits, hyphens and dots only'
        )
    if name in RESERVED_ZONE_NAMES:
        raise ValidationError(f'Zone name "{name}" is reserved by BIND')
    return name


def to_int(value, field: str, minimum: int = 0, maximum: int = MAX_TTL) -> int:
    """Strict integer: 3600 or "3600", never "3600 ; x" or True."""
    if isinstance(value, bool):
        raise ValidationError(f'{field} must be an integer')
    if isinstance(value, str) and re.fullmatch(r'\d{1,10}', value.strip()):
        value = int(value.strip())
    if not isinstance(value, int):
        raise ValidationError(f'{field} must be an integer')
    if not minimum <= value <= maximum:
        raise ValidationError(f'{field} must be between {minimum} and {maximum}')
    return value


def _reject_control_chars(value: str, field: str) -> None:
    if _CONTROL_CHARS_RE.search(value):
        raise ValidationError(f'{field} must not contain control characters')


def normalize_record_name(name) -> str:
    if not isinstance(name, str):
        raise ValidationError('Record name must be a string')
    name = name.strip()
    if not name or len(name) > MAX_NAME_LENGTH + 1 or not _RECORD_NAME_RE.match(name):
        raise ValidationError(
            'Invalid record name: use "@", "*", or a host name such as "www"'
        )
    return name


def normalize_record_type(record_type) -> str:
    if not isinstance(record_type, str) or record_type.strip().upper() not in RECORD_TYPES:
        raise ValidationError(
            'Unsupported record type. Supported: ' + ', '.join(RECORD_TYPES)
        )
    return record_type.strip().upper()


def _target_name(value: str, field: str) -> str:
    """A domain name used as record data (CNAME/NS/MX/PTR/SRV target)."""
    value = value.strip()
    if value == '@':
        return value
    if len(value) > MAX_NAME_LENGTH + 1 or not _TARGET_NAME_RE.match(value):
        raise ValidationError(f'{field} must be a host name')
    return value


def _txt_rdata(value: str) -> str:
    """TXT record data as one or more quoted character-strings.

    Text that is already a sequence of quoted strings is kept. Anything else is
    treated as the literal text the user wants published and is quoted here:
    unquoted, BIND would split it on spaces and read a ';' (every SPF, DKIM and
    DMARC record has one) as the start of a comment.
    """
    value = value.strip()
    if not value:
        raise ValidationError('TXT value must not be empty')
    if _QUOTED_STRINGS_RE.match(value):
        for chunk in re.findall(r'"((?:[^"\\]|\\.)*)"', value):
            if len(chunk.encode()) > 255:
                raise ValidationError(
                    'Each quoted TXT string is limited to 255 bytes'
                )
        return value
    if len(value.encode()) > 4000:
        raise ValidationError('TXT value is too long')
    # Character-strings hold at most 255 bytes. Split between characters, never
    # inside a multi-byte one.
    pieces, current, size = [], [], 0
    for char in value:
        width = len(char.encode())
        if size + width > 255:
            pieces.append(''.join(current))
            current, size = [], 0
        current.append(char)
        size += width
    pieces.append(''.join(current))
    chunks = []
    for piece in pieces:
        piece = piece.replace('\\', '\\\\').replace('"', '\\"')
        chunks.append(f'"{piece}"')
    return ' '.join(chunks)


def normalize_record_value(record_type: str, value, priority=None) -> str:
    """Validated record data for `record_type`, ready to be written.

    Raises ValidationError for anything that is not plain data of that type --
    in particular newlines, which would add records or directives ($INCLUDE,
    $GENERATE) of the caller's choosing to the zone file.
    """
    if not isinstance(value, str):
        raise ValidationError('Record value must be a string')
    _reject_control_chars(value, 'Record value')
    value = value.strip()
    if not value:
        raise ValidationError('Record value must not be empty')
    if len(value) > 4096:
        raise ValidationError('Record value is too long')

    if record_type == 'A':
        try:
            return str(ipaddress.IPv4Address(value))
        except ValueError:
            raise ValidationError('A record value must be an IPv4 address')

    if record_type == 'AAAA':
        try:
            return str(ipaddress.IPv6Address(value))
        except ValueError:
            raise ValidationError('AAAA record value must be an IPv6 address')

    if record_type in ('CNAME', 'NS', 'PTR'):
        return _target_name(value, f'{record_type} record value')

    if record_type == 'MX':
        parts = value.split()
        if len(parts) == 2:
            # Already "<preference> <host>", e.g. when an existing record is edited.
            preference, host = parts
        elif len(parts) == 1:
            preference, host = (10 if priority is None else priority), parts[0]
        else:
            raise ValidationError('MX record value must be a mail server host name')
        preference = to_int(preference, 'MX priority', 0, 65535)
        if host.strip() == '.':
            # Null MX (RFC 7505): the domain accepts no mail.
            return f'{preference} .'
        return f'{preference} {_target_name(host, "MX record value")}'

    if record_type == 'SRV':
        parts = value.split()
        if len(parts) == 3 and priority is not None:
            parts = [str(priority)] + parts
        if len(parts) != 4:
            raise ValidationError(
                'SRV record value must be "priority weight port target"'
            )
        numbers = [to_int(p, 'SRV field', 0, 65535) for p in parts[:3]]
        target = parts[3]
        if target != '.':
            target = _target_name(target, 'SRV target')
        return '%d %d %d %s' % (*numbers, target)

    if record_type == 'CAA':
        match = _CAA_RE.match(value)
        if not match:
            raise ValidationError('CAA record value must be: flag tag "value"')
        flag = to_int(match.group(1), 'CAA flag', 0, 255)
        tag_value = match.group(3) if match.group(3) is not None else match.group(4)
        return f'{flag} {match.group(2)} "{tag_value}"'

    if record_type == 'TXT':
        return _txt_rdata(value)

    raise ValidationError('Unsupported record type')


def normalize_record(data: dict) -> dict:
    """Validate a record payload; returns name/type/value/ttl normalised."""
    if not isinstance(data, dict):
        raise ValidationError('Record data must be an object')
    record_type = normalize_record_type(data.get('type'))
    priority = data.get('priority')
    if priority is not None:
        priority = to_int(priority, 'priority', 0, 65535)
    return {
        'name': normalize_record_name(data.get('name')),
        'type': record_type,
        'value': normalize_record_value(record_type, data.get('value'), priority),
        'ttl': to_int(data.get('ttl', 3600), 'ttl', 0, MAX_TTL),
    }


def normalize_soa_name(value, field: str) -> str:
    """Primary name server for the SOA record, returned fully qualified."""
    if not isinstance(value, str) or not is_valid_hostname(value.strip()):
        raise ValidationError(f'{field} must be a host name')
    return value.strip().rstrip('.') + '.'


def normalize_soa_rname(value) -> str:
    """Zone contact for the SOA record, in mailbox form with a trailing dot.

    Accepts an e-mail address (dots in the local part are escaped, as the SOA
    RNAME syntax requires) or a name already in mailbox form.
    """
    if not isinstance(value, str):
        raise ValidationError('admin_email must be a string')
    value = value.strip()
    match = _EMAIL_RE.match(value)
    if match:
        local = match.group('local').replace('.', '\\.')
        return f"{local}.{match.group('domain')}."
    if is_valid_hostname(value):
        return value.rstrip('.') + '.'
    raise ValidationError('admin_email must be an e-mail address')
