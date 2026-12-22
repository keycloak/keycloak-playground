"""End-to-end test of the playground.

It reads the delegation mode from the Server Agent's Agent Card.

    docker compose run --rm e2e     (with the stack started by `docker compose up -d --wait`)
    scripts/test-all.sh             (runs it with delegation off and on)
"""

import hashlib
import html
import json
import os
import re
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from analyst_agent import check_delegation  # noqa: E402
from cimd import CimdClient  # noqa: E402
from common import (ACCESS_TOKEN_TYPE, ANALYST_AGENT_URL, CLIENT_AGENT_URL,  # noqa: E402
                    JWT_BEARER, KEYCLOAK_A, KEYCLOAK_B, MCP_SERVER_A_URL, MCP_SERVER_B_URL,
                    SERVER_AGENT_SECRET_A, SERVER_AGENT_SECRET_B, SERVER_AGENT_URL, TOKEN_EXCHANGE,
                    as_list, base64url_encode, claims_of)
from demo import follow  # noqa: E402

TOKEN_A = f'{KEYCLOAK_A}/protocol/openid-connect/token'
TOKEN_B = f'{KEYCLOAK_B}/protocol/openid-connect/token'
ALICE_A = '5d1f3a0e-7c2b-4e8a-9b6d-2f4c8a1e0b11'  # alice's user ID in Keycloak A
ALICE_B = '8b2e6c1d-4f3a-4d5e-9a7b-1c2d3e4f5a6b'  # alice's user ID in Keycloak B
# The same key and client_id as the Client Agent (shared volume), so the test can get hop-1 tokens
# with any scope.
CLIENT_SCOPE = 'openid profile a2a-delegate a2a-task delegation:client'
CLIENT = CimdClient(CLIENT_AGENT_URL, 'Client Agent', [f'{CLIENT_AGENT_URL}/callback'],
                    scope=CLIENT_SCOPE)
# A second CIMD client that never sends an authorization request, so Keycloak A does not know it.
# The test serves its metadata document itself (see `unknown_cimd_client_requests`).
UNKNOWN_CLIENT_PORT = 10009
UNKNOWN_CLIENT_URL = f'http://localhost:{UNKNOWN_CLIENT_PORT}'
failures = 0


def check(name: str, ok: bool, detail: object = '') -> None:
    global failures
    outcome = 'PASS' if ok else 'FAIL'
    line = f'[{outcome}] {name}'
    if detail != '':
        line += f'  -> {detail}'
    print(line)
    if not ok:
        failures += 1


def error(r: httpx.Response) -> str | None:
    """The OAuth `error` code of a JSON error response, or None."""
    if not r.headers.get('content-type', '').startswith('application/json'):
        return None
    return r.json().get('error')


def visible_text(page: str) -> str:
    """The text that a browser shows for an HTML page: no scripts, styles, tags or line breaks."""
    text = re.sub(r'(?is)<(script|style|head)\b.*?</\1>', ' ', page)
    text = re.sub(r'<[^>]+>', ' ', text)
    return ' '.join(html.unescape(text).split())


def bearer_headers(token: str | None) -> dict:
    if token is None:
        return {}
    return {'Authorization': f'Bearer {token}'}


def claim_of(claims: dict, claim: str, member: str):
    """A member of an object claim such as `act` or `may_act`, or None if the claim is missing."""
    value = claims.get(claim)
    if value is None:
        return None
    return value.get(member)


def authorize(params: dict) -> httpx.Response:
    """An authorization request in a fresh browser that logs in as alice.

    Returns the redirect back to the client, or Keycloak's error page."""
    with httpx.Client(timeout=30) as browser:
        r = browser.get(f'{KEYCLOAK_A}/protocol/openid-connect/auth?{urlencode(params)}')
        return follow(browser, r, stop=lambda url: url.startswith(CLIENT_AGENT_URL))


