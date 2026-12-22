"""The Server Agent's MCP client: how it gets a separate token for each MCP server.

1. Discovery (MCP authorization spec): an unauthenticated call returns 401 with a
   `resource_metadata` URL. The RFC 9728 Protected Resource Metadata names the authorization
   server, whose RFC 8414 metadata has the token endpoint.
2. Token acquisition. The token the Server Agent received (hop 1) is never forwarded.
   * Same trust domain (Keycloak A): standard token exchange (RFC 8693) for a token whose
     audience is the MCP server.
   * Trusted foreign domain (Keycloak B): identity chaining. Token exchange at Keycloak A for a
     JWT authorization grant whose audience is Keycloak B, then the JWT authorization grant
     (RFC 7523, jwt-bearer) at Keycloak B with an RFC 8707 resource indicator.
   With delegation on, every token exchange also sends the Server Agent's own token as
   `actor_token`.
3. The MCP tool call with the new token.
"""

import re
from typing import Any

import httpx
import httpx2  # the HTTP library of the MCP SDK; the SDK takes a preconfigured httpx2 client

from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from common import (ACCESS_TOKEN_TYPE, JWT_BEARER, KEYCLOAK_A, KEYCLOAK_B, SERVER_AGENT_SECRET_A,
                    SERVER_AGENT_SECRET_B, TOKEN_EXCHANGE, IssuedToken, claims_of, token_request)

# The Server Agent's confidential client at Keycloak A.
HOME_CLIENT_ID = 'server-agent'
HOME_CLIENT_SECRET = SERVER_AGENT_SECRET_A
HOME_TOKEN_ENDPOINT = f'{KEYCLOAK_A}/protocol/openid-connect/token'

# Foreign authorization servers this agent may reach with identity chaining.
# The allow-list matters: the protected resource metadata is untrusted input, so without it any MCP
# server could make the agent ask for a grant for any authorization server.
TRUSTED_DOMAINS = {
    KEYCLOAK_B: {
        'home_scope': 'access-domain-b',
        'client_id': 'server-agent',
        'client_secret': SERVER_AGENT_SECRET_B,
    },
}


class McpAccessError(Exception):
    pass


async def discover(http: httpx.AsyncClient, mcp_url: str) -> dict:
    """Find the MCP server's resource URL, authorization server, token endpoint and scopes."""
    probe = await http.post(mcp_url, json={'jsonrpc': '2.0', 'id': 0, 'method': 'ping'},
                            headers={'Accept': 'application/json, text/event-stream'})
    challenge = probe.headers.get('www-authenticate', '')
    match = re.search(r'resource_metadata="([^"]+)"', challenge)
    if probe.status_code != 401 or not match:
        raise McpAccessError(f'{mcp_url} did not answer 401 with a resource_metadata link')
    metadata_url = match.group(1)

    resource_metadata = (await http.get(metadata_url)).json()
    resource = resource_metadata.get('resource')
    if resource != mcp_url:
        raise McpAccessError(f'Protected resource metadata names {resource!r}, not {mcp_url!r}')
    issuer = resource_metadata['authorization_servers'][0]

    issuer_metadata = (await http.get(f'{issuer}/.well-known/oauth-authorization-server')).json()
    if issuer_metadata.get('issuer') != issuer:
        raise McpAccessError(f'Authorization server metadata of {issuer} has the wrong issuer')

    scopes = resource_metadata.get('scopes_supported', [])
    return {
        'resource': resource,
        'scope': ' '.join(scopes),
        'authorization_server': issuer,
        'token_endpoint': issuer_metadata['token_endpoint'],
    }


