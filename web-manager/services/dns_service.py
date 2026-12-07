"""
DNS Service - BIND9 management via RNDC and shared volumes
Replaces SSH/Paramiko with direct RNDC commands and file access
"""
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from functools import wraps
from typing import Dict, List, Optional, Tuple
from flask import current_app

from services.validation import (
    ValidationError,
    is_valid_zone_name,
    named_conf_lock,
    normalize_ip,
    normalize_record,
    normalize_record_name,
    normalize_record_type,
    normalize_soa_name,
    normalize_soa_rname,
    normalize_zone_name,
    to_int,
    write_named_conf_checked,
)

# A resource record line: owner [ttl] [IN] type rdata
RECORD_LINE_RE = re.compile(r'^(\S+)\s+(?:(\d+)\s+)?(?:IN\s+)?(\w+)\s+(.+)$')


def _serialized(method):
    """Run a mutating DNSService method under the config lock.

    Every mutation is a read-modify-write of a zone file or of
    named.conf.local, and gunicorn runs several workers: without this, two
    concurrent edits read the same state and the second write silently drops
    the first one (and re-uses its serial, so slaves never see it).
    Validation failures surface as (False, message) like every other error.
    """
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            with named_conf_lock(self.named_conf_local):
                return method(self, *args, **kwargs)
        except ValidationError as exc:
            return False, str(exc)
    return wrapper


