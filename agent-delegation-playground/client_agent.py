"""Client Agent: starts the chain on behalf of alice (hop 1).

1. Reads the Server Agent's Agent Card to learn which authorization server and scopes it requires.
2. Sends alice's browser to Keycloak A (authorization code flow + PKCE).
   It is a CIMD client: its client_id is the URL of its metadata document, served below at
   /client-metadata.json.
3. Exchanges the code for the hop-1 token and sends the task to the Server Agent over A2A.
4. Shows that the hop-1 token is useless anywhere else: MCP Server A rejects it.
The walkthrough of all hops is shown at /result (HTML) and /result.json.
"""

import hashlib
import html
import json
import secrets
from urllib.parse import urlencode

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from a2a.client import (A2ACardResolver, AuthInterceptor, ClientCallContext, ClientConfig,
                        ClientFactory)
from a2a.helpers.proto_helpers import get_text_parts, new_text_message
from a2a.types.a2a_pb2 import Role, SendMessageRequest, TaskState

import walkthrough
from cimd import CimdClient
from common import (CLIENT_AGENT_URL, MCP_SERVER_A_URL, SERVER_AGENT_URL, BearerToken,
                    base64url_encode, claims_of, describe_token_request, setup_logging)

log = setup_logging('client-agent')

REDIRECT_URI = f'{CLIENT_AGENT_URL}/callback'
CIMD = CimdClient(CLIENT_AGENT_URL, 'Client Agent', [REDIRECT_URI],
                  scope='openid profile a2a-delegate a2a-task delegation:client')
SESSION_COOKIE = 'client_agent_sid'
SESSIONS: dict[str, dict] = {}  # pending logins, in memory (playground only)
LATEST: dict = {}  # the result of the latest run, shown at /result


async def agent_card_requirements() -> tuple[object, list[str]]:
    """The authorization code flow and the scopes from the Server Agent's Agent Card."""
    async with httpx.AsyncClient() as http:
        card = await A2ACardResolver(http, SERVER_AGENT_URL).get_agent_card()
    for requirement in card.security_requirements:
        for name, scopes in requirement.schemes.items():
            scheme = card.security_schemes[name]
            if scheme.HasField('oauth2_security_scheme'):
                return scheme.oauth2_security_scheme.flows.authorization_code, list(scopes.list)
    raise RuntimeError('The Server Agent card has no OAuth 2.0 authorization code flow')


async def start(request: Request) -> Response:
    flow, card_scopes = await agent_card_requirements()
    verifier = secrets.token_urlsafe(48)
    challenge = base64url_encode(hashlib.sha256(verifier.encode()).digest())
    sid = secrets.token_urlsafe(24)
    state = secrets.token_urlsafe(24)
    SESSIONS[sid] = {'state': state, 'verifier': verifier, 'token_url': flow.token_url}
    # `profile` explicitly: a CIMD client gets only `basic` by default.
    # No `resource` here: the token must keep the audience `server-agent` so that the Server Agent
    # can exchange it. Keycloak would also refuse the request: the CIMD client policy accepts
    # only a `resource` from its allow-list (`cimd-resource-indicator-allow-list`), which is
    # empty in realm-a2a.json. The policy runs before Keycloak validates the request, so
    # Keycloak issues no code and shows an error page ("The requested resource is invalid,
    # ...", the description of `invalid_target`) instead of redirecting back.
    scopes = ['openid', 'profile']
    for scope in card_scopes:
        if scope not in scopes:
            scopes.append(scope)
    scope = ' '.join(scopes)
    params = {
        'response_type': 'code',
        'client_id': CIMD.client_id,
        'redirect_uri': REDIRECT_URI,
        'scope': scope,
        'state': state,
        'nonce': secrets.token_urlsafe(16),
        'code_challenge': challenge,
        'code_challenge_method': 'S256',
    }
    log.info('Redirecting alice to Keycloak A, scope=%s', scope)
    response = RedirectResponse(f'{flow.authorization_url}?{urlencode(params)}', status_code=303)
    response.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite='lax')
    return response


async def callback(request: Request) -> Response:
    query = request.query_params
    session = SESSIONS.pop(request.cookies.get(SESSION_COOKIE, ''), None)
    if 'error' in query:
        reason = query.get('error_description') or query['error']
        return _page(f'<p class="error">Keycloak refused the login: {html.escape(reason)}</p>'
                     '<p><a href="/">Try again</a></p>')
    if session is None or query.get('state') != session['state']:
        return _page('<p class="error">This login is unknown or expired. '
                     '<a href="/">Start again</a>.</p>')

    token_url = session['token_url']
    form = {
        'grant_type': 'authorization_code',
        'code': query['code'],
        'redirect_uri': REDIRECT_URI,
        'code_verifier': session['verifier'],
    }
    form.update(CIMD.token_auth(token_url))  # private_key_jwt: a signed client assertion
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.post(token_url, data=form)
    if r.status_code != 200:
        return _page('<p class="error">Keycloak did not issue a token: '
                     f'<code>{html.escape(r.text)}</code></p>')
    token = r.json()['access_token']
    hop1 = claims_of(token)
    log.info('Got the hop-1 token: aud=%s scope=%s a2a_task=%s', hop1.get('aud'),
             hop1.get('scope'), hop1.get('a2a_task'))

    task_result = await send_task(token)
    LATEST.clear()
    LATEST['client_id'] = CIMD.client_id
    LATEST['hop1_claims'] = hop1
    LATEST['hop1_request'] = describe_token_request(token_url, form)
    LATEST.update(task_result)
    LATEST['passthrough_check'] = await passthrough_check(token)
    # The Server Agent reports its mode. If it did not reply, guess it from the hop-1 token.
    reply = LATEST.get('server_agent_reply')
    if reply and 'delegation' in reply:
        LATEST['delegation'] = reply['delegation']
    elif 'may_act' in hop1:
        LATEST['delegation'] = 'on'
    else:
        LATEST['delegation'] = 'off'
    return RedirectResponse('/result', status_code=303)