async def exchange_at_home(http: httpx.AsyncClient, subject_token: str, audience: str, scope: str,
                           actor_token: str | None, resource: str | None = None) -> IssuedToken:
    """Token exchange (RFC 8693) at Keycloak A, as the confidential client `server-agent`."""
    form = {
        'grant_type': TOKEN_EXCHANGE,
        'subject_token': subject_token,
        'subject_token_type': ACCESS_TOKEN_TYPE,
        'requested_token_type': ACCESS_TOKEN_TYPE,
        'audience': audience,
        'scope': scope,
    }
    if resource is not None:
        # Keycloak 26.8 ignores `resource` in token exchange; `audience` decides.
        form['resource'] = resource
    if actor_token is not None:
        form['actor_token'] = actor_token
        form['actor_token_type'] = ACCESS_TOKEN_TYPE
    return await token_request(http, HOME_TOKEN_ENDPOINT, form, HOME_CLIENT_ID, HOME_CLIENT_SECRET)


async def get_actor_token(http: httpx.AsyncClient) -> IssuedToken:
    """The Server Agent's own service account token, sent as `actor_token` when delegation is on."""
    form = {'grant_type': 'client_credentials'}
    return await token_request(http, HOME_TOKEN_ENDPOINT, form, HOME_CLIENT_ID, HOME_CLIENT_SECRET)


async def get_mcp_token(http: httpx.AsyncClient, mcp_url: str, subject_token: str,
                        actor_token: str | None) -> dict:
    """Get a token for `mcp_url`. Returns the token and, for display, how it was obtained."""
    discovered = await discover(http, mcp_url)
    issuer = discovered['authorization_server']

    if issuer == KEYCLOAK_A:
        issued = await exchange_at_home(http, subject_token, discovered['resource'],
                                        discovered['scope'], actor_token,
                                        resource=discovered['resource'])
        return {
            'method': 'token exchange at Keycloak A',
            'discovery': discovered,
            'token': issued.access_token,
            'token_request': issued.request,
        }

    domain = TRUSTED_DOMAINS.get(issuer)
    if domain is None:
        raise McpAccessError(f'{mcp_url} is protected by {issuer}, which is not trusted')
    # Identity chaining, step 1: a JWT authorization grant from Keycloak A.
    # Its only audience is Keycloak B.
    grant = await exchange_at_home(http, subject_token, issuer, domain['home_scope'], actor_token)
    # Step 2: present the grant to Keycloak B (RFC 7523) and bind the token to the MCP server
    # with a resource indicator (RFC 8707).
    form = {
        'grant_type': JWT_BEARER,
        'assertion': grant.access_token,
        'scope': discovered['scope'],
        'resource': discovered['resource'],
    }
    issued = await token_request(http, discovered['token_endpoint'], form,
                                 domain['client_id'], domain['client_secret'])
    return {
        'method': 'identity chaining (token exchange at Keycloak A + JWT authorization grant at '
                  'Keycloak B)',
        'discovery': discovered,
        'token': issued.access_token,
        'token_request': issued.request,
        'grant_claims': claims_of(grant.access_token),
        'grant_request': grant.request,
    }


async def call_tool(mcp_url: str, subject_token: str, actor_token: str | None, tool: str,
                    arguments: dict) -> dict[str, Any]:
    """Get a token for the MCP server and call one of its tools.

    Only decoded claims and the shortened token requests leave this function, never a token.
    """
    async with httpx.AsyncClient(timeout=30) as http:
        access = await get_mcp_token(http, mcp_url, subject_token, actor_token)

    # The MCP SDK's default timeouts: 30 seconds, and 300 seconds to read a response stream.
    timeout = httpx2.Timeout(30, read=300)
    mcp_token = access['token']
    headers = {'Authorization': f'Bearer {mcp_token}'}
    async with httpx2.AsyncClient(headers=headers, timeout=timeout) as mcp_http:
        async with Client(streamable_http_client(mcp_url, http_client=mcp_http)) as client:
            result = await client.call_tool(tool, arguments)
    if result.is_error:
        raise McpAccessError(f'MCP tool error: {result.content}')

    return {
        'mcp_server': mcp_url,
        'method': access['method'],
        'authorization_server': access['discovery']['authorization_server'],
        'token_claims': claims_of(access['token']),
        'token_request': access['token_request'],
        'grant_claims': access.get('grant_claims'),
        'grant_request': access.get('grant_request'),
        'tool_result': result.structured_content,
    }
