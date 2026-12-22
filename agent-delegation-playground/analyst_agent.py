"""Analyst Agent: the third agent in the chain (hop 3).

It accepts a task only from a token whose audience is `analyst-agent`, whose `azp` is an allowed
delegator (`server-agent`), that has the scope `a2a-delegate-analyst` and that delegates the task
`analyze-report`.
The Server Agent gets such a token by token exchange.
The token that the Client Agent sent to the Server Agent (hop 1) is rejected here because its
audience is `server-agent`.
"""

import json

import jwt
import uvicorn
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from a2a.helpers.proto_helpers import get_data_parts, new_task, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue_v2 import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import (DefaultServerCallContextBuilder, create_agent_card_routes,
                               create_jsonrpc_routes)
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types.a2a_pb2 import (AgentCapabilities, AgentCard, AgentInterface, AgentSkill,
                               OpenIdConnectSecurityScheme, SecurityRequirement, SecurityScheme,
                               StringList, TaskState)
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH, PROTOCOL_VERSION_1_0

from common import (A2A_RPC_PATH, ANALYST_AGENT_URL, KEYCLOAK_A, TokenUser, auth_error_response,
                    bearer_token, setup_logging, verify_token)

log = setup_logging('analyst-agent')

AUDIENCE = 'analyst-agent'
SKILL = 'analyze-report'
# The clients that may delegate a task to this agent (the `azp` claim of the hop-3 token).
ALLOWED_DELEGATORS = ['server-agent']
REQUIRED_SCOPES = ['a2a-delegate-analyst', f'a2a-task:{SKILL}']

AGENT_CARD = AgentCard(
    name='Analyst Agent',
    description='Analyzes quarterly reports for an agent that acts on behalf of a user.',
    version='1.0.0',
    supported_interfaces=[AgentInterface(url=f'{ANALYST_AGENT_URL}{A2A_RPC_PATH}',
                                         protocol_binding='JSONRPC',
                                         protocol_version=PROTOCOL_VERSION_1_0)],
    capabilities=AgentCapabilities(streaming=False),
    default_input_modes=['text/plain', 'application/json'],
    default_output_modes=['text/plain'],
    skills=[AgentSkill(id=SKILL, name='Analyze report', tags=['delegation'],
                       description='Computes key figures of a quarterly report.')],
    security_schemes={'keycloak': SecurityScheme(
        open_id_connect_security_scheme=OpenIdConnectSecurityScheme(
            description=f'Keycloak A. Get the token by token exchange with audience={AUDIENCE} '
                        'and the scopes below.',
            open_id_connect_url=f'{KEYCLOAK_A}/.well-known/openid-configuration'))},
    security_requirements=[SecurityRequirement(
        schemes={'keycloak': StringList(list=REQUIRED_SCOPES)})],
)


def check_hop3_token(token: str) -> dict:
    """aud = analyst-agent, azp = an allowed delegator, scope a2a-delegate-analyst, a2a_task = this
    agent's skill.

    Raises jwt.PyJWTError for an invalid token (401) and PermissionError for a token that does
    not grant this task (403).
    """
    claims = verify_token(token, KEYCLOAK_A, AUDIENCE)
    check_delegation(claims)
    return claims


def check_delegation(claims: dict) -> None:
    """Who delegates what: the checks on the claims of a token that is already verified.

    Raises PermissionError if the token does not grant this task.
    """
    delegator = claims.get('azp')
    if delegator not in ALLOWED_DELEGATORS:
        raise PermissionError(f'the client {delegator!r} may not delegate tasks to this agent')
    scopes = claims.get('scope', '').split()
    if 'a2a-delegate-analyst' not in scopes:
        raise PermissionError('scope "a2a-delegate-analyst" is missing')
    task = claims.get('a2a_task')
    if task != SKILL:
        raise PermissionError(f'the token delegates task {task!r}, not {SKILL!r}')


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Protects the A2A endpoint.

    401 for a missing or invalid token, 403 for a valid token that does not grant this task.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        if not request.url.path.startswith(A2A_RPC_PATH):
            return await call_next(request)  # the Agent Card is public
        token = bearer_token(request)
        try:
            claims = check_hop3_token(token)
        except jwt.PyJWTError as e:
            log.info('Rejected A2A request: %s -> 401', e)
            return auth_error_response(401, 'invalid_token', str(e), REQUIRED_SCOPES)
        except PermissionError as e:
            log.info('Rejected A2A request: %s -> 403', e)
            return auth_error_response(403, 'insufficient_scope', str(e), REQUIRED_SCOPES)
        log.info('Hop 3 accepted: %s (act=%s) delegates %s on behalf of %s', claims.get('azp'),
                 claims.get('act'), claims.get('a2a_task'), claims.get('preferred_username'))
        # Hand the verified caller to the A2A handler (read in ClaimsContextBuilder below).
        request.scope['user'] = TokenUser(claims, token)
        return await call_next(request)


class ClaimsContextBuilder(DefaultServerCallContextBuilder):
    """Passes the verified claims from the HTTP request to the executor."""

    def build(self, request: Request) -> ServerCallContext:
        context = super().build(request)
        context.state['claims'] = request.scope['user'].claims
        headers = context.state.get('headers', {})
        headers.pop('authorization', None)
        return context


class AnalystAgentExecutor(AgentExecutor):
    """Does the work of one A2A task. The A2A SDK calls `execute` for every incoming message."""

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        claims = context.call_context.state['claims']
        task = new_task(context.task_id, context.context_id, TaskState.TASK_STATE_SUBMITTED,
                        history=[context.message])
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()

        data_parts = get_data_parts(context.message.parts)
        data = data_parts[0] if data_parts else {}
        report = data.get('report', {})
        # JSON numbers arrive as floats.
        revenue = int(report.get('revenue', 0))
        expenses = int(report.get('expenses', 0))
        profit = revenue - expenses
        margin = round(100 * profit / revenue, 1) if revenue else 0.0

        caller = {}
        for claim in ('iss', 'sub', 'azp', 'act', 'aud', 'a2a_task'):
            caller[claim] = claims.get(claim)
        result = {
            'analysis': {
                'profit_margin_percent': margin,
                'summary': f'profit {profit:,} on revenue {revenue:,} ({margin}% margin)',
            },
            'caller_as_seen_by_analyst': caller,
        }
        await updater.complete(updater.new_agent_message([new_text_part(json.dumps(result))]))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


def build_app() -> Starlette:
    # A2A SDK plumbing: the Agent Card route, the JSON-RPC route and the task handler.
    handler = DefaultRequestHandler(agent_executor=AnalystAgentExecutor(),
                                    task_store=InMemoryTaskStore(), agent_card=AGENT_CARD)
    routes = []
    routes.extend(create_agent_card_routes(AGENT_CARD, card_url=AGENT_CARD_WELL_KNOWN_PATH))
    routes.extend(create_jsonrpc_routes(handler, rpc_url=A2A_RPC_PATH,
                                        context_builder=ClaimsContextBuilder()))
    app = Starlette(routes=routes)
    app.add_middleware(BearerAuthMiddleware)
    return app


if __name__ == '__main__':
    uvicorn.run(build_app(), host='0.0.0.0', port=10006)
