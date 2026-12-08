"""
Users API - User management endpoints
"""
from flask import Blueprint, request, jsonify, current_app
import re

from api.auth import token_required, admin_required, password_policy_error
from models import User, UserSecurity, db, audit_log

USERNAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._@-]{1,49}\Z')
EMAIL_RE = re.compile(r'^[^@\s]{1,64}@[A-Za-z0-9.-]{1,190}\Z')
VALID_ROLES = ('admin', 'operator', 'viewer')


def _other_active_admins(user):
    """Active administrators other than `user`."""
    return User.query.filter(
        User.role == 'admin', User.active == True, User.id != user.id  # noqa: E712
    ).count()

users_api = Blueprint('users_api', __name__, url_prefix='/api/users')


@users_api.route('', methods=['GET'])
@token_required
@admin_required
def list_users(current_user):
    """List all users"""
    users = User.get_all()
    users_list = [user.to_dict(include_email=True) for user in users]

    return jsonify({
        'users': users_list,
        'total': len(users_list)
    })


@users_api.route('/<int:user_id>', methods=['GET'])
@token_required
@admin_required
def get_user(current_user, user_id):
    """Get user by ID"""
    user = User.get_by_id(user_id)

    if not user:
        return jsonify({'error': 'User not found'}), 404

    return jsonify(user.to_dict(include_email=True))


@users_api.route('', methods=['POST'])
@token_required
@admin_required
def create_user(current_user):
    """Create a new user"""
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({'error': 'No data provided'}), 400

    required_fields = ['username', 'email', 'password', 'role']
    for field in required_fields:
        if field not in data:
            return jsonify({'error': f'Missing required field: {field}'}), 400

    username = data['username']
    email = data['email']

    if not isinstance(username, str) or not USERNAME_RE.match(username):
        return jsonify({'error': 'Invalid username'}), 400
    if not isinstance(email, str) or not EMAIL_RE.match(email):
        return jsonify({'error': 'Invalid email address'}), 400

    # Check for existing username
    if User.get_by_username(username):
        return jsonify({'error': 'Username already exists'}), 409

    # Check for existing email
    if User.get_by_email(email):
        return jsonify({'error': 'Email already exists'}), 409

    # Validate role
    if data['role'] not in VALID_ROLES:
        return jsonify({'error': f'Invalid role. Must be one of: {", ".join(VALID_ROLES)}'}), 400

    policy_error = password_policy_error(data['password'], username)
    if policy_error:
        return jsonify({'error': policy_error}), 400

    try:
        user = User.create(
            username=username,
            email=email,
            password=data['password'],
            role=data['role']
        )

        audit_log(
            'create',
            'user',
            username,
            new_value={'username': username, 'email': email, 'role': data['role']},
            user=current_user
        )

        return jsonify({
            'success': True,
            'message': 'User created successfully',
            'user': user.to_dict(include_email=True)
        }), 201

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Failed to create user: {e}")
        return jsonify({'error': 'Failed to create user'}), 500


@users_api.route('/<int:user_id>', methods=['PUT'])
@token_required
@admin_required
def update_user(current_user, user_id):
    """Update an existing user"""
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({'error': 'No data provided'}), 400

    user = User.get_by_id(user_id)

    if not user:
        return jsonify({'error': 'User not found'}), 404

    # Store old values for audit
    old_values = user.to_dict(include_email=True)

    if 'username' in data:
        if not isinstance(data['username'], str) or not USERNAME_RE.match(data['username']):
            return jsonify({'error': 'Invalid username'}), 400
        if data['username'] != user.username and User.get_by_username(data['username']):
            return jsonify({'error': 'Username already exists'}), 409

    if 'email' in data:
        if not isinstance(data['email'], str) or not EMAIL_RE.match(data['email']):
            return jsonify({'error': 'Invalid email address'}), 400
        if data['email'] != user.email and User.get_by_email(data['email']):
            return jsonify({'error': 'Email already exists'}), 409

    if 'role' in data and data['role'] not in VALID_ROLES:
        return jsonify({'error': f'Invalid role. Must be one of: {", ".join(VALID_ROLES)}'}), 400

    if 'active' in data and not isinstance(data['active'], bool):
        return jsonify({'error': 'active must be true or false'}), 400

    new_password = data.get('password') or None
    if new_password is not None:
        policy_error = password_policy_error(new_password, data.get('username', user.username))
        if policy_error:
            return jsonify({'error': policy_error}), 400

    # The install must always keep one administrator who can log in.
    loses_admin = (
        user.role == 'admin' and user.active
        and (data.get('role', 'admin') != 'admin' or data.get('active', True) is False)
    )
    if loses_admin and _other_active_admins(user) == 0:
        return jsonify({'error': 'Cannot remove the last active administrator'}), 400

    try:
        user.update(**data)

        password_reset = new_password is not None
        if password_reset and user.id != current_user.id:
            # A password set by someone else is temporary by definition.
            user.must_change_password = True
            db.session.commit()

        # Old tokens must not outlive a changed password, role or status.
        if (password_reset
                or user.role != old_values['role']
                or user.active != old_values['active']
                or user.username != old_values['username']):
            UserSecurity.revoke_all_tokens(user.id)

        new_values = user.to_dict(include_email=True)
        new_values['password_reset'] = password_reset

        audit_log(
            'password_reset' if password_reset else 'update',
            'user',
            user.username,
            old_value=old_values,
            new_value=new_values,
            user=current_user
        )

        return jsonify({
            'success': True,
            'message': 'User updated successfully',
            'user': user.to_dict(include_email=True)
        })

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Failed to update user: {e}")
        return jsonify({'error': 'Failed to update user'}), 500


@users_api.route('/<int:user_id>', methods=['DELETE'])
@token_required
@admin_required
def delete_user(current_user, user_id):
    """Delete a user permanently"""
    # Prevent self-deletion
    if current_user.id == user_id:
        return jsonify({'error': 'Cannot delete your own account'}), 400

    user = User.get_by_id(user_id)

    if not user:
        return jsonify({'error': 'User not found'}), 404

    # Never by name: the account can be renamed. What matters is that an
    # administrator who can log in is left.
    if user.role == 'admin' and user.active and _other_active_admins(user) == 0:
        return jsonify({'error': 'Cannot delete the last active administrator'}), 400

    username = user.username
    user_data = user.to_dict(include_email=True)

    try:
        # Hard delete - remove from database permanently
        db.session.delete(user)
        db.session.commit()

        audit_log(
            'delete',
            'user',
            username,
            old_value=user_data,
            new_value=None,
            user=current_user
        )

        return jsonify({
            'success': True,
            'message': 'User deleted permanently'
        })

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Failed to delete user: {e}")
        return jsonify({'error': 'Failed to delete user'}), 500


@users_api.route('/<int:user_id>/activate', methods=['POST'])
@token_required
@admin_required
def activate_user(current_user, user_id):
    """Reactivate a deleted user"""
    user = User.get_by_id(user_id)

    if not user:
        return jsonify({'error': 'User not found'}), 404

    if user.active:
        return jsonify({'error': 'User is already active'}), 400

    try:
        user.active = True
        db.session.commit()

        audit_log(
            'activate',
            'user',
            user.username,
            old_value={'active': False},
            new_value={'active': True},
            user=current_user
        )

        return jsonify({
            'success': True,
            'message': 'User activated successfully'
        })

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Failed to activate user: {e}")
        return jsonify({'error': 'Failed to activate user'}), 500
