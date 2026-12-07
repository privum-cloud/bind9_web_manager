"""
Zones API - DNS Zone management endpoints
"""
from flask import Blueprint, request, jsonify, current_app
from api.auth import token_required, admin_required, operator_required
from services.dns_service import DNSService
from services.slave_notifier import notify_zone_added, notify_zone_deleted
from services.validation import (
    ValidationError,
    normalize_record,
    normalize_record_name,
    normalize_record_type,
    normalize_zone_name,
    to_int,
)
from models import audit_log

zones_api = Blueprint('zones_api', __name__, url_prefix='/api/zones')

SOA_FIELDS = ('ttl', 'refresh', 'retry', 'expire', 'minimum')


def _json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def _failure(message, zone_name=None):
    """Error response for an operation the service refused.

    "not found" is the caller's problem; so is anything BIND's own checker
    said about the zone content. The rest is a server-side failure.
    """
    lowered = (message or '').lower()
    if 'not found' in lowered:
        return jsonify({'error': message}), 404
    if 'already exists' in lowered:
        return jsonify({'error': message}), 409
    if lowered.startswith(('validation failed', 'zone validation failed', 'several records')):
        return jsonify({'error': message}), 400
    current_app.logger.error('Zone operation failed (%s): %s', zone_name, message)
    return jsonify({'error': message}), 500


@zones_api.route('', methods=['GET'])
@token_required
def list_zones(current_user):
    """List all DNS zones"""
    dns = DNSService()
    zones = dns.list_zones()

    # Enrich with record count
    for zone in zones:
        records = dns.get_zone_records(zone['name'])
        zone['record_count'] = len(records)

    return jsonify({
        'zones': zones,
        'total': len(zones)
    })


@zones_api.route('/<zone_name>', methods=['GET'])
@token_required
def get_zone(current_user, zone_name):
    """Get zone details with all records"""
    dns = DNSService()
    zone = dns.get_zone(zone_name)

    if not zone:
        return jsonify({'error': 'Zone not found'}), 404

    records = dns.get_zone_records(zone_name)
    zone['records'] = records

    return jsonify(zone)


@zones_api.route('', methods=['POST'])
@token_required
@operator_required
def create_zone(current_user):
    """Create a new DNS zone"""
    data = _json_body()

    if not data:
        return jsonify({'error': 'No data provided'}), 400

    required_fields = ['name', 'primary_ns', 'admin_email']
    for field in required_fields:
        if field not in data:
            return jsonify({'error': f'Missing required field: {field}'}), 400

    # Everything below ends up in a zone file or in named.conf.local, so it is
    # validated here (for a clean 400) and again in the service.
    try:
        zone_data = {
            'name': normalize_zone_name(data['name']),
            'type': 'master',
            'primary_ns': data['primary_ns'],
            'admin_email': data['admin_email'],
            'ttl': to_int(data.get('ttl', 3600), 'ttl'),
            'refresh': to_int(data.get('refresh', 7200), 'refresh'),
            'retry': to_int(data.get('retry', 3600), 'retry'),
            'expire': to_int(data.get('expire', 1209600), 'expire'),
            'minimum': to_int(data.get('minimum', 3600), 'minimum'),
        }
    except ValidationError as exc:
        return jsonify({'error': str(exc)}), 400

    if not isinstance(zone_data['primary_ns'], str) or not isinstance(zone_data['admin_email'], str):
        return jsonify({'error': 'primary_ns and admin_email must be strings'}), 400

    dns = DNSService()

    success, message = dns.create_zone_from_data(zone_data)

    if not success:
        # The service reports its own validation errors as plain messages.
        lowered = message.lower()
        if 'already exists' in lowered:
            return jsonify({'error': 'Zone already exists'}), 409
        if 'must be' in lowered or 'invalid' in lowered or 'reserved' in lowered:
            return jsonify({'error': message}), 400
        return _failure(message, zone_data['name'])

    audit_log(
        'create',
        'dns_zone',
        zone_data['name'],
        new_value=zone_data,
        user=current_user
    )

    # Push the new zone to every registered slave so they pick it up
    # as a secondary zone without waiting for any polling. Fire-and-forget;
    # slaves reconcile themselves at startup if a push is missed.
    try:
        zone_record = dns.get_zone(zone_data['name']) or {}
        notify_zone_added(
            zone_data['name'],
            zone_record.get('file') or f"db.{zone_data['name']}",
        )
    except Exception:
        # Notification failures must never fail the user request.
        current_app.logger.exception('Slave push for new zone failed')

    return jsonify({
        'success': True,
        'message': 'Zone created successfully',
        'zone': zone_data
    }), 201


@zones_api.route('/<zone_name>', methods=['PUT'])
@token_required
@operator_required
def update_zone(current_user, zone_name):
    """Update zone SOA settings"""
    data = _json_body()

    if not data:
        return jsonify({'error': 'No data provided'}), 400

    try:
        soa_data = {
            field: to_int(data[field], field)
            for field in SOA_FIELDS
            if field in data and data[field] is not None
        }
    except ValidationError as exc:
        return jsonify({'error': str(exc)}), 400

    dns = DNSService()
    zone = dns.get_zone(zone_name)

    if not zone:
        return jsonify({'error': 'Zone not found'}), 404

    success, message = dns.update_zone_soa(zone_name, soa_data)

    if not success:
        return _failure(message, zone_name)

    audit_log(
        'update',
        'dns_zone',
        zone_name,
        old_value={field: zone.get(field) for field in soa_data},
        new_value=soa_data,
        user=current_user
    )
    return jsonify({
        'success': True,
        'message': 'Zone updated successfully'
    })