def hop1_token(scope: str, resource: str | None = None) -> httpx.Response:
    """The token response for authorization code + PKCE as the Client Agent's CIMD client.

    This does what the Client Agent does, without the Client Agent.
    If Keycloak issues no code, the response is HTTP 400 with Keycloak's error code, or with
    `error-page` and the text of the error page if Keycloak does not redirect back.
    """
    verifier = secrets.token_urlsafe(48)
    challenge = base64url_encode(hashlib.sha256(verifier.encode()).digest())
    redirect_uri = f'{CLIENT_AGENT_URL}/callback'
    params = {'response_type': 'code', 'client_id': CLIENT.client_id,
              'redirect_uri': redirect_uri, 'scope': scope, 'state': 'x',
              'code_challenge': challenge, 'code_challenge_method': 'S256'}
    if resource is not None:
        params['resource'] = resource
    r = authorize(params)
    # parse_qs returns a list of values for every parameter.
    query = parse_qs(urlparse(r.headers.get('location', '')).query)
    if 'code' not in query:
        if 'error' in query:
            return httpx.Response(400, json={'error': query['error'][0]})
        return httpx.Response(400, json={'error': 'error-page', 'page': r.text})
    form = {'grant_type': 'authorization_code', 'code': query['code'][0],
            'redirect_uri': redirect_uri, 'code_verifier': verifier}
    form.update(CLIENT.token_auth(TOKEN_A))
    return httpx.post(TOKEN_A, data=form)


def exchange(subject: str, audience: str, scope: str,
             resource: str | None = None) -> httpx.Response:
    """Token exchange as server-agent.

    A subject token with may_act needs the actor token (delegation).
    """
    form = {'grant_type': TOKEN_EXCHANGE, 'subject_token': subject,
            'subject_token_type': ACCESS_TOKEN_TYPE, 'audience': audience, 'scope': scope}
    if resource is not None:
        form['resource'] = resource
    if 'may_act' in claims_of(subject):
        actor = httpx.post(TOKEN_A, auth=('server-agent', SERVER_AGENT_SECRET_A),
                           data={'grant_type': 'client_credentials'}).json()['access_token']
        form['actor_token'] = actor
        form['actor_token_type'] = ACCESS_TOKEN_TYPE
    return httpx.post(TOKEN_A, auth=('server-agent', SERVER_AGENT_SECRET_A), data=form)


def jwt_bearer(assertion: str, resource: str = MCP_SERVER_B_URL) -> httpx.Response:
    return httpx.post(TOKEN_B, auth=('server-agent', SERVER_AGENT_SECRET_B), data={
        'grant_type': JWT_BEARER, 'assertion': assertion, 'scope': 'mcp-tools',
        'resource': resource})


