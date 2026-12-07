"""
Slaves API - DNS Slave server management endpoints
"""
from flask import Blueprint, request, jsonify, current_app
import hmac
import ipaddress
import os
import re

from models import Slave, SlaveToken, audit_log
from api.auth import token_required, admin_required
from services.validation import (
    is_valid_hostname,
    named_conf_lock,
    normalize_ip,
    write_named_conf_checked,
)

slaves_api = Blueprint('slaves_api', __name__, url_prefix='/api/slaves')


# ============================================
# Slave-facing endpoints (no user session)
# ============================================

HOSTNAME_MAX = 255


def _presented_enrollment_token():
    """Enrollment token from the request.

    Preferred: the X-Slave-Token header or the JSON body. The query string is
    still read so that slaves installed with an older installer can enroll, but
    it is the worst place for a secret -- it lands in the nginx and gunicorn
    access logs.
    """
    value = request.headers.get('X-Slave-Token')
    if value:
        return value.strip()
    body = request.get_json(silent=True)
    if isinstance(body, dict) and isinstance(body.get('token'), str):
        return body['token'].strip()
    value = request.args.get('token')
    if value:
        current_app.logger.warning(
            'Enrollment token received in the query string from %s; '
            'update the slave installer so it is sent as a header.',
            request.remote_addr,
        )
        return value.strip()
    return None


def _agent_token():
    path = current_app.config.get(
        'SLAVE_AGENT_TOKEN_PATH', '/opt/dns-manager/slave-agent.token'
    )
    try:
        with open(path, 'r') as f:
            return f.read().strip()
    except OSError:
        return ''


def _request_is_from_slave():
    """True for a caller that is a known slave: either it presents the
    slave-agent bearer token, or it connects from a registered active slave."""
    auth = request.headers.get('Authorization', '')
    agent_token = _agent_token()
    if agent_token and auth.startswith('Bearer '):
        presented = auth[len('Bearer '):].strip()
        if hmac.compare_digest(presented.encode(), agent_token.encode()):
            return True
    peer = normalize_ip(request.remote_addr or '')
    if peer is None:
        return False
    if ipaddress.ip_address(peer).is_loopback:
        return True
    slave = Slave.get_by_ip(peer)
    return slave is not None and slave.status == 'active'


@slaves_api.route('/zones', methods=['GET'])
def get_zones_for_sync():
    """
    Zone list a slave reconciles against (names and file names, no records).

    Not behind a user session -- the slave agent calls it -- but not public
    either: the list is the full inventory of internal zone names, so only a
    known slave gets it.
    """
    if not _request_is_from_slave():
        return jsonify({'error': 'Unauthorized'}), 401

    from services.dns_service import DNSService
    dns = DNSService()
    zones = dns.list_zones()

    # Only return master zones (slaves should sync these)
    master_zones = [
        {'name': z['name'], 'type': z.get('type', 'master'), 'file': z.get('file', f"db.{z['name']}")}
        for z in zones if z.get('type', 'master') == 'master'
    ]

    return jsonify({
        'zones': master_zones,
        'total': len(master_zones)
    })


@slaves_api.route('/config', methods=['GET', 'POST'])
def get_slave_config():
    """
    Configuration for a slave installation, gated by an enrollment token.

    The token is pinned to the first address that presents it, so a token that
    leaks afterwards (a log, a process list, the wire) cannot be replayed from
    another host to collect the slave-agent secret.
    """
    token_value = _presented_enrollment_token()

    if not token_value:
        return jsonify({'error': 'Token required'}), 401

    token = SlaveToken.get_by_token(token_value)

    # One message for every failure: the caller must not learn whether a token
    # exists, has expired or has been used.
    if not token or not token.is_valid():
        return jsonify({'error': 'Invalid or expired token'}), 401

    peer = normalize_ip(request.remote_addr or '')
    if not token.bind_to_ip(peer):
        current_app.logger.warning(
            'Enrollment token %s presented from %s but it is pinned to another address',
            token.id, request.remote_addr,
        )
        return jsonify({'error': 'Invalid or expired token'}), 401

    # Get list of zones for slave configuration
    from services.dns_service import DNSService
    dns = DNSService()
    zones = dns.list_zones()

    # Get master IP (for slave configuration)
    master_ip = request.host.split(':')[0]  # Get hostname/IP from request

    # The master's RNDC key is deliberately NOT part of this response. A slave
    # only ever talks to its own named over loopback and generates its own key;
    # shipping the master's key handed remote control of the master's named to
    # every slave and to anyone who could read the enrollment exchange.
    return jsonify({
        'master_ip': master_ip,
        'zones': [{'name': z['name'], 'file': z['file']} for z in zones],
        'bind_config_dir': current_app.config.get('BIND_CONFIG_DIR', '/etc/bind'),
        'zones_path': current_app.config.get('ZONES_PATH', '/var/lib/bind/zones'),
        'slave_agent_token': _agent_token(),
    })