@zones_api.route('/<zone_name>', methods=['DELETE'])
@token_required
@admin_required
def delete_zone(current_user, zone_name):
    """Delete a DNS zone"""
    dns = DNSService()
    zone = dns.get_zone(zone_name)

    if not zone:
        return jsonify({'error': 'Zone not found'}), 404

    success, message = dns.delete_zone(zone_name)

    if not success:
        return _failure(message, zone_name)

    audit_log(
        'delete',
        'dns_zone',
        zone_name,
        old_value={'name': zone_name, 'serial': zone.get('serial')},
        user=current_user
    )
    try:
        notify_zone_deleted(zone_name)
    except Exception:
        current_app.logger.exception('Slave push for deleted zone failed')

    return jsonify({
        'success': True,
        'message': 'Zone deleted successfully'
    })


@zones_api.route('/<zone_name>/sync', methods=['POST'])
@token_required
@operator_required
def sync_zone(current_user, zone_name):
    """Reload/sync zone on DNS server"""
    dns = DNSService()

    # Only a zone this server manages: the name goes to rndc as an argument.
    if not dns.get_zone(zone_name):
        return jsonify({'error': 'Zone not found'}), 404

    success, message = dns.reload_zone(zone_name)

    if not success:
        current_app.logger.error('Reload of %s failed: %s', zone_name, message)
        return jsonify({'error': 'Zone reload failed'}), 500

    audit_log('sync', 'dns_zone', zone_name, user=current_user)
    return jsonify({
        'success': True,
        'message': f'Zone {zone_name} synchronized'
    })


# ==================== RECORDS ====================

@zones_api.route('/<zone_name>/records', methods=['GET'])
@token_required
def list_records(current_user, zone_name):
    """List all records in a zone"""
    dns = DNSService()
    records = dns.get_zone_records(zone_name)

    return jsonify({
        'records': records,
        'total': len(records)
    })


@zones_api.route('/<zone_name>/records', methods=['POST'])
@token_required
@operator_required
def create_record(current_user, zone_name):
    """Add a new record to a zone"""
    data = _json_body()

    if not data:
        return jsonify({'error': 'No data provided'}), 400

    required_fields = ['name', 'type', 'value']
    for field in required_fields:
        if field not in data:
            return jsonify({'error': f'Missing required field: {field}'}), 400

    try:
        record_data = normalize_record(data)
    except ValidationError as exc:
        return jsonify({'error': str(exc)}), 400

    dns = DNSService()

    success, message = dns.add_record_from_data(zone_name, record_data)

    if not success:
        return _failure(message, zone_name)

    audit_log(
        'create',
        'dns_record',
        f"{zone_name}/{record_data['name']}",
        new_value=record_data,
        user=current_user
    )
    return jsonify({
        'success': True,
        'message': 'Record created successfully',
        'record': record_data
    }), 201


@zones_api.route('/<zone_name>/records/<record_name>/<record_type>', methods=['PUT'])
@token_required
@operator_required
def update_record(current_user, zone_name, record_name, record_type):
    """Update an existing record.

    Send `old_value` when several records share this name and type, so the
    one being edited is identified.
    """
    data = _json_body()

    if not data:
        return jsonify({'error': 'No data provided'}), 400

    if 'value' not in data:
        return jsonify({'error': 'Missing required field: value'}), 400

    try:
        record_name = normalize_record_name(record_name)
        record_type = normalize_record_type(record_type)
        merged = dict(data)
        merged.setdefault('name', record_name)
        merged.setdefault('type', record_type)
        record_data = normalize_record(merged)
    except ValidationError as exc:
        return jsonify({'error': str(exc)}), 400

    old_value = data.get('old_value')
    if old_value is not None and not isinstance(old_value, str):
        return jsonify({'error': 'old_value must be a string'}), 400

    dns = DNSService()

    success, message = dns.update_record(
        zone_name,
        record_name,
        record_type,
        dict(record_data, old_value=old_value)
    )

    if not success:
        return _failure(message, zone_name)

    audit_log(
        'update',
        'dns_record',
        f"{zone_name}/{record_name}",
        old_value={'name': record_name, 'type': record_type, 'value': old_value},
        new_value=record_data,
        user=current_user
    )
    return jsonify({
        'success': True,
        'message': 'Record updated successfully'
    })


@zones_api.route('/<zone_name>/records/<record_name>/<record_type>', methods=['DELETE'])
@token_required
@operator_required
def delete_record(current_user, zone_name, record_name, record_type):
    """Delete a record from a zone"""
    # Get value from query parameter to allow deleting specific record
    # when multiple records have same name and type
    value = request.args.get('value')

    try:
        record_name = normalize_record_name(record_name)
        record_type = normalize_record_type(record_type)
    except ValidationError as exc:
        return jsonify({'error': str(exc)}), 400

    dns = DNSService()
    success, message = dns.delete_record(zone_name, record_name, record_type, value)

    if not success:
        return _failure(message, zone_name)

    audit_log(
        'delete',
        'dns_record',
        f"{zone_name}/{record_name}",
        old_value={'name': record_name, 'type': record_type, 'value': value},
        user=current_user
    )
    return jsonify({
        'success': True,
        'message': 'Record deleted successfully'
    })
