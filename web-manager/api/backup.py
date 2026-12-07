"""
Backup API - Backup management endpoints
"""
from flask import Blueprint, request, jsonify, current_app, send_file
from api.auth import token_required, admin_required, operator_required
from models import audit_log
from services.slave_notifier import notify_zone_added
from services.validation import is_valid_zone_file, is_valid_zone_name, named_conf_lock
import os
import re
import tarfile
import tempfile
from datetime import datetime

backup_api = Blueprint('backup_api', __name__, url_prefix='/api/backup')

# Only files this API created are listed, served, restored or deleted. The name
# arrives in the URL and is joined onto the backup directory.
# Zone files are text; anything bigger in an archive is not one of ours.
MAX_RESTORE_MEMBER_BYTES = 16 * 1024 * 1024

BACKUP_NAME_RE = re.compile(r'^dns-backup-\d{8}_\d{6}(?:-pre-restore)?\.tar\.gz\Z')


def _backup_file(filename):
    """Absolute path of an existing backup, or None."""
    if not isinstance(filename, str) or not BACKUP_NAME_RE.match(filename):
        return None
    backup_path = current_app.config.get('BACKUP_PATH', '/backup')
    path = os.path.join(backup_path, filename)
    return path if os.path.isfile(path) and not os.path.islink(path) else None


def _write_backup(backup_file):
    zones_path = current_app.config.get('ZONES_PATH', '/etc/bind/zones')
    named_conf = current_app.config.get('NAMED_CONF_LOCAL', '/etc/bind/named.conf.local')
    with tarfile.open(backup_file, 'w:gz') as tar:
        if os.path.exists(zones_path):
            tar.add(zones_path, arcname='zones')
        if os.path.exists(named_conf):
            tar.add(named_conf, arcname='named.conf.local')
    os.chmod(backup_file, 0o600)


@backup_api.route('/settings', methods=['GET'])
@token_required
@operator_required
def get_settings(current_user):
    """Get backup settings"""
    backup_path = current_app.config.get('BACKUP_PATH', '/backup')

    # TODO: Load from database in Phase 3
    settings = {
        'enabled': False,
        'frequency': 'daily',
        'time': '02:00',
        'retention': {
            'daily': current_app.config.get('BACKUP_RETENTION_DAILY', 7),
            'weekly': current_app.config.get('BACKUP_RETENTION_WEEKLY', 4),
            'monthly': current_app.config.get('BACKUP_RETENTION_MONTHLY', 12)
        },
        'destination': 'local',
        'path': backup_path
    }

    return jsonify(settings)


@backup_api.route('/settings', methods=['PUT'])
@token_required
@admin_required
def update_settings(current_user):
    """Update backup settings"""
    data = request.get_json()

    if not data:
        return jsonify({'error': 'No data provided'}), 400

    # TODO: Save to database in Phase 3
    return jsonify({
        'success': True,
        'message': 'Settings updated successfully'
    })


@backup_api.route('/list', methods=['GET'])
@token_required
@operator_required
def list_backups(current_user):
    """List all available backups"""
    backup_path = current_app.config.get('BACKUP_PATH', '/backup')
    backups = []

    if os.path.exists(backup_path):
        for filename in sorted(os.listdir(backup_path), reverse=True):
            if BACKUP_NAME_RE.match(filename):
                filepath = os.path.join(backup_path, filename)
                stat = os.stat(filepath)
                backups.append({
                    'filename': filename,
                    'size': stat.st_size,
                    'size_formatted': f"{stat.st_size / 1024:.1f} KB",
                    'created': datetime.fromtimestamp(stat.st_mtime).isoformat()
                })

    return jsonify({
        'backups': backups[:50],  # Limit to last 50
        'total': len(backups)
    })


@backup_api.route('/run', methods=['POST'])
@token_required
@operator_required
def run_backup(current_user):
    """Execute backup now"""
    backup_path = current_app.config.get('BACKUP_PATH', '/backup')

    # Ensure backup directory exists
    os.makedirs(backup_path, exist_ok=True)

    # Create backup filename
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    backup_file = os.path.join(backup_path, f'dns-backup-{timestamp}.tar.gz')

    try:
        _write_backup(backup_file)
        stat = os.stat(backup_file)

        audit_log('backup_created', 'backup', os.path.basename(backup_file), user=current_user)

        return jsonify({
            'success': True,
            'message': 'Backup created successfully',
            'backup': {
                'filename': os.path.basename(backup_file),
                'size': stat.st_size,
                'size_formatted': f"{stat.st_size / 1024:.1f} KB",
                'created': datetime.now().isoformat()
            }
        })

    except Exception as e:
        current_app.logger.error(f"Backup failed: {e}")
        return jsonify({'error': 'Backup failed'}), 500