@slaves_api.route('/register', methods=['POST'])
def register_slave():
    """
    Register a new slave server.
    Called by the installer after the slave's BIND is configured.
    """
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({'error': 'No data provided'}), 400

    token_value = _presented_enrollment_token()
    if not token_value:
        return jsonify({'error': 'Token required'}), 401

    # The address is written into named.conf.local (ACL, also-notify) and used
    # to build the push URL. It is the address the request came from: that is
    # the one the slave's zone transfers will come from too. A different
    # address in the body is refused, because otherwise one enrollment token
    # could open zone transfers (and the agent token push) to any host.
    peer = normalize_ip(request.remote_addr or '')
    if peer is None or ipaddress.ip_address(peer).is_unspecified:
        return jsonify({'error': 'Could not determine slave address'}), 400
    claimed = data.get('ip_address')
    if claimed:
        if normalize_ip(claimed) != peer:
            current_app.logger.warning(
                'Slave registration from %s claimed address %r; refused', peer, str(claimed)[:64]
            )
            return jsonify({
                'error': 'Register from the address the slave uses to reach the master',
                'connection_address': peer,
            }), 400
    slave_ip = peer

    hostname = data.get('hostname')
    if hostname is not None:
        if not isinstance(hostname, str) or not is_valid_hostname(hostname):
            return jsonify({'error': 'Invalid hostname'}), 400
        hostname = hostname[:HOSTNAME_MAX]

    token = SlaveToken.get_by_token(token_value)
    if not token or not token.is_valid() or not token.bound_ip_matches(peer):
        return jsonify({'error': 'Invalid or expired token'}), 401

    # Consume the token first, atomically: with several workers a
    # check-then-act let one token register several slaves in parallel.
    if not token.consume(slave_ip):
        return jsonify({'error': 'Invalid or expired token'}), 401

    # Check if slave already exists
    existing = Slave.get_by_ip(slave_ip)
    if existing:
        # Update existing slave
        existing.hostname = hostname
        existing.set_status('active')
        existing.update_last_seen()
        slave = existing
    else:
        # Create new slave
        slave = Slave.create(
            ip_address=slave_ip,
            hostname=hostname,
            notes=f'Registered via enrollment token #{token.id}'
        )

    # Update BIND configuration to allow transfer to this slave
    update_result = update_bind_slave_config()

    audit_log(
        'slave_registered',
        'slave',
        slave_ip,
        new_value={'hostname': hostname, 'token_id': token.id}
    )

    return jsonify({
        'message': 'Slave registered successfully',
        'slave': slave.to_dict(),
        'bind_updated': update_result
    })


@slaves_api.route('/heartbeat', methods=['POST'])
def slave_heartbeat():
    """
    Heartbeat endpoint for slaves to report status.

    The slave is identified by where the request comes from, not by what the
    body claims: otherwise anyone could keep a dead slave looking alive.
    """
    data = request.get_json(silent=True) or {}
    peer = normalize_ip(request.remote_addr or '')

    slave = Slave.get_by_ip(peer) if peer else None

    if not slave and _request_is_from_slave():
        # A slave behind NAT, or one reporting for a secondary address: it has
        # proven itself with the agent token, so the claimed address is taken.
        claimed = normalize_ip(data.get('ip_address') or '')
        slave = Slave.get_by_ip(claimed) if claimed else None

    if not slave:
        return jsonify({'error': 'Slave not registered'}), 404

    slave.update_last_seen()

    # Update sync time if provided
    if data.get('last_sync'):
        slave.update_last_sync()

    return jsonify({'status': 'ok'})


