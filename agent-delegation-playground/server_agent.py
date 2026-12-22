"""Server Agent: an A2A server that is also an MCP client.

It accepts a task from the Client Agent (hop 1) only with a token whose audience is `server-agent`,
that has the scope `a2a-delegate` and that delegates the task `process-task`.
To do the work it
* calls the tool `get_quarterly_report` on MCP Server A (hop 2, same trust domain, token exchange),
* calls the same tool on MCP Server B (hop 2 across trust domains, identity chaining), and
* hands the analysis to the Analyst Agent (hop 3, token exchange + A2A).
Each call uses a new token for exactly that recipient.
The reply lists the decoded claims of every token, so that you can follow the chain; a real agent
would not return them.

DELEGATION=on turns on token exchange delegation: the Agent Card asks for
`delegation:client:server-agent`, so the hop-1 token carries `may_act`, and the Server Agent sends
its own token as `actor_token`, so the new tokens carry `act`.
"""

import json
import os

import httpx
import jwt
import uvicorn
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from a2a.client import (A2ACardResolver, AuthInterceptor, ClientCallContext, ClientConfig,
                        ClientFactory)
from a2a.helpers.proto_helpers import (get_text_parts, new_data_part, new_message, new_task,
                                       new_text_part)
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue_v2 import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import (DefaultServerCallContextBuilder, create_agent_card_routes,
                               create_jsonrpc_routes)
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types.a2a_pb2 import (AgentCapabilities, AgentCard, AgentInterface, AgentSkill,
                               AuthorizationCodeOAuthFlow, OAuth2SecurityScheme, OAuthFlows, Role,
                               SecurityRequirement, SecurityScheme, SendMessageRequest, StringList,
                               TaskState)
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH, PROTOCOL_VERSION_1_0

import mcp_client
from common import (A2A_RPC_PATH, ANALYST_AGENT_URL, KEYCLOAK_A, MCP_SERVER_A_URL, MCP_SERVER_B_URL,
                    SERVER_AGENT_URL, BearerToken, TokenUser, auth_error_response, bearer_token,
                    claims_of, setup_logging, verify_token)

log = setup_logging('server-agent')

DELEGATION = os.getenv('DELEGATION', 'off').lower() == 'on'
AUDIENCE = 'server-agent'
SKILL = 'process-task'
DELEGATION_SCOPE = 'delegation:client:server-agent'
REQUIRED_SCOPES = ['a2a-delegate', f'a2a-task:{SKILL}']
if DELEGATION:
    REQUIRED_SCOPES.append(DELEGATION_SCOPE)

# The A2A SDK describes the card with protobuf classes; this builds the JSON served at
# /.well-known/agent-card.json.
AGENT_CARD = AgentCard(
    name='Server Agent',
    description='Summarizes the quarterly report of the signed-in user, '
                'using MCP tools and the Analyst Agent.',
    version='1.0.0',
    supported_interfaces=[AgentInterface(url=f'{SERVER_AGENT_URL}{A2A_RPC_PATH}',
                                         protocol_binding='JSONRPC',
                                         protocol_version=PROTOCOL_VERSION_1_0)],
    capabilities=AgentCapabilities(streaming=False),
    default_input_modes=['text/plain'],
    default_output_modes=['text/plain'],
    skills=[AgentSkill(id=SKILL, name='Process delegated task', tags=['delegation', 'mcp'],
                       description='Processes a task that a client agent delegates on behalf of a '
                                   'user.',
                       examples=['Summarize my quarterly report'])],
    # Where to get a token, and which scopes it needs (steps 2-3 of the article's sequence diagram).
    security_schemes={'keycloak': SecurityScheme(oauth2_security_scheme=OAuth2SecurityScheme(
        oauth2_metadata_url=f'{KEYCLOAK_A}/.well-known/oauth-authorization-server',
        flows=OAuthFlows(authorization_code=AuthorizationCodeOAuthFlow(
            authorization_url=f'{KEYCLOAK_A}/protocol/openid-connect/auth',
            token_url=f'{KEYCLOAK_A}/protocol/openid-connect/token',
            scopes={scope: scope for scope in REQUIRED_SCOPES},
            pkce_required=True)),
    ))},
    security_requirements=[SecurityRequirement(
        schemes={'keycloak': StringList(list=REQUIRED_SCOPES)})],
)


def check_hop1_token(token: str) -> dict:
    """The checks from the article: aud = server-agent, scope a2a-delegate, a2a_task = this skill.

    Raises jwt.PyJWTError for an invalid token (401) and PermissionError for a token that does
    not grant this task (403).
    """
    claims = verify_token(token, KEYCLOAK_A, AUDIENCE)
    scopes = claims.get('scope', '').split()
    if 'a2a-delegate' not in scopes:
        raise PermissionError('scope "a2a-delegate" is missing')
    task = claims.get('a2a_task')
    if task != SKILL:
        raise PermissionError(f'the token delegates task {task!r}, not {SKILL!r}')
    if DELEGATION:
        may_act = claims.get('may_act')
        if may_act is None or may_act.get('client_id') != AUDIENCE:
            raise PermissionError(f'delegation is on, but the token has no may_act for {AUDIENCE}')
    return claims


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Protects the A2A endpoint.

    401 for a missing or invalid token, 403 for a valid token that does not grant this task.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        if not request.url.path.startswith(A2A_RPC_PATH):
            return await call_next(request)  # the Agent Card is public
        token = bearer_token(request)
        try:
            claims = check_hop1_token(token)
        except jwt.PyJWTError as e:
            log.info('Rejected A2A request: %s -> 401', e)
            return auth_error_response(401, 'invalid_token', str(e), REQUIRED_SCOPES)
        except PermissionError as e:
            log.info('Rejected A2A request: %s -> 403', e)
            return auth_error_response(403, 'insufficient_scope', str(e), REQUIRED_SCOPES)
        log.info('Hop 1 accepted: %s delegates %s to %s on behalf of %s', claims.get('azp'),
                 claims.get('a2a_task'), AUDIENCE, claims.get('preferred_username'))
        # Hand the verified caller to the A2A handler (read in ClaimsContextBuilder below).
        request.scope['user'] = TokenUser(claims, token)
        return await call_next(request)


