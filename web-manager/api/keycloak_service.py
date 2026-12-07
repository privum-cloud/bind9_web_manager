"""
DNS Web Manager - Keycloak SSO Service
JWT validation and user provisioning for Keycloak integration
"""
import json

import jwt
import requests
from jwt.algorithms import RSAAlgorithm
from cachetools import TTLCache
from flask import current_app

# Cache JWKS keys for 1 hour
_jwks_cache = TTLCache(maxsize=10, ttl=3600)


class KeycloakService:
    """Service class for Keycloak SSO operations"""

    @staticmethod
    def get_jwks():
        """Fetch and cache Keycloak JWKS public keys"""
        jwks_url = current_app.config['KEYCLOAK_JWKS_URL']

        if jwks_url in _jwks_cache:
            return _jwks_cache[jwks_url]

        try:
            # The signing keys are trusted as-is, so the channel they arrive
            # on must be authenticated. KEYCLOAK_VERIFY_SSL=false is for a
            # lab with a self-signed certificate only.
            verify_ssl = current_app.config.get('KEYCLOAK_VERIFY_SSL', True)
            response = requests.get(jwks_url, timeout=10, verify=verify_ssl)
            response.raise_for_status()
            jwks = response.json()
            _jwks_cache[jwks_url] = jwks
            return jwks
        except requests.RequestException as e:
            raise ValueError(f"Failed to fetch JWKS from Keycloak: {str(e)}")

    @staticmethod
    def get_public_key(token):
        """Get the RSA public key that matches the token's kid"""
        jwks = KeycloakService.get_jwks()
        kid = jwt.get_unverified_header(token).get('kid')

        for key in jwks.get('keys', []):
            if kid and key.get('kid') == kid and key.get('kty') == 'RSA':
                return RSAAlgorithm.from_jwk(json.dumps(key))

        raise jwt.InvalidTokenError("Unable to find matching key in JWKS")

    @staticmethod
    def validate_token(token):
        """Validate Keycloak JWT token and extract claims"""
        try:
            public_key = KeycloakService.get_public_key(token)

            # Build issuer URL
            server_url = current_app.config['KEYCLOAK_SERVER_URL']
            realm = current_app.config['KEYCLOAK_REALM']
            issuer = f"{server_url}/realms/{realm}"

            # RS256 only, whatever the header says.
            payload = jwt.decode(
                token,
                public_key,
                algorithms=['RS256'],
                issuer=issuer,
                options={'require': ['exp', 'iat', 'sub', 'iss'], 'verify_aud': False},
            )

            # The token must have been issued to this client: either it names
            # the client in "aud" (Keycloak's audience mapper), or the client
            # is its authorised party ("azp", which Keycloak always sets on
            # access tokens). A token minted for another client of the same
            # realm has neither.
            client_id = current_app.config['KEYCLOAK_CLIENT_ID']
            audience = payload.get('aud')
            audiences = audience if isinstance(audience, list) else [audience]
            if client_id not in audiences and payload.get('azp') != client_id:
                raise jwt.InvalidAudienceError('Token was not issued to this client')

            return payload
        except jwt.PyJWTError as e:
            raise ValueError(f"Invalid Keycloak token: {str(e)}")

    @staticmethod
    def map_groups_to_role(groups):
        """Map Keycloak groups to application role

        Priority order: admin > operator > viewer
        """
        if not groups:
            return 'viewer'

        group_mapping = current_app.config.get('KEYCLOAK_GROUP_MAPPING', {})

        # A group matches a mapping key by its full path, with or without the
        # leading slash Keycloak adds when "full group path" is on. Matching on
        # the last path segment alone let anyone able to create a subgroup
        # called "dns-admin" anywhere in the realm become an administrator; to
        # map a nested group, put its full path ("/infra/dns-admin") in
        # KEYCLOAK_GROUP_MAPPING.
        normalized_groups = []
        for group in groups:
            if not isinstance(group, str):
                continue
            normalized_groups.append(group)
            if group.startswith('/') and group.count('/') == 1:
                normalized_groups.append(group[1:])
        group_mapping = dict(group_mapping)
        for key, value in list(group_mapping.items()):
            if not key.startswith('/'):
                group_mapping.setdefault('/' + key, value)

        # Check for admin first (highest priority)
        for group_name in normalized_groups:
            if group_name in group_mapping and group_mapping[group_name] == 'admin':
                return 'admin'

        # Check for operator
        for group_name in normalized_groups:
            if group_name in group_mapping and group_mapping[group_name] == 'operator':
                return 'operator'

        # Check for viewer
        for group_name in normalized_groups:
            if group_name in group_mapping and group_mapping[group_name] == 'viewer':
                return 'viewer'

        # Default role if no matching group
        return 'viewer'

    @staticmethod
    def extract_user_info(payload):
        """Extract user information from Keycloak token payload"""
        return {
            'keycloak_id': payload.get('sub'),
            'username': payload.get('preferred_username'),
            'email': payload.get('email'),
            'groups': payload.get('groups', []),
            'first_name': payload.get('given_name', ''),
            'last_name': payload.get('family_name', ''),
            'email_verified': payload.get('email_verified') is True
        }

    @staticmethod
    def clear_jwks_cache():
        """Clear the JWKS cache (useful for key rotation)"""
        _jwks_cache.clear()

    @staticmethod
    def exchange_code_for_token(code, redirect_uri):
        """Exchange authorization code for access token

        Args:
            code: Authorization code from Keycloak redirect
            redirect_uri: The redirect URI used in the original auth request

        Returns:
            dict with access_token, refresh_token, etc.
        """
        server_url = current_app.config['KEYCLOAK_SERVER_URL']
        realm = current_app.config['KEYCLOAK_REALM']
        client_id = current_app.config['KEYCLOAK_CLIENT_ID']

        token_url = f"{server_url}/realms/{realm}/protocol/openid-connect/token"

        try:
            verify_ssl = current_app.config.get('KEYCLOAK_VERIFY_SSL', True)

            response = requests.post(
                token_url,
                data={
                    'grant_type': 'authorization_code',
                    'client_id': client_id,
                    'code': code,
                    'redirect_uri': redirect_uri
                },
                headers={
                    'Content-Type': 'application/x-www-form-urlencoded'
                },
                timeout=10,
                verify=verify_ssl
            )

            if response.status_code != 200:
                raise ValueError(f"Token exchange failed with HTTP {response.status_code}")

            return response.json()
        except requests.RequestException as e:
            raise ValueError(f"Failed to exchange code for token: {str(e)}")