# ============================================
# Admin endpoints (require authentication)
# ============================================

@slaves_api.route('', methods=['GET'])
@token_required
@admin_required
def list_slaves(current_user):
    """List all registered slaves"""
    slaves = Slave.get_all()
    return jsonify({
        'slaves': [s.to_dict() for s in slaves],
        'total': len(slaves)
    })


@slaves_api.route('/<int:slave_id>', methods=['GET'])
@token_required
@admin_required
def get_slave(current_user, slave_id):
    """Get a specific slave"""
    slave = Slave.query.get(slave_id)

    if not slave:
        return jsonify({'error': 'Slave not found'}), 404

    return jsonify(slave.to_dict())


@slaves_api.route('/<int:slave_id>', methods=['DELETE'])
@token_required
@admin_required
def delete_slave(current_user, slave_id):
    """Remove a slave"""
    slave = Slave.query.get(slave_id)

    if not slave:
        return jsonify({'error': 'Slave not found'}), 404

    ip_address = slave.ip_address
    slave.delete()

    # Update BIND configuration
    update_bind_slave_config()

    audit_log(
        'slave_deleted',
        'slave',
        ip_address,
        user=current_user
    )

    return jsonify({'message': 'Slave removed successfully'})


@slaves_api.route('/<int:slave_id>/status', methods=['PUT'])
@token_required
@admin_required
def update_slave_status(current_user, slave_id):
    """Update slave status"""
    slave = Slave.query.get(slave_id)

    if not slave:
        return jsonify({'error': 'Slave not found'}), 404

    data = request.get_json(silent=True) or {}
    new_status = data.get('status')

    if new_status not in ['active', 'inactive', 'pending', 'error']:
        return jsonify({'error': 'Invalid status'}), 400

    old_status = slave.status
    slave.set_status(new_status)

    # Update BIND if status changed to/from active
    if (old_status == 'active') != (new_status == 'active'):
        update_bind_slave_config()

    audit_log(
        'slave_status_changed',
        'slave',
        slave.ip_address,
        old_value={'status': old_status},
        new_value={'status': new_status},
        user=current_user
    )

    return jsonify(slave.to_dict())


# ============================================
# Token management
# ============================================

@slaves_api.route('/tokens', methods=['GET'])
@token_required
@admin_required
def list_tokens(current_user):
    """List all active integration tokens"""
    # Read-only: expired tokens are purged when a new one is generated.
    tokens = SlaveToken.get_active()
    return jsonify({
        'tokens': [t.to_dict() for t in tokens],
        'total': len(tokens)
    })


@slaves_api.route('/tokens', methods=['POST'])
@token_required
@admin_required
def generate_token(current_user):
    """Generate a new integration token"""
    data = request.get_json(silent=True) or {}
    expiry_minutes = data.get('expiry_minutes',
        current_app.config.get('SLAVE_TOKEN_EXPIRY_MINUTES', 60))

    if isinstance(expiry_minutes, bool) or not isinstance(expiry_minutes, int):
        return jsonify({'error': 'expiry_minutes must be an integer'}), 400

    # Between one minute and 24 hours (1440 minutes)
    expiry_minutes = max(1, min(expiry_minutes, 1440))

    SlaveToken.cleanup_expired()

    token = SlaveToken.generate(
        user_id=current_user.id,
        expiry_minutes=expiry_minutes
    )

    audit_log(
        'slave_token_generated',
        'slave_token',
        str(token.id),
        new_value={'expiry_minutes': expiry_minutes},
        user=current_user
    )

    # The token value is returned here and never again: only its hash is stored.
    token_data = token.to_dict()
    token_data['token'] = token.plaintext

    master_ip = current_app.config.get('DNS_MASTER_IP') or request.host.split(':')[0]
    install_command = (
        'curl -fsSL https://get.privum.cloud/dns | sudo bash -s -- --slave '
        f'--master-ip={master_ip} --token={token.plaintext}'
    )

    return jsonify({
        'token': token_data,
        'install_command': install_command
    })