def unknown_cimd_client_requests(subject: str) -> tuple[dict, int]:
    """Token requests without a preceding authorization request, from a CIMD client_id that
    Keycloak A has never seen.

    The metadata document is served during the requests, so Keycloak could fetch it.
    Returns Keycloak's error code for each grant, and how often the document was fetched.
    """
    client = CimdClient(UNKNOWN_CLIENT_URL, 'Unknown Agent', [f'{UNKNOWN_CLIENT_URL}/callback'],
                        scope='openid profile')
    document = json.dumps(client.metadata).encode()
    fetches = []

    class MetadataHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            fetches.append(self.path)
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(document)))
            self.end_headers()
            self.wfile.write(document)

        def log_message(self, format, *args):
            pass  # keep the test output clean

    server = HTTPServer(('localhost', UNKNOWN_CLIENT_PORT), MetadataHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    forms = {
        'client_credentials': {'grant_type': 'client_credentials'},
        'token exchange': {'grant_type': TOKEN_EXCHANGE, 'subject_token': subject,
                           'subject_token_type': ACCESS_TOKEN_TYPE,
                           'audience': MCP_SERVER_A_URL, 'scope': 'mcp-tools'},
    }
    errors = {}
    try:
        for grant, form in forms.items():
            form.update(client.token_auth(TOKEN_A))  # private_key_jwt, as in the document
            errors[grant] = error(httpx.post(TOKEN_A, data=form))
    finally:
        server.shutdown()
        server.server_close()
    return errors, len(fetches)


def mcp_call(url: str, token: str | None) -> httpx.Response:
    params = {'protocolVersion': '2025-06-18', 'capabilities': {},
              'clientInfo': {'name': 'e2e', 'version': '1'}}
    body = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': params}
    headers = {'Accept': 'application/json, text/event-stream'}
    headers.update(bearer_headers(token))
    return httpx.post(url, json=body, headers=headers)


def a2a_call(agent_url: str, token: str | None) -> httpx.Response:
    message = {'messageId': secrets.token_hex(8), 'role': 'ROLE_USER', 'parts': [{'text': 'hello'}]}
    body = {'jsonrpc': '2.0', 'id': 1, 'method': 'SendMessage', 'params': {'message': message}}
    headers = {'A2A-Version': '1.0'}
    headers.update(bearer_headers(token))
    return httpx.post(f'{agent_url}/a2a/v1', json=body, timeout=60, headers=headers)


def run_chain() -> dict:
    """The demo: alice signs in through the Client Agent, which starts the chain."""
    with httpx.Client(timeout=180) as browser:
        follow(browser, browser.post(f'{CLIENT_AGENT_URL}/start'))
        return browser.get(f'{CLIENT_AGENT_URL}/result.json').json()


def main() -> int:
    card = httpx.get(f'{SERVER_AGENT_URL}/.well-known/agent-card.json').json()
    required = card['securityRequirements'][0]['schemes']['keycloak']['list']
    delegation = 'delegation:client:server-agent' in required
    mode = 'on' if delegation else 'off'
    label = f'delegation {mode}'
    print(f'=== End-to-end test, {label} ===\n')
    expected = os.environ.get('DELEGATION', 'off')
    if mode != expected:
        print(f'The Server Agent runs with {label}, but DELEGATION={expected}. '
              'Run: docker compose up -d --wait')
        return 1
    delegation_scope = ''
    if delegation:
        delegation_scope = ' delegation:client:server-agent'

    print('--- Discovery and registration')
    expected_scopes = ['a2a-delegate', 'a2a-task:process-task']
    if delegation:
        expected_scopes.append('delegation:client:server-agent')
    check('Server Agent card requires the scopes from the article', required == expected_scopes,
          required)
    flow = card['securitySchemes']['keycloak']['oauth2SecurityScheme']['flows']['authorizationCode']
    check('Server Agent card points to Keycloak A, PKCE required',
          flow['tokenUrl'] == TOKEN_A and flow.get('pkceRequired') is True)
    doc = httpx.get(CLIENT.client_id).json()
    check('Client Agent serves its CIMD document; client_id = the document URL',
          doc['client_id'] == CLIENT.client_id
          and doc['token_endpoint_auth_method'] == 'private_key_jwt')
    check('CIMD document lists the scopes the Client Agent may request, including '
          'delegation:client', doc['scope'] == CLIENT_SCOPE, doc['scope'])
    r = mcp_call(MCP_SERVER_B_URL, None)
    prm = httpx.get('http://localhost:10005/.well-known/oauth-protected-resource/mcp').json()
    check('MCP Server B: no token -> 401; its protected resource metadata names Keycloak B',
          r.status_code == 401 and prm['authorization_servers'] == [KEYCLOAK_B]
          and prm['resource'] == MCP_SERVER_B_URL)

    print('\n--- The chain (alice signs in through the Client Agent)')
    result = run_chain()
    reply = result.get('server_agent_reply')
    if reply is None:
        reply = {}
    failure = result.get('error') or reply.get('error') or result.get('status')
    check('Server Agent task completed', result.get('status') == 'TASK_STATE_COMPLETED', failure)
    check(f'Server Agent runs with {label}', reply.get('delegation') == mode)
    h1 = result['hop1_claims']
    a = reply['mcp_a']['token_claims']
    g = reply['mcp_b']['grant_claims']
    b = reply['mcp_b']['token_claims']
    h3 = reply['analyst']['token_claims']
    check('Hop 1: iss Keycloak A, sub alice, azp = CIMD client_id, aud server-agent, '
          'a2a_task process-task',
          h1['iss'] == KEYCLOAK_A and h1['sub'] == ALICE_A and h1['azp'] == CLIENT.client_id
          and as_list(h1['aud']) == ['server-agent'] and h1.get('a2a_task') == 'process-task', h1)
    check('Hop 2 (MCP A): new token, aud exactly MCP Server A, azp server-agent, scope mcp-tools, '
          'same sub',
          a['jti'] != h1['jti'] and as_list(a['aud']) == [MCP_SERVER_A_URL]
          and a['azp'] == 'server-agent' and 'mcp-tools' in a['scope'].split()
          and 'a2a-delegate' not in a['scope'] and a['sub'] == ALICE_A, a)
    check('Identity chaining: grant from Keycloak A, aud exactly Keycloak B, scope access-domain-b',
          g['iss'] == KEYCLOAK_A and as_list(g['aud']) == [KEYCLOAK_B]
          and 'access-domain-b' in g['scope'].split(), g)
    check('Hop 2 (MCP B): iss Keycloak B, sub = alice@B, azp server-agent, '
          'aud exactly MCP Server B',
          b['iss'] == KEYCLOAK_B and b['sub'] == ALICE_B and b['azp'] == 'server-agent'
          and as_list(b['aud']) == [MCP_SERVER_B_URL], b)
    check('Hop 3: aud exactly analyst-agent, a2a_task analyze-report, azp server-agent, same sub',
          as_list(h3['aud']) == ['analyst-agent'] and h3.get('a2a_task') == 'analyze-report'
          and h3['azp'] == 'server-agent' and h3['sub'] == ALICE_A, h3)
    check('MCP Servers A and B and the Analyst Agent returned results',
          reply['mcp_a']['tool_result']['owner'] == 'alice'
          and reply['mcp_b']['tool_result']['owner'] == 'alice'
          and reply['analyst']['reply']['analysis']['profit_margin_percent'] == 33.6)
    hop2_request = reply['mcp_a']['token_request']
    check('Hop 2 request shown: token exchange at Keycloak A, audience MCP Server A, '
          'secret masked, token shortened',
          hop2_request['url'] == TOKEN_A
          and hop2_request['form']['grant_type'] == TOKEN_EXCHANGE
          and hop2_request['form']['audience'] == MCP_SERVER_A_URL
          and hop2_request['basic_auth'] == 'server-agent:****'
          and hop2_request['form']['subject_token'].endswith('...'), hop2_request)
    if delegation:
        check('Delegation: hop-1 token has may_act.client_id = server-agent',
              claim_of(h1, 'may_act', 'client_id') == 'server-agent', h1.get('may_act'))
        check('Delegation: MCP A token, grant and hop-3 token have act.client_id = server-agent',
              claim_of(a, 'act', 'client_id') == 'server-agent'
              and claim_of(g, 'act', 'client_id') == 'server-agent'
              and claim_of(h3, 'act', 'client_id') == 'server-agent')
        check('Delegation: act does not cross the domain boundary (no act in the Keycloak B token)',
              'act' not in b)
    else:
        found = []
        for claims in (h1, a, g, b, h3):
            for claim in ('act', 'may_act'):
                if claim in claims:
                    found.append(claim)
        check('No delegation: no act / may_act in any token', found == [], found)
    check('No token passthrough: the hop-1 token sent to MCP Server A -> 401',
          result['passthrough_check']['status'] == 401, result['passthrough_check'])

    print('\n--- Rejections')
    base_scope = 'openid profile a2a-delegate a2a-task:process-task'
    hop1 = hop1_token(base_scope + delegation_scope).json()['access_token']
    for name, url in (('Server Agent', SERVER_AGENT_URL), ('Analyst Agent', ANALYST_AGENT_URL)):
        r = a2a_call(url, None)
        check(f'{name}: no token -> 401 with a WWW-Authenticate challenge',
              r.status_code == 401 and r.headers.get('www-authenticate', '').startswith('Bearer'),
              r.status_code)
        r = a2a_call(url, 'not-a-token')
        check(f'{name}: garbage token -> 401', r.status_code == 401, r.status_code)
    r = a2a_call(ANALYST_AGENT_URL, hop1)
    check('Analyst Agent: hop-1 token passed through (aud = server-agent) -> 401',
          r.status_code == 401, r.status_code)
    r = mcp_call(MCP_SERVER_B_URL, hop1)
    check('MCP Server B: hop-1 token passed through -> 401', r.status_code == 401, r.status_code)
    # Keycloak A issues tokens for analyst-agent only to server-agent, so no other client can get
    # a real token for this check. It runs the Analyst Agent's claim checks on the hop-3 claims.
    other_delegator = dict(h3)
    other_delegator['azp'] = CLIENT.client_id
    # First the real claims: if they were refused, the refusal below would prove nothing.
    refusal = ''
    try:
        check_delegation(h3)
    except PermissionError as e:
        refusal = str(e)
    check('Analyst Agent: real hop-3 claims (azp = server-agent) -> accepted',
          refusal == '', refusal)
    refusal = ''
    try:
        check_delegation(other_delegator)
    except PermissionError as e:
        refusal = str(e)
    check('Analyst Agent: hop-3 claims with azp = another client -> refused '
          '(azp is not an allowed delegator)', 'may not delegate' in refusal, refusal)
    other = hop1_token('openid profile a2a-delegate a2a-task:other-task' + delegation_scope)
    r = a2a_call(SERVER_AGENT_URL, other.json()['access_token'])
    check('Server Agent: token for another task (a2a_task = other-task) -> 403',
          r.status_code == 403, r.status_code)
    if delegation:
        r = a2a_call(SERVER_AGENT_URL, hop1_token(base_scope).json()['access_token'])
        check('Server Agent: token without delegation consent (no may_act) -> 403',
              r.status_code == 403, r.status_code)
        r = httpx.post(TOKEN_A, auth=('server-agent', SERVER_AGENT_SECRET_A), data={
            'grant_type': TOKEN_EXCHANGE, 'subject_token': hop1,
            'subject_token_type': ACCESS_TOKEN_TYPE, 'audience': MCP_SERVER_A_URL,
            'scope': 'mcp-tools'})
        check('Token with may_act exchanged without actor_token -> invalid_request',
              error(r) == 'invalid_request', r.text[:200])
        # A hop-1 token without may_act can still be exchanged, but the result has no act.
        no_actor = exchange(hop1_token(base_scope).json()['access_token'], MCP_SERVER_A_URL,
                            'mcp-tools').json()['access_token']
        check('MCP Server A: token without act (not delegated to server-agent) -> 401',
              'act' not in claims_of(no_actor)
              and mcp_call(MCP_SERVER_A_URL, no_actor).status_code == 401,
              claims_of(no_actor).get('act'))

    grant = exchange(hop1, KEYCLOAK_B, 'access-domain-b').json()['access_token']
    first = jwt_bearer(grant)
    check('JWT authorization grant at Keycloak B -> token', first.status_code == 200,
          first.text[:200])
    r = jwt_bearer(grant)
    check('Replaying the same grant -> invalid_grant (one-time use)', error(r) == 'invalid_grant',
          r.text[:200])
    r = jwt_bearer(hop1)
    check('Hop-1 token presented as a grant at Keycloak B -> invalid_grant '
          '(audience is not Keycloak B)', error(r) == 'invalid_grant', r.text[:200])
    second_grant = exchange(hop1, KEYCLOAK_B, 'access-domain-b').json()['access_token']
    r = jwt_bearer(second_grant, resource=MCP_SERVER_A_URL)
    check('Grant with a resource not registered at Keycloak B -> invalid_grant',
          error(r) == 'invalid_grant', r.text[:200])
    token_b = first.json()['access_token']
    token_a = exchange(hop1, MCP_SERVER_A_URL, 'mcp-tools').json()['access_token']
    check('Keycloak B token at MCP Server A -> 401',
          mcp_call(MCP_SERVER_A_URL, token_b).status_code == 401)
    check('Keycloak A token for MCP Server A at MCP Server B -> 401',
          mcp_call(MCP_SERVER_B_URL, token_a).status_code == 401)
    check('Keycloak A token for MCP Server A is accepted there (control)',
          mcp_call(MCP_SERVER_A_URL, token_a).status_code == 200)

    r = exchange(hop1, 'analyst-agent', 'a2a-delegate-analyst a2a-task:Not_A_Task!')
    check('Invalid task value (parameterized scope regex) -> invalid_scope',
          error(r) == 'invalid_scope', r.text[:200])
    two_tasks = 'a2a-delegate-analyst a2a-task:analyze-report a2a-task:other'
    r = exchange(hop1, 'analyst-agent', two_tasks)
    check('Two tasks in one token (scope not repeatable) -> invalid_scope',
          error(r) == 'invalid_scope', r.text[:200])

    print('\n--- Things to know (Keycloak 26.8 behavior from the article)')
    r = exchange(hop1, MCP_SERVER_A_URL, 'mcp-tools', resource=MCP_SERVER_B_URL)
    exchanged_aud = None
    if r.status_code == 200:
        exchanged_aud = as_list(claims_of(r.json()['access_token'])['aud'])
    check('resource is ignored in token exchange: audience MCP Server A + resource MCP Server B '
          '-> aud exactly MCP Server A', exchanged_aud == [MCP_SERVER_A_URL],
          exchanged_aud or r.text[:200])
    errors, fetches = unknown_cimd_client_requests(hop1)
    check('CIMD client without an authorization request: client_credentials and token exchange '
          '-> invalid_client, metadata document not fetched',
          errors == {'client_credentials': 'invalid_client', 'token exchange': 'invalid_client'}
          and fetches == 0, f'{errors}, document fetched {fetches} time(s)')
    r = hop1_token(base_scope + delegation_scope, resource=SERVER_AGENT_URL)
    refused = r.json()
    # The CIMD client policy refuses a `resource` that is not on its allow-list, which is empty
    # in realm-a2a.json. Keycloak 26.8 does not redirect back with error=invalid_target. It
    # shows an error page with the description of that error.
    reason = refused.get('error')
    if reason == 'error-page':
        reason = visible_text(refused['page'])
    check('resource in hop 1 (not on the allow-list of the CIMD client policy) -> no code, '
          'error page "The requested resource is invalid, ..."',
          'requested resource is invalid' in reason.lower(), reason[:300])

    r = authorize({'response_type': 'code', 'client_id': CLIENT.client_id, 'scope': 'openid',
                   'state': 'x', 'redirect_uri': 'http://localhost:9999/evil',
                   'code_challenge_method': 'S256',
                   'code_challenge': 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM'})
    check('CIMD: redirect_uri not in the metadata document -> error page, no redirect',
          r.status_code >= 400, r.status_code)

    if failures == 0:
        print(f'\n[{label}] ALL CHECKS PASSED')
        return 0
    print(f'\n[{label}] {failures} CHECK(S) FAILED')
    return 1


if __name__ == '__main__':
    sys.exit(main())
