"""The Client Agent's OAuth Client ID Metadata Document (CIMD).

A CIMD client is not registered in Keycloak.
Its client_id is the URL of a JSON document that describes the client.
On an authorization request, Keycloak fetches the document, checks it against its client policy
and registers the client on the fly.
The client authenticates at the token endpoint with `private_key_jwt`; the public key is in the
document.
Keycloak caches the document for at least 5 minutes, so the key pair is kept in KEY_DIR
(a Docker volume).
"""

import hashlib
import json
import os
import time
import uuid
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from common import base64url_encode

KEY_DIR = Path(os.getenv('KEY_DIR', Path(__file__).resolve().parent / '.keys'))
CLIENT_ASSERTION_TYPE = 'urn:ietf:params:oauth:client-assertion-type:jwt-bearer'


class CimdClient:
    def __init__(self, base_url: str, client_name: str, redirect_uris: list[str], scope: str):
        self.client_id = f'{base_url}/client-metadata.json'
        self._key = _load_or_create_key(KEY_DIR / 'client-agent.pem')
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self._key.public_key()))
        # The key ID is the JWK thumbprint (RFC 7638): the SHA-256 of the required members, sorted.
        required_members = {'e': jwk['e'], 'kty': jwk['kty'], 'n': jwk['n']}
        canonical = json.dumps(required_members, separators=(',', ':'), sort_keys=True)
        self._kid = base64url_encode(hashlib.sha256(canonical.encode()).digest())
        public_jwk = dict(jwk)
        public_jwk.update({'kid': self._kid, 'use': 'sig', 'alg': 'RS256'})
        self.metadata = {
            'client_id': self.client_id,
            'client_name': client_name,
            'client_uri': base_url,
            'redirect_uris': redirect_uris,
            'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'],
            'token_endpoint_auth_method': 'private_key_jwt',
            'token_endpoint_auth_signing_alg': 'RS256',
            # The upper bound of the scopes the client may request.
            # The Agent Card decides what it actually requests.
            'scope': scope,
            'jwks': {'keys': [public_jwk]},
        }

    def token_auth(self, token_endpoint: str) -> dict[str, str]:
        """Form fields that authenticate this client at the token endpoint (a signed assertion)."""
        now = int(time.time())
        assertion_claims = {
            'iss': self.client_id,
            'sub': self.client_id,
            'aud': token_endpoint,
            'jti': str(uuid.uuid4()),
            'iat': now,
            'exp': now + 60,
        }
        assertion = jwt.encode(assertion_claims, self._key, algorithm='RS256',
                               headers={'kid': self._kid})
        return {
            'client_id': self.client_id,
            'client_assertion_type': CLIENT_ASSERTION_TYPE,
            'client_assertion': assertion,
        }


def _load_or_create_key(path: Path) -> rsa.RSAPrivateKey:
    if path.exists():
        return serialization.load_pem_private_key(path.read_bytes(), password=None)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.parent.mkdir(parents=True, exist_ok=True)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    path.write_bytes(pem)
    path.chmod(0o600)
    return key
