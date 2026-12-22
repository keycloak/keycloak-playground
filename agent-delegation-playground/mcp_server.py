"""Report MCP Server: an MCP server that accepts only tokens issued for itself.

The same code runs twice:
* MCP Server A (port 10003), protected by Keycloak A, in the same trust domain as the agents.
* MCP Server B (port 10005), protected by Keycloak B, in another trust domain (TRUST_DOMAIN=b).

With DELEGATION=on, MCP Server A also requires that the call was delegated to the Server Agent
(`act`). MCP Server B does not: `act` does not cross the domain boundary.

It publishes RFC 9728 Protected Resource Metadata, so that a client can discover which
authorization server protects it, and answers calls without a valid token with 401 and a
`resource_metadata` link.
The MCP SDK does both; this file only supplies the token check (KeycloakTokenVerifier).
"""

import asyncio
import os
from typing import Any

import jwt
import uvicorn

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer

from common import (KEYCLOAK_A, KEYCLOAK_B, MCP_SERVER_A_URL, MCP_SERVER_B_URL, setup_logging,
                    verify_token)

TRUST_DOMAIN = os.getenv('TRUST_DOMAIN', 'a')
if TRUST_DOMAIN == 'b':
    ISSUER = KEYCLOAK_B
    RESOURCE_URL = MCP_SERVER_B_URL
    PORT = 10005
else:
    ISSUER = KEYCLOAK_A
    RESOURCE_URL = MCP_SERVER_A_URL
    PORT = 10003
# The actor that the token must name in `act`, or None if this server does not require one.
REQUIRED_ACTOR = None
if TRUST_DOMAIN == 'a' and os.getenv('DELEGATION', 'off').lower() == 'on':
    REQUIRED_ACTOR = 'server-agent'
NAME = f'MCP Server {TRUST_DOMAIN.upper()}'
log = setup_logging(f'mcp-server-{TRUST_DOMAIN}')


class KeycloakTokenVerifier:
    """Accept only tokens from this trust domain's Keycloak whose audience is this server's URL.

    The MCP SDK calls `verify_token` for every request; None means 401.
    """

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            # verify_token may fetch Keycloak's keys over HTTP, so run it off the event loop.
            claims = await asyncio.to_thread(verify_token, token, ISSUER, RESOURCE_URL)
        except jwt.PyJWTError as e:
            log.info('Rejected token: %s -> 401', e)
            return None
        if REQUIRED_ACTOR is not None:
            # The token is valid but lacks the required delegation, so 403 would be the usual
            # status. The MCP SDK's token verifier can only refuse a token, which gives 401.
            act = claims.get('act')
            if act is None or act.get('client_id') != REQUIRED_ACTOR:
                log.info('Rejected token: act=%s, not delegated to %s -> 401', act, REQUIRED_ACTOR)
                return None
        log.info('Accepted token: sub=%s azp=%s act=%s scope=%s', claims['sub'], claims.get('azp'),
                 claims.get('act'), claims.get('scope'))
        return AccessToken(token=token, client_id=claims.get('azp', ''),
                           scopes=claims.get('scope', '').split(), expires_at=claims.get('exp'),
                           resource=RESOURCE_URL, subject=claims['sub'], claims=claims)


mcp = MCPServer(
    name=NAME,
    instructions='Provides the quarterly report of the signed-in user.',
    token_verifier=KeycloakTokenVerifier(),
    auth=AuthSettings(issuer_url=ISSUER, resource_server_url=RESOURCE_URL,
                      required_scopes=['mcp-tools'], validate_token_resource=True),
)

REPORTS = {'alice': {'revenue': 1_250_000, 'expenses': 830_000}}


@mcp.tool()
def get_quarterly_report(quarter: str = '2026-Q3') -> dict[str, Any]:
    """Return the quarterly report of the user on whose behalf the caller acts."""
    # The claims of the token that KeycloakTokenVerifier accepted for this request.
    claims = get_access_token().claims
    user = claims.get('preferred_username', claims['sub'])
    revenue_and_expenses = REPORTS.get(user, {'revenue': 0, 'expenses': 0})
    report = dict(revenue_and_expenses)
    report['profit'] = report['revenue'] - report['expenses']
    caller = {}
    for claim in ('iss', 'sub', 'azp', 'act', 'aud', 'scope'):
        caller[claim] = claims.get(claim)
    return {
        'source': NAME,
        'quarter': quarter,
        'owner': user,
        'report': report,
        'caller_as_seen_by_mcp_server': caller,
    }


if __name__ == '__main__':
    log.info('%s at %s, protected by %s', NAME, RESOURCE_URL, ISSUER)
    app = mcp.streamable_http_app(streamable_http_path='/mcp', host='localhost')
    uvicorn.run(app, host='0.0.0.0', port=PORT)