async def send_task(token: str) -> dict:
    """Send the task to the Server Agent over A2A, with the hop-1 token."""
    try:
        async with httpx.AsyncClient(timeout=120) as http:
            card = await A2ACardResolver(http, SERVER_AGENT_URL).get_agent_card()
            config = ClientConfig(streaming=False, httpx_client=http)
            client = ClientFactory(config).create(
                card, interceptors=[AuthInterceptor(BearerToken(token))])
            message = new_text_message('Summarize my quarterly report', role=Role.ROLE_USER)
            request = SendMessageRequest(message=message)
            # The SDK yields a stream of events; without streaming, the last holds the final task.
            async for event in client.send_message(request, context=ClientCallContext()):
                last_event = event
    except Exception as e:  # noqa: BLE001 - shown to the user
        log.exception('A2A call failed')
        error = f'The Server Agent call failed: {type(e).__name__}: {e}'
        return {'status': 'ERROR', 'error': error}
    task = last_event.task
    reply = json.loads('\n'.join(get_text_parts(task.status.message.parts)))
    return {'status': TaskState.Name(task.status.state), 'server_agent_reply': reply}


async def passthrough_check(token: str) -> dict:
    """Send the hop-1 token straight to MCP Server A, as a careless agent would. It must fail."""
    headers = {'Authorization': f'Bearer {token}', 'Accept': 'application/json, text/event-stream'}
    body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
    async with httpx.AsyncClient(timeout=10) as http:
        r = await http.post(MCP_SERVER_A_URL, json=body, headers=headers)
    return {
        'status': r.status_code,
        'www_authenticate': r.headers.get('www-authenticate', ''),
        'explain': 'The hop-1 token has aud=server-agent, so MCP Server A refuses it. Every hop '
                   'needs its own token, which is why the Server Agent uses token exchange.',
    }


STYLE = """
body { font-family: sans-serif; max-width: 960px; margin: 2em auto; padding: 0 1em;
       line-height: 1.4 }
table { border-collapse: collapse; margin: .5em 0 }
th, td { border: 1px solid #ccc; padding: .3em .6em; text-align: left; vertical-align: top }
th { background: #f4f4f4 }
code { word-break: break-all }
pre { background: #f4f4f4; padding: .5em; overflow-x: auto; font-size: .85em }
.meta { color: #555; font-size: .9em }
.error { color: #b00 }
button { font-size: 1.1em; padding: .4em 1em }
"""


def _page(body: str) -> HTMLResponse:
    head = f'<meta charset="utf-8"><title>Client Agent</title><style>{STYLE}</style>'
    return HTMLResponse(f'<!doctype html><html><head>{head}</head><body>'
                        f'<h1>Keycloak agent delegation playground</h1>{body}</body></html>')


async def home(request: Request) -> Response:
    body = '''<p>The Client Agent asks the Server Agent to summarize alice's quarterly report.
The Server Agent calls MCP Server A, MCP Server B (in another trust domain) and the
Analyst Agent. Each hop gets its own token from Keycloak.</p>
<p>Sign in as <b>alice</b> with password <b>alice</b>, and accept the consent screen.</p>
<form method="post" action="/start"><button>Start the chain</button></form>'''
    if LATEST:
        body += '<p><a href="/result">Show the latest run</a></p>'
    return _page(body)


async def result(request: Request) -> Response:
    if not LATEST:
        return RedirectResponse('/', status_code=303)
    links = '<p><a href="/">Run again</a> · <a href="/result.json">JSON</a></p>'
    return _page(walkthrough.as_html(LATEST) + links)


async def result_json(request: Request) -> Response:
    return JSONResponse(LATEST)


async def client_metadata(request: Request) -> Response:
    return JSONResponse(CIMD.metadata)


app = Starlette(routes=[
    Route('/', home),
    Route('/start', start, methods=['POST']),
    Route('/callback', callback),
    Route('/result', result),
    Route('/result.json', result_json),
    Route('/client-metadata.json', client_metadata),
])

if __name__ == '__main__':
    uvicorn.run(app, host='0.0.0.0', port=10002)