@slaves_api.route('/tokens/<int:token_id>', methods=['DELETE'])
@token_required
@admin_required
def revoke_token(current_user, token_id):
    """Revoke an integration token"""
    token = SlaveToken.query.get(token_id)

    if not token:
        return jsonify({'error': 'Token not found'}), 404

    from models import db
    db.session.delete(token)
    db.session.commit()

    audit_log(
        'slave_token_revoked',
        'slave_token',
        str(token_id),
        user=current_user
    )

    return jsonify({'message': 'Token revoked'})


# ============================================
# Helper functions
# ============================================

def update_bind_slave_config():
    """
    Sync the master's BIND config with the registered slaves: the "slaves" ACL
    and allow-transfer (who may pull a zone), plus also-notify (who gets told
    that a zone changed).
    Returns True if successful, error message otherwise.
    """
    try:
        # Only bare IP literals reach the config. Rows are validated on the way
        # in, but the file is rebuilt from the database on every change, so a
        # bad row from an older version must not be re-emitted forever.
        slave_ips = []
        for slave in Slave.get_active():
            ip = normalize_ip(slave.ip_address)
            if ip is None:
                current_app.logger.error(
                    'Slave #%s has an invalid address and was left out of the '
                    'BIND config', slave.id
                )
                continue
            slave_ips.append(ip)

        named_conf_local = current_app.config.get('NAMED_CONF_LOCAL')

        if not named_conf_local or not os.path.exists(named_conf_local):
            return "Named config not found"

        with named_conf_lock(named_conf_local):
            with open(named_conf_local, 'r') as f:
                content = f.read()

            # Update or add slaves ACL
            slaves_acl = 'acl "slaves" {\n'
            for ip in slave_ips:
                slaves_acl += f'    {ip};\n'
            slaves_acl += '};'

            acl_pattern = r'acl\s+"slaves"\s*\{[^}]*\};'

            # Replacements go through a function so that nothing in the new
            # text is read as a regex group reference.
            if re.search(acl_pattern, content):
                content = re.sub(acl_pattern, lambda m: slaves_acl, content)
            else:
                content = slaves_acl + '\n\n' + content

            # Update allow-transfer in zone blocks
            transfer_pattern = r'allow-transfer\s*\{[^}]*\}'
            new_transfer = (
                'allow-transfer { slaves; }' if slave_ips
                else 'allow-transfer { none; }'
            )
            content = re.sub(transfer_pattern, lambda m: new_transfer, content)

            # Keep also-notify in sync with the registered slaves. notify yes
            # alone is not enough: BIND takes the NOTIFY targets from the zone's
            # NS RRset minus the SOA MNAME, and our zones have a single NS which
            # is that MNAME, so nothing would ever be notified and slaves would
            # only converge on SOA refresh. Addresses only -- an ACL name is not
            # accepted here, which is why the "slaves" ACL above cannot be reused.
            if slave_ips:
                new_also_notify = 'also-notify { %s }' % ' '.join('%s;' % ip for ip in slave_ips)
            else:
                new_also_notify = 'also-notify { }'

            also_notify_pattern = r'also-notify\s*\{[^}]*\}'

            if re.search(also_notify_pattern, content):
                content = re.sub(also_notify_pattern, lambda m: new_also_notify, content)
            else:
                # Not there yet: add it to each zone block, after its allow-transfer.
                content = re.sub(
                    r'(allow-transfer\s*\{[^}]*\};)',
                    lambda m: '%s\n    %s;' % (m.group(1), new_also_notify),
                    content
                )

            ok, message = write_named_conf_checked(named_conf_local, content)
            if not ok:
                current_app.logger.error(
                    'named-checkconf rejected the slave config update: %s', message
                )
                return 'BIND configuration rejected; nothing was changed'

        # Reload BIND
        from services.dns_service import DNSService
        dns = DNSService()
        success, msg = dns.reload_all()

        if success:
            return True
        current_app.logger.error('Slave config written but reload failed: %s', msg)
        return 'Config updated but reload failed'

    except Exception as e:
        current_app.logger.error(f"Error updating BIND config: {e}")
        return 'Internal error updating BIND configuration'