class ClaimsContextBuilder(DefaultServerCallContextBuilder):
    """Passes the verified claims and the hop-1 token from the HTTP request to the executor."""

    def build(self, request: Request) -> ServerCallContext:
        context = super().build(request)
        user = request.scope['user']
        context.state['claims'] = user.claims
        # Kept in memory as the subject token for token exchange; never forwarded.
        context.state['token'] = user.token
        headers = context.state.get('headers', {})
        headers.pop('authorization', None)
        return context


def text_of(task) -> str:
    """The text of the final message of an A2A task."""
    return '\n'.join(get_text_parts(task.status.message.parts))


async def delegate_analysis(hop1_token: str, actor_token: str | None, report: dict) -> dict:
    """Hop 3: exchange the hop-1 token for a token for the Analyst Agent, and call it over A2A."""
    async with httpx.AsyncClient(timeout=60) as http:
        card = await A2ACardResolver(http, ANALYST_AGENT_URL).get_agent_card()
        scopes = list(card.security_requirements[0].schemes['keycloak'].list)
        issued = await mcp_client.exchange_at_home(http, hop1_token, 'analyst-agent',
                                                   ' '.join(scopes), actor_token)
        config = ClientConfig(streaming=False, httpx_client=http)
        client = ClientFactory(config).create(
            card, interceptors=[AuthInterceptor(BearerToken(issued.access_token))])
        parts = [new_text_part('Analyze this quarterly report.'), new_data_part({'report': report})]
        message = new_message(parts, role=Role.ROLE_USER)
        request = SendMessageRequest(message=message)
        # The SDK yields a stream of events; without streaming, the last one holds the final task.
        async for event in client.send_message(request, context=ClientCallContext()):
            last_event = event
    task = last_event.task
    if task.status.state != TaskState.TASK_STATE_COMPLETED:
        raise RuntimeError(f'Analyst Agent task ended {TaskState.Name(task.status.state)}')
    return {
        'token_claims': claims_of(issued.access_token),
        'token_request': issued.request,
        'reply': json.loads(text_of(task)),
    }


class ServerAgentExecutor(AgentExecutor):
    """Does the work of one A2A task. The A2A SDK calls `execute` for every incoming message."""

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        claims = context.call_context.state['claims']
        hop1_token = context.call_context.state['token']
        task = new_task(context.task_id, context.context_id, TaskState.TASK_STATE_SUBMITTED,
                        history=[context.message])
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()

        result = {
            'delegation': 'on' if DELEGATION else 'off',
            'hop1_claims_seen_by_server_agent': claims,
        }
        try:
            actor_token = None
            if DELEGATION:
                async with httpx.AsyncClient(timeout=30) as http:
                    actor = await mcp_client.get_actor_token(http)
                actor_token = actor.access_token
                result['actor_token_request'] = actor.request

            tool = 'get_quarterly_report'
            tool_args = {'quarter': '2026-Q3'}
            result['mcp_a'] = await mcp_client.call_tool(MCP_SERVER_A_URL, hop1_token, actor_token,
                                                          tool, tool_args)
            result['mcp_b'] = await mcp_client.call_tool(MCP_SERVER_B_URL, hop1_token, actor_token,
                                                          tool, tool_args)
            report = result['mcp_a']['tool_result']['report']
            result['analyst'] = await delegate_analysis(hop1_token, actor_token, report)

            user = claims.get('preferred_username')
            analysis = result['analyst']['reply']['analysis']['summary']
            result['summary'] = f'Quarterly report of {user}: {analysis}'
        except Exception as e:  # noqa: BLE001 - report every failure to the caller in plain words
            log.exception('Task failed')
            result['error'] = f'{type(e).__name__}: {e}'

        reply = updater.new_agent_message([new_text_part(json.dumps(result, indent=2))])
        if 'error' in result:
            await updater.failed(reply)
        else:
            await updater.complete(reply)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


def build_app() -> Starlette:
    # A2A SDK plumbing: the Agent Card route, the JSON-RPC route and the task handler.
    handler = DefaultRequestHandler(agent_executor=ServerAgentExecutor(),
                                    task_store=InMemoryTaskStore(), agent_card=AGENT_CARD)
    routes = []
    routes.extend(create_agent_card_routes(AGENT_CARD, card_url=AGENT_CARD_WELL_KNOWN_PATH))
    routes.extend(create_jsonrpc_routes(handler, rpc_url=A2A_RPC_PATH,
                                        context_builder=ClaimsContextBuilder()))
    app = Starlette(routes=routes)
    app.add_middleware(BearerAuthMiddleware)
    return app


if __name__ == '__main__':
    log.info('Delegation (act / may_act) is %s; required scopes: %s',
             'on' if DELEGATION else 'off', REQUIRED_SCOPES)
    uvicorn.run(build_app(), host='0.0.0.0', port=10001)
