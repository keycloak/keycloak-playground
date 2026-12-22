"""Settings and small helpers shared by all components.

All components share one network namespace (see docker-compose.yml), so every URL below is the same
for the components, for Keycloak and for your browser.
"""

import base64
import json
import logging

import httpx
import jwt
from starlette.authentication import BaseUser
from starlette.requests import Request
from starlette.responses import JSONResponse

from a2a.client import ClientCallContext
from a2a.client.auth.credentials import CredentialService

KEYCLOAK_A = 'http://localhost:18080/realms/a2a'      # trust domain A
KEYCLOAK_B = 'http://localhost:18081/realms/reports'  # trust domain B
SERVER_AGENT_URL = 'http://localhost:10001'
CLIENT_AGENT_URL = 'http://localhost:10002'
MCP_SERVER_A_URL = 'http://localhost:10003/mcp'
MCP_SERVER_B_URL = 'http://localhost:10005/mcp'
ANALYST_AGENT_URL = 'http://localhost:10006'

# The Server Agent's client registrations: a confidential client at Keycloak A and at Keycloak B.
# These are demo secrets.
SERVER_AGENT_SECRET_A = 'server-agent-secret'
SERVER_AGENT_SECRET_B = 'server-agent-reports-secret'

TOKEN_EXCHANGE = 'urn:ietf:params:oauth:grant-type:token-exchange'
JWT_BEARER = 'urn:ietf:params:oauth:grant-type:jwt-bearer'
ACCESS_TOKEN_TYPE = 'urn:ietf:params:oauth:token-type:access_token'
A2A_RPC_PATH = '/a2a/v1'


def setup_logging(name: str) -> logging.Logger:
    logging.basicConfig(level=logging.INFO, format=f'%(asctime)s [{name}] %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)
    return logging.getLogger(name)


def base64url_encode(data: bytes) -> str:
    """Encode as base64url without '=' padding, as used in JWTs and PKCE."""
    return base64.urlsafe_b64encode(data).decode().rstrip('=')


def base64url_decode(text: str) -> bytes:
    """Decode base64url without padding, as used in JWTs.

    Python's decoder needs the input length to be a multiple of 4, so add the missing '=' first.
    """
    missing_padding = (4 - len(text) % 4) % 4
    return base64.urlsafe_b64decode(text + '=' * missing_padding)


def claims_of(token: str) -> dict:
    """The decoded payload of a JWT, for display only.

    Receivers verify the signature with `verify_token`.
    """
    payload = token.split('.')[1]
    return json.loads(base64url_decode(payload))


_jwks_clients: dict[str, jwt.PyJWKClient] = {}


def verify_token(token: str, issuer: str, audience: str) -> dict:
    """Verify signature, issuer, audience and expiry of a Keycloak access token.

    Raises jwt.PyJWTError if the token is not valid.
    """
    if issuer not in _jwks_clients:
        _jwks_clients[issuer] = jwt.PyJWKClient(f'{issuer}/protocol/openid-connect/certs')
    signing_key = _jwks_clients[issuer].get_signing_key_from_jwt(token).key
    return jwt.decode(token, signing_key, algorithms=['RS256'], audience=audience, issuer=issuer,
                      options={'require': ['exp', 'iat', 'iss', 'aud', 'sub']})


# Form fields that hold a token, a code or a client assertion. They are shortened for display.
_LONG_FORM_FIELDS = ['subject_token', 'actor_token', 'assertion', 'client_assertion', 'code',
                     'code_verifier']


def describe_token_request(token_endpoint: str, form: dict, client_id: str | None = None) -> dict:
    """What a component sent to a token endpoint, for display.

    Tokens are shortened. A client secret (HTTP Basic authentication) is replaced by `****`.
    """
    shown_form = {}
    for name, value in form.items():
        if name in _LONG_FORM_FIELDS and len(value) > 24:
            shown_form[name] = value[:20] + '...'
        else:
            shown_form[name] = value
    description = {'method': 'POST', 'url': token_endpoint, 'form': shown_form}
    if client_id is not None:
        description['basic_auth'] = f'{client_id}:****'
    return description


class TokenRequestError(Exception):
    pass


class IssuedToken:
    """An access token from a token endpoint, and the request that got it (for display)."""

    def __init__(self, access_token: str, request: dict):
        self.access_token = access_token
        self.request = request


async def token_request(http: httpx.AsyncClient, token_endpoint: str, form: dict,
                        client_id: str, client_secret: str) -> IssuedToken:
    """POST a form to a token endpoint as a confidential client (HTTP Basic authentication).

    Raises TokenRequestError with Keycloak's error message if no token is issued.
    """
    r = await http.post(token_endpoint, data=form, auth=(client_id, client_secret))
    if r.status_code != 200:
        grant_name = form['grant_type'].split(':')[-1]
        raise TokenRequestError(
            f'{grant_name} at {token_endpoint} failed: HTTP {r.status_code} {r.text}')
    access_token = r.json()['access_token']
    return IssuedToken(access_token, describe_token_request(token_endpoint, form, client_id))


def as_list(aud) -> list:
    """The `aud` claim is either one string or a list of strings; always return a list."""
    if aud is None:
        return []
    if isinstance(aud, str):
        return [aud]
    return list(aud)


def bearer_token(request: Request) -> str:
    """The token from an `Authorization: Bearer <token>` header, or '' if there is none."""
    header = request.headers.get('authorization', '')
    if header.lower().startswith('bearer '):
        return header[len('bearer '):].strip()
    return ''


def auth_error_response(status: int, error: str, reason: str,
                        required_scopes: list[str]) -> JSONResponse:
    """A rejected A2A call: HTTP 401 or 403, a WWW-Authenticate challenge and a JSON-RPC error."""
    scopes = ' '.join(required_scopes)
    challenge = f'Bearer error="{error}", scope="{scopes}"'
    message = f'{error}: {reason}'
    body = {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32001, 'message': message}}
    return JSONResponse(body, status_code=status, headers={'WWW-Authenticate': challenge})


class TokenUser(BaseUser):
    """The caller of an A2A endpoint, as proven by its verified access token."""

    def __init__(self, claims: dict, token: str):
        self.claims = claims
        self.token = token

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def display_name(self) -> str:
        if self.claims.get('preferred_username'):
            return self.claims['preferred_username']
        return self.claims['sub']


class BearerToken(CredentialService):
    """Gives the A2A client SDK one fixed access token to send."""

    def __init__(self, token: str):
        self.token = token

    async def get_credentials(self, security_scheme_name: str,
                              context: ClientCallContext | None) -> str:
        return self.token