@backup_api.route('/<filename>/restore', methods=['POST'])
@token_required
@admin_required
def restore_backup(current_user, filename):
    """Restore zone files from a backup.

    Only regular files named like a zone file, directly under zones/ in the
    archive, are restored; each is checked with named-checkzone first. Members
    are read one by one rather than extracted, so a crafted archive cannot
    write outside the zones directory through "../" paths or symlinks. The
    current state is snapshotted before anything is overwritten.
    """
    backup_path = current_app.config.get('BACKUP_PATH', '/backup')
    zones_path = current_app.config.get('ZONES_PATH', '/etc/bind/zones')
    named_conf = current_app.config.get('NAMED_CONF_LOCAL', '/etc/bind/named.conf.local')

    backup_file = _backup_file(filename)
    if not backup_file:
        return jsonify({'error': 'Backup file not found'}), 404

    from services.dns_service import DNSService
    dns = DNSService()

    restored, skipped, redeclared = [], [], []

    try:
        with named_conf_lock(named_conf):
            snapshot = os.path.join(
                backup_path,
                'dns-backup-%s-pre-restore.tar.gz' % datetime.now().strftime('%Y%m%d_%H%M%S')
            )
            _write_backup(snapshot)

            zone_files, archived_conf = [], ''
            with tarfile.open(backup_file, 'r:gz') as tar:
                for member in tar:
                    if not member.isreg() or member.size > MAX_RESTORE_MEMBER_BYTES:
                        continue
                    if member.name == 'named.conf.local':
                        archived_conf = tar.extractfile(member).read().decode('utf-8', errors='replace')
                        continue
                    directory, _, basename = member.name.rpartition('/')
                    if directory != 'zones':
                        continue
                    if not is_valid_zone_file(basename):
                        skipped.append(basename)
                        continue
                    content = tar.extractfile(member).read().decode('utf-8', errors='replace')
                    zone_files.append((basename, content))

            declared_now = {name.lower() for name in dns.get_zones()}
            declared_in_backup = {
                name.lower() for name, _ in DNSService.declared_master_zones(archived_conf)
            }

            for basename, content in zone_files:
                zone_name = basename[len('db.'):]
                valid, message = dns.validate_zone(zone_name, content)
                if not valid:
                    current_app.logger.warning(
                        f"Restore: {basename} failed validation and was skipped: {message}"
                    )
                    skipped.append(basename)
                    continue

                if zone_name.lower() in declared_now:
                    fd, temp_path = tempfile.mkstemp(prefix='.restore-', dir=zones_path)
                    with os.fdopen(fd, 'w') as handle:
                        handle.write(content)
                    os.chmod(temp_path, 0o644)
                    os.replace(temp_path, os.path.join(zones_path, basename))
                    restored.append(basename)
                elif zone_name.lower() in declared_in_backup and is_valid_zone_name(zone_name):
                    # A zone deleted since the backup: declare it again, so the
                    # restore brings it back instead of leaving a file BIND
                    # never reads.
                    ok, message = dns._install_zone(zone_name, content)
                    if ok:
                        restored.append(basename)
                        redeclared.append(zone_name)
                    else:
                        current_app.logger.warning(f"Restore: could not re-declare {zone_name}: {message}")
                        skipped.append(basename)
                else:
                    # Not a zone of this server (a stray copy in the zones
                    # directory, for instance): nothing to restore it into.
                    skipped.append(basename)

        success, message = dns.reload_all()

        audit_log(
            'backup_restored',
            'backup',
            filename,
            new_value={'restored': restored, 'redeclared': redeclared, 'skipped': skipped,
                       'snapshot': os.path.basename(snapshot)},
            user=current_user
        )

        if not success:
            current_app.logger.error(f"Reload after restore failed: {message}")
            return jsonify({'error': 'Backup restored but BIND reload failed'}), 500

        if not restored:
            # Nothing in the archive passed validation: say so, rather than
            # report a restore that did not happen.
            return jsonify({
                'error': 'No valid zone files found in the backup; nothing was restored',
                'skipped': skipped,
            }), 400

        for zone_name in redeclared:
            notify_zone_added(zone_name)

        return jsonify({
            'success': True,
            'message': f'Backup {filename} restored successfully',
            'restored': restored,
            'redeclared': redeclared,
            'skipped': skipped,
            'snapshot': os.path.basename(snapshot)
        })

    except Exception as e:
        current_app.logger.error(f"Restore of {filename} failed: {e}")
        return jsonify({'error': 'Restore failed'}), 500


@backup_api.route('/<filename>/download', methods=['GET'])
@token_required
@operator_required
def download_backup(current_user, filename):
    """Download a backup file"""
    backup_file = _backup_file(filename)
    if not backup_file:
        return jsonify({'error': 'Backup file not found'}), 404

    audit_log('backup_downloaded', 'backup', filename, user=current_user)

    return send_file(
        backup_file,
        as_attachment=True,
        download_name=filename
    )


@backup_api.route('/<filename>', methods=['DELETE'])
@token_required
@admin_required
def delete_backup(current_user, filename):
    """Delete a backup file"""
    backup_file = _backup_file(filename)
    if not backup_file:
        return jsonify({'error': 'Backup file not found'}), 404

    try:
        os.remove(backup_file)
        audit_log('backup_deleted', 'backup', filename, user=current_user)
        return jsonify({
            'success': True,
            'message': f'Backup {filename} deleted'
        })
    except Exception as e:
        current_app.logger.error(f"Deleting backup {filename} failed: {e}")
        return jsonify({'error': 'Could not delete the backup'}), 500