class DNSService:
    """Service for managing BIND9 DNS server"""

    def __init__(self):
        self.zones_path = current_app.config.get('ZONES_PATH', '/etc/bind/zones')
        self.rndc_key = current_app.config.get('RNDC_KEY_PATH', '/etc/bind/rndc.key')
        self.dns_master = current_app.config.get('DNS_MASTER_HOST', 'dns-master')
        self.dns_master_ip = current_app.config.get('DNS_MASTER_IP', '172.25.0.10')
        self.dns_slave = current_app.config.get('DNS_SLAVE_HOST', 'dns-slave')
        self.dns_slave_ip = current_app.config.get('DNS_SLAVE_IP', '172.25.0.11')
        self.named_conf_local = current_app.config.get('NAMED_CONF_LOCAL', '/etc/bind/named.conf.local')

    def _run_rndc(self, *args) -> Tuple[bool, str]:
        """Execute RNDC command"""
        cmd = ['/usr/sbin/rndc', '-s', self.dns_master, '-k', self.rndc_key] + list(args)
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30
            )
            if result.returncode == 0:
                return True, result.stdout.strip()
            return False, result.stderr.strip()
        except subprocess.TimeoutExpired:
            return False, "RNDC command timed out"
        except Exception as e:
            return False, str(e)

    def check_status(self, server: str = 'master') -> bool:
        """Check if DNS server is running"""
        if server == 'slave':
            # Check slave via DNS query or ping
            return self._check_server_reachable(self.dns_slave_ip)
        else:
            # Check master via RNDC
            success, _ = self._run_rndc('status')
            return success

    def _check_server_reachable(self, host: str, port: int = 53) -> bool:
        """Check if a DNS server is reachable"""
        import socket
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(3)
            result = sock.connect_ex((host, port))
            sock.close()
            return result == 0
        except Exception:
            return False

    def get_server_status(self) -> dict:
        """Get status of DNS servers (master + registered slaves)"""
        import socket

        # Get master info
        master_status = self.check_status('master')

        # Try to get actual hostname
        try:
            master_hostname = socket.gethostname()
        except:
            master_hostname = self.dns_master

        # Get master IP (real network IP, not loopback)
        try:
            # Use UDP socket trick to get the real IP
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(('8.8.8.8', 80))
            master_ip = s.getsockname()[0]
            s.close()
        except:
            # Fallback: try gethostbyname but skip loopback addresses
            try:
                master_ip = socket.gethostbyname(socket.gethostname())
                if master_ip.startswith('127.'):
                    master_ip = self.dns_master_ip
            except:
                master_ip = self.dns_master_ip

        result = {
            'master': {
                'name': master_hostname,
                'ip': master_ip,
                'status': 'online' if master_status else 'offline'
            },
            'slaves': []
        }

        # Get registered slaves from database
        try:
            from models import Slave
            slaves = Slave.get_all()
            for slave in slaves:
                slave_online = self._check_server_reachable(slave.ip_address)
                result['slaves'].append({
                    'name': slave.hostname or f'slave-{slave.id}',
                    'ip': slave.ip_address,
                    'status': 'online' if slave_online else 'offline'
                })
        except Exception as e:
            current_app.logger.warning(f"Could not get slaves from DB: {e}")

        # For backwards compatibility, also include 'slave' key if there's at least one slave
        if result['slaves']:
            result['slave'] = result['slaves'][0]
        else:
            result['slave'] = {
                'name': '',
                'ip': '',
                'status': 'offline'
            }

        return result

    def reload_zone(self, zone_name: str) -> Tuple[bool, str]:
        """Reload a specific zone"""
        if not is_valid_zone_name(zone_name):
            return False, "Invalid zone name"
        return self._run_rndc('reload', zone_name)

    def reload_all(self) -> Tuple[bool, str]:
        """Reload all zones"""
        return self._run_rndc('reload')

    @staticmethod
    def declared_master_zones(content: str) -> List[Tuple[str, str]]:
        """(zone name, file) of every master zone declared in a named.conf.local text."""
        # Remove single-line comments before parsing
        content_no_comments = re.sub(r'//.*$', '', content, flags=re.MULTILINE)
        zone_pattern = r'zone\s+"([^"]+)"\s*\{[^}]*?type\s+master[^}]*?file\s+"([^"]+)"'
        return re.findall(zone_pattern, content_no_comments, re.DOTALL | re.IGNORECASE)

    def get_zones(self) -> Dict[str, dict]:
        """Get all zones from named.conf.local"""
        zones = {}
        try:
            if os.path.exists(self.named_conf_local):
                with open(self.named_conf_local, 'r') as f:
                    content = f.read()

                for zone_name, zone_file in self.declared_master_zones(content):
                    # Get the filename from the path
                    if zone_file.startswith('/'):
                        file_path = zone_file
                        file_name = os.path.basename(zone_file)
                    else:
                        file_name = zone_file
                        file_path = os.path.join(self.zones_path, zone_file)

                    zones[zone_name] = {
                        'name': zone_name,
                        'file': file_name,
                        'path': file_path,
                        'exists': os.path.exists(file_path)
                    }
        except Exception as e:
            current_app.logger.error(f"Error reading zones: {e}")

        return zones

    def get_zone_content(self, zone_name: str) -> Optional[str]:
        """Read zone file content"""
        zones = self.get_zones()
        if zone_name not in zones:
            return None

        zone_path = zones[zone_name]['path']
        try:
            with open(zone_path, 'r') as f:
                return f.read()
        except Exception as e:
            current_app.logger.error(f"Error reading zone {zone_name}: {e}")
            return None

    def parse_zone_records(self, content: str) -> List[dict]:
        """Parse zone file content into records"""
        records = []
        for line in content.split('\n'):
            line = line.strip()
            # Skip comments, empty lines, TTL, and SOA block
            if not line or line.startswith(';') or line.startswith('$'):
                continue
            if line.startswith('@') and 'SOA' in line:
                continue

            # Parse record line: hostname IN TYPE value
            match = re.match(r'^(\S+)\s+(?:(\d+)\s+)?IN\s+(\w+)\s+(.+)$', line)
            if match:
                records.append({
                    'hostname': match.group(1),
                    'ttl': match.group(2),
                    'type': match.group(3),
                    'value': match.group(4).strip()
                })

        return records

    def validate_zone(self, zone_name: str, content: str) -> Tuple[bool, str]:
        """Validate zone content using named-checkzone"""
        if not is_valid_zone_name(zone_name):
            return False, "Invalid zone name"

        named_checkzone_path = shutil.which('named-checkzone')
        if not named_checkzone_path:
            return False, "named-checkzone is not installed"

        # A private, unpredictable temp file: a name derived from the zone was
        # shared by concurrent requests, so one request's content could be
        # validated in place of another's.
        fd, temp_file = tempfile.mkstemp(prefix='zone-check-', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w') as f:
                f.write(content)

            result = subprocess.run(
                [named_checkzone_path, zone_name, temp_file],
                capture_output=True,
                text=True,
                timeout=10
            )

            if result.returncode == 0 and 'OK' in result.stdout:
                return True, "Zone is valid"
            output = (result.stderr or result.stdout).replace(temp_file, f'db.{zone_name}')
            return False, output.strip()

        except subprocess.TimeoutExpired:
            return False, "Zone validation timed out"
        except Exception as e:
            current_app.logger.error(f"Zone validation error for {zone_name}: {e}")
            return False, "Zone validation could not be run"
        finally:
            if os.path.exists(temp_file):
                os.remove(temp_file)

    def increment_serial(self, serial: int) -> int:
        """Next DNS serial (YYYYMMDDNN format).

        Always strictly greater than the current one: a serial that stops
        rising (the old code capped at 99 changes a day) or goes backwards
        (a serial dated in the future) means slaves stop picking up changes.
        """
        today_first = int(datetime.now().strftime('%Y%m%d') + '01')
        return max(serial + 1, today_first)

    def _write_zone_file(self, zone_path: str, content: str) -> None:
        """Replace a zone file atomically, so named never loads half a file."""
        directory = os.path.dirname(zone_path) or '.'
        fd, temp_path = tempfile.mkstemp(prefix='.zone-', suffix='.tmp', dir=directory)
        try:
            with os.fdopen(fd, 'w') as f:
                f.write(content)
            os.chmod(temp_path, 0o644)
            os.replace(temp_path, zone_path)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

    def update_zone_content(self, zone_name: str, content: str) -> Tuple[bool, str]:
        """Update zone file content"""
        zones = self.get_zones()
        if zone_name not in zones:
            return False, f"Zone {zone_name} not found"

        zone_path = zones[zone_name]['path']

        # Update serial
        serial_match = re.search(r'(\d{10})\s*;\s*Serial', content)
        if serial_match:
            old_serial = int(serial_match.group(1))
            new_serial = self.increment_serial(old_serial)
            content = content.replace(
                serial_match.group(0),
                f'{new_serial} ; Serial',
                1
            )

        # Validate before writing
        valid, msg = self.validate_zone(zone_name, content)
        if not valid:
            return False, f"Validation failed: {msg}"

        try:
            self._write_zone_file(zone_path, content)

            # Reload zone
            success, msg = self.reload_zone(zone_name)
            if not success:
                current_app.logger.error(f"Reload of {zone_name} failed: {msg}")
                return False, "Zone updated but reload failed"

            return True, "Zone updated successfully"

        except Exception as e:
            current_app.logger.error(f"Error writing zone {zone_name}: {e}")
            return False, "Could not write the zone file"

    @staticmethod
    def _format_record(name: str, record_type: str, value: str, ttl=None) -> str:
        if ttl is None:
            return f"{name:<16} IN  {record_type:<6} {value}"
        return f"{name:<16} {ttl}  IN  {record_type:<6} {value}"

    @staticmethod
    def _same_rdata(left: str, right: str, record_type: str = '') -> bool:
        """Whether two record data strings are the same data.

        Domain names compare case-insensitively; text (TXT, CAA) does not: two
        verification tokens that differ only in case are different records.
        """
        left, right = ' '.join(left.split()), ' '.join(right.split())
        if record_type.upper() in ('TXT', 'CAA'):
            return left == right
        return left.lower() == right.lower()

    @staticmethod
    def _parse_record_line(line: str):
        """(owner, type, rdata) of a resource record line, or None for
        comments, directives, the SOA block and anything else."""
        stripped = line.strip()
        if not stripped or stripped.startswith(';') or stripped.startswith('$'):
            return None
        if 'SOA' in stripped:
            return None
        match = RECORD_LINE_RE.match(stripped)
        if not match:
            return None
        return match.group(1), match.group(3), match.group(4).strip()

    @_serialized
    def add_record(self, zone_name: str, hostname: str, record_type: str, value: str) -> Tuple[bool, str]:
        """Add a DNS record to zone"""
        record = normalize_record({'name': hostname, 'type': record_type, 'value': value})

        content = self.get_zone_content(zone_name)
        if content is None:
            return False, f"Zone {zone_name} not found"

        new_record = self._format_record(record['name'], record['type'], record['value'])

        # Find position to insert (after last record of same type, or at end)
        lines = content.split('\n')
        insert_pos = len(lines) - 1

        for i in range(len(lines) - 1, -1, -1):
            if f"IN  {record['type']}" in lines[i] or 'IN A' in lines[i]:
                insert_pos = i + 1
                break

        lines.insert(insert_pos, new_record)
        content = '\n'.join(lines)

        return self.update_zone_content(zone_name, content)

    @_serialized
    def delete_record(self, zone_name: str, hostname: str, record_type: str, value: str = None) -> Tuple[bool, str]:
        """Delete a DNS record from zone.

        Owner and type are compared for equality, never as substrings: asking
        to delete "www" must not take "www2" (or, for a short name like "a",
        every A record in the zone) with it. With `value` only the record with
        that data goes; without it, every record of that owner and type.
        """
        hostname = normalize_record_name(hostname)
        record_type = normalize_record_type(record_type)

        content = self.get_zone_content(zone_name)
        if content is None:
            return False, f"Zone {zone_name} not found"

        new_lines = []
        removed = False

        for line in content.split('\n'):
            parsed = self._parse_record_line(line)
            if parsed:
                owner, rtype, rdata = parsed
                if (owner.lower() == hostname.lower()
                        and rtype.upper() == record_type
                        and (not value or self._same_rdata(rdata, value, rtype))):
                    removed = True
                    continue  # Skip this line (delete)

            new_lines.append(line)

        if not removed:
            return False, "Record not found"

        content = '\n'.join(new_lines)
        return self.update_zone_content(zone_name, content)

    def _also_notify_statement(self) -> str:
        """`also-notify` clause listing the registered slaves.

        BIND builds a zone's NOTIFY target set from its NS RRset and drops the
        server named in the SOA MNAME. Zones created here carry a single NS which
        *is* the MNAME, so the target set comes out empty and the master notifies
        nobody -- slaves then only converge on SOA refresh. `also-notify` takes
        addresses rather than an ACL name, so the "slaves" ACL cannot be reused.
        """
        from models import Slave
        # Bare IP literals only: this is written straight into named.conf.local.
        ips = [ip for ip in (normalize_ip(s.ip_address) for s in Slave.get_active()) if ip]
        if not ips:
            return 'also-notify { };'
        return 'also-notify { %s };' % ' '.join('%s;' % ip for ip in ips)

    def _zone_exists(self, zone_name: str) -> bool:
        """Case-insensitive: BIND treats "Example.com" and "example.com" as the
        same zone and refuses a config that declares both."""
        return zone_name.lower() in {name.lower().rstrip('.') for name in self.get_zones()}

    def _install_zone(self, zone_name: str, content: str) -> Tuple[bool, str]:
        """Write a new zone file and declare it in named.conf.local.

        The new named.conf.local is checked with named-checkconf before it
        replaces the live one, and if named still refuses to load it the
        previous config is put back -- a zone that cannot be loaded must not
        leave named unable to reload or restart.
        """
        valid, msg = self.validate_zone(zone_name, content)
        if not valid:
            return False, f"Zone validation failed: {msg}"

        zone_file = f"db.{zone_name}"
        zone_path = os.path.join(self.zones_path, zone_file)

        # A file without a declaration (left by a restore or a manual edit) is
        # moved aside rather than overwritten or allowed to block the zone.
        orphan = None
        if os.path.exists(zone_path):
            orphan = os.path.join(
                self.zones_path,
                '.orphan-%s-%s' % (zone_file, datetime.now().strftime('%Y%m%d%H%M%S')),
            )
            os.replace(zone_path, orphan)
            current_app.logger.warning(f"Moved undeclared {zone_path} aside to {orphan}")

        def put_orphan_back():
            if orphan and os.path.exists(orphan) and not os.path.exists(zone_path):
                os.replace(orphan, zone_path)

        try:
            with open(self.named_conf_local, 'r') as f:
                previous_config = f.read()
        except OSError as e:
            current_app.logger.error(f"Cannot read {self.named_conf_local}: {e}")
            put_orphan_back()
            return False, "Could not read the BIND configuration"

        zone_config = f'''
zone "{zone_name}" {{
    type master;
    file "{zone_path}";
    allow-transfer {{ slaves; }};
    allow-update {{ none; }};
    notify yes;
    {self._also_notify_statement()}
}};
'''

        try:
            self._write_zone_file(zone_path, content)

            ok, msg = write_named_conf_checked(
                self.named_conf_local, previous_config + zone_config
            )
            if not ok:
                current_app.logger.error(f"named-checkconf rejected zone {zone_name}: {msg}")
                os.remove(zone_path)
                put_orphan_back()
                return False, "BIND rejected the configuration for this zone"

            success, msg = self.reload_all()
            if not success:
                current_app.logger.error(
                    f"Reload failed after creating {zone_name}, rolling back: {msg}"
                )
                with open(self.named_conf_local, 'w') as f:
                    f.write(previous_config)
                os.remove(zone_path)
                put_orphan_back()
                self.reload_all()
                return False, "BIND could not load the new zone; nothing was changed"

            return True, f"Zone {zone_name} created successfully"

        except Exception as e:
            current_app.logger.error(f"Error creating zone {zone_name}: {e}")
            if os.path.exists(zone_path):
                os.remove(zone_path)
            put_orphan_back()
            return False, "Could not create the zone"

    @_serialized
    def create_zone(self, zone_name: str, nameserver_ip: str, admin_email: str = None) -> Tuple[bool, str]:
        """Create a new DNS zone"""
        zone_name = normalize_zone_name(zone_name)
        nameserver_ip = normalize_ip(nameserver_ip)
        if nameserver_ip is None:
            return False, "Nameserver address must be an IP address"
        admin = normalize_soa_rname(admin_email or f'admin.{zone_name}')

        if self._zone_exists(zone_name):
            return False, f"Zone {zone_name} already exists"

        serial = datetime.now().strftime('%Y%m%d') + '01'
        address_type = 'AAAA' if ':' in nameserver_ip else 'A'

        content = f"""$TTL 86400
@   IN  SOA     ns1.{zone_name}. {admin} (
                {serial} ; Serial
                3600       ; Refresh (1 hour)
                1800       ; Retry (30 minutes)
                604800     ; Expire (1 week)
                86400 )    ; Minimum TTL (24 hours)

; Nameservers
@               IN  NS      ns1.{zone_name}.

; Nameserver A record
ns1             IN  {address_type:<7} {nameserver_ip}

; Add your records below
"""
        return self._install_zone(zone_name, content)

    @_serialized
    def delete_zone(self, zone_name: str) -> Tuple[bool, str]:
        """Delete a DNS zone"""
        zones = self.get_zones()
        if zone_name not in zones:
            return False, f"Zone {zone_name} not found"

        zone_path = zones[zone_name]['path']

        try:
            # Remove from named.conf.local
            with open(self.named_conf_local, 'r') as f:
                config_content = f.read()

            # Remove zone block using regex
            pattern = rf'\n*zone\s+"{re.escape(zone_name)}"\s*\{{[\s\S]*?^\}};\s*'
            new_content = re.sub(pattern, '\n', config_content, flags=re.MULTILINE)

            # Verify zone was removed
            if f'zone "{zone_name}"' in new_content:
                return False, "Failed to remove zone from configuration"

            ok, msg = write_named_conf_checked(self.named_conf_local, new_content)
            if not ok:
                current_app.logger.error(
                    f"named-checkconf rejected the config without {zone_name}: {msg}"
                )
                return False, "BIND rejected the configuration; nothing was changed"

            # Delete the zone file, but only one that lives in the zones
            # directory: the path comes from named.conf.local, and a file
            # clause pointing elsewhere must not turn this into deleting an
            # arbitrary file.
            zones_root = os.path.realpath(self.zones_path)
            real_zone_path = os.path.realpath(zone_path)
            if (os.path.dirname(real_zone_path) == zones_root
                    and os.path.isfile(real_zone_path)):
                os.remove(real_zone_path)
            elif os.path.exists(zone_path):
                current_app.logger.warning(
                    f"Zone file {zone_path} is outside {self.zones_path}; left in place"
                )

            # Reload BIND
            success, msg = self.reload_all()
            if not success:
                current_app.logger.error(f"Reload failed after deleting {zone_name}: {msg}")
                return False, "Zone deleted but reload failed"

            return True, f"Zone {zone_name} deleted successfully"

        except Exception as e:
            current_app.logger.error(f"Error deleting zone {zone_name}: {e}")
            return False, "Could not delete the zone"

    def flush_cache(self) -> Tuple[bool, str]:
        """Flush DNS cache"""
        return self._run_rndc('flush')

    # ==================== API COMPATIBILITY METHODS ====================

    def list_zones(self) -> List[dict]:
        """List all zones as a list (API compatible)"""
        zones_dict = self.get_zones()
        zones_list = []

        for zone_name, zone_data in zones_dict.items():
            # Get serial from zone file
            serial = None
            if zone_data.get('exists'):
                content = self.get_zone_content(zone_name)
                if content:
                    serial_match = re.search(r'(\d{10})\s*;\s*Serial', content)
                    if serial_match:
                        serial = serial_match.group(1)

            zones_list.append({
                'name': zone_name,
                'type': 'master',
                'file': zone_data.get('file'),
                'serial': serial,
                'status': 'active' if zone_data.get('exists') else 'error'
            })

        return zones_list

    def get_zone(self, zone_name: str) -> Optional[dict]:
        """Get a single zone by name"""
        zones = self.get_zones()
        if zone_name not in zones:
            return None

        zone_data = zones[zone_name]
        serial = None
        ttl = 86400
        refresh = 7200
        retry = 3600
        expire = 1209600
        minimum = 3600
        primary_ns = None
        admin_email = None

        content = self.get_zone_content(zone_name)

        if content:
            # Extract Serial
            serial_match = re.search(r'(\d{10})\s*;\s*Serial', content)
            if serial_match:
                serial = serial_match.group(1)

            # Extract TTL from $TTL directive
            ttl_match = re.search(r'\$TTL\s+(\d+)', content)
            if ttl_match:
                ttl = int(ttl_match.group(1))

            # Extract SOA record info
            # Format: @ IN SOA ns1.domain. admin.domain. ( serial refresh retry expire minimum )
            soa_match = re.search(r'@\s+IN\s+SOA\s+(\S+)\s+(\S+)\s*\(', content)
            if soa_match:
                primary_ns = soa_match.group(1).rstrip('.')
                admin_email = soa_match.group(2).rstrip('.').replace('.', '@', 1)

            # Extract SOA timing values
            refresh_match = re.search(r'(\d+)\s*;\s*Refresh', content)
            if refresh_match:
                refresh = int(refresh_match.group(1))

            retry_match = re.search(r'(\d+)\s*;\s*Retry', content)
            if retry_match:
                retry = int(retry_match.group(1))

            expire_match = re.search(r'(\d+)\s*;\s*Expire', content)
            if expire_match:
                expire = int(expire_match.group(1))

            minimum_match = re.search(r'(\d+)\s*;\s*(?:Minimum|Negative)', content)
            if minimum_match:
                minimum = int(minimum_match.group(1))

        return {
            'name': zone_name,
            'type': 'master',
            'file': zone_data.get('file'),
            'path': zone_data.get('path'),
            'serial': serial,
            'ttl': ttl,
            'refresh': refresh,
            'retry': retry,
            'expire': expire,
            'minimum': minimum,
            'primary_ns': primary_ns,
            'admin_email': admin_email,
            'status': 'active' if zone_data.get('exists') else 'error'
        }

    def get_zone_records(self, zone_name: str) -> List[dict]:
        """Get all records for a zone"""
        content = self.get_zone_content(zone_name)
        if not content:
            return []

        records = []
        record_id = 1

        for line in content.split('\n'):
            line = line.strip()
            # Skip comments, empty lines, directives
            if not line or line.startswith(';') or line.startswith('$'):
                continue

            # Skip SOA records (multiline)
            if 'SOA' in line:
                continue

            # Parse record: hostname [TTL] IN TYPE value
            # Pattern handles optional TTL
            match = re.match(r'^(\S+)\s+(?:(\d+)\s+)?(?:IN\s+)?(\w+)\s+(.+)$', line)
            if match:
                hostname = match.group(1)
                ttl = match.group(2) or '3600'
                rec_type = match.group(3)
                value = match.group(4).strip()

                # Skip NS records pointing to self
                if rec_type == 'NS' and hostname == '@':
                    continue

                records.append({
                    'id': record_id,
                    'name': hostname,
                    'ttl': int(ttl),
                    'type': rec_type,
                    'value': value
                })
                record_id += 1

        return records

    @_serialized
    def create_zone_from_data(self, zone_data: dict) -> Tuple[bool, str]:
        """Create zone from dictionary data (API compatible)"""
        zone_name = normalize_zone_name(zone_data['name'])
        primary_ns = normalize_soa_name(
            zone_data.get('primary_ns') or f'ns1.{zone_name}', 'primary_ns'
        )
        admin = normalize_soa_rname(zone_data.get('admin_email') or f'admin.{zone_name}')
        ttl = to_int(zone_data.get('ttl', 86400), 'ttl')
        refresh = to_int(zone_data.get('refresh', 3600), 'refresh')
        retry = to_int(zone_data.get('retry', 1800), 'retry')
        expire = to_int(zone_data.get('expire', 604800), 'expire')
        minimum = to_int(zone_data.get('minimum', 86400), 'minimum')

        if self._zone_exists(zone_name):
            return False, f"Zone {zone_name} already exists"

        master_ip = normalize_ip(self.dns_master_ip)
        if master_ip is None:
            return False, "DNS_MASTER_IP is not a valid IP address"
        address_type = 'AAAA' if ':' in master_ip else 'A'

        # Generate zone file content
        serial = datetime.now().strftime('%Y%m%d') + '01'

        # Get the nameserver hostname without trailing dot
        ns_hostname = primary_ns.rstrip('.')
        if '.' in ns_hostname:
            ns_short = ns_hostname.split('.')[0]  # e.g., ns1
        else:
            ns_short = ns_hostname

        content = f"""$TTL {ttl}
@   IN  SOA     {primary_ns} {admin} (
                {serial} ; Serial
                {refresh}       ; Refresh
                {retry}       ; Retry
                {expire}     ; Expire
                {minimum} )    ; Minimum TTL

; Nameservers
@               IN  NS      {ns_short}

; Nameserver A record
{ns_short}            IN  {address_type:<7} {master_ip}

; Add your records below
"""
        return self._install_zone(zone_name, content)

    def add_record_from_data(self, zone_name: str, record_data: dict) -> Tuple[bool, str]:
        """Add record from dictionary data (API compatible)"""
        try:
            record = normalize_record(record_data)
        except ValidationError as exc:
            return False, str(exc)
        return self.add_record(zone_name, record['name'], record['type'], record['value'])

    @_serialized
    def update_record(self, zone_name: str, old_name: str, old_type: str, new_data: dict) -> Tuple[bool, str]:
        """Update an existing record.

        Exactly one line is rewritten. When several records share the owner
        and type (two MX, several TXT at "@"), `old_value` in new_data says
        which one; without it the request is refused rather than collapsing
        all of them into copies of the new record.
        """
        old_name = normalize_record_name(old_name)
        old_type = normalize_record_type(old_type)
        old_value = new_data.get('old_value')

        merged = dict(new_data)
        merged.setdefault('name', old_name)
        merged.setdefault('type', old_type)
        record = normalize_record(merged)

        content = self.get_zone_content(zone_name)
        if content is None:
            return False, f"Zone {zone_name} not found"

        lines = content.split('\n')
        candidates = []
        for index, line in enumerate(lines):
            parsed = self._parse_record_line(line)
            if not parsed:
                continue
            owner, rtype, rdata = parsed
            if owner.lower() == old_name.lower() and rtype.upper() == old_type:
                candidates.append((index, rdata))

        if isinstance(old_value, str) and old_value.strip():
            candidates = [c for c in candidates if self._same_rdata(c[1], old_value, old_type)]

        if not candidates:
            return False, "Record not found"
        if len(candidates) > 1:
            return False, (
                "Several records match this name and type; "
                "send old_value to say which one to update"
            )

        lines[candidates[0][0]] = self._format_record(
            record['name'], record['type'], record['value'], record['ttl']
        )

        content = '\n'.join(lines)
        return self.update_zone_content(zone_name, content)

    @_serialized
    def update_zone_soa(self, zone_name: str, soa_data: dict) -> Tuple[bool, str]:
        """Update zone SOA settings"""
        content = self.get_zone_content(zone_name)
        if content is None:
            return False, f"Zone {zone_name} not found"

        # Each value is coerced to an integer and substituted through a
        # function: as raw text it could carry a newline and a directive into
        # the zone file, and as a replacement template a backslash in it is a
        # regex group reference.
        fields = (
            ('ttl', r'\$TTL\s+\d+', '$TTL {}'),
            ('refresh', r'(\d+)\s*;\s*Refresh', '{}       ; Refresh'),
            ('retry', r'(\d+)\s*;\s*Retry', '{}       ; Retry'),
            ('expire', r'(\d+)\s*;\s*Expire', '{}     ; Expire'),
            ('minimum', r'(\d+)\s*\)\s*;\s*Minimum', '{} )    ; Minimum'),
        )
        for field, pattern, template in fields:
            if field in soa_data and soa_data[field] is not None:
                replacement = template.format(to_int(soa_data[field], field))
                content = re.sub(pattern, lambda m: replacement, content)

        return self.update_zone_content(zone_name, content)
