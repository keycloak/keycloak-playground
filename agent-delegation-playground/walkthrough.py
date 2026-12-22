"""Turn the result of one run into the per-hop walkthrough, as plain text (CLI) or HTML (browser).

Each hop lists the token requests that were sent (as curl commands), the token claims that matter,
a one-line explanation and the matching section of the article
"Keycloak as the Authorization Server for Multi-hop Delegation Chains in Agentic AI".
"""

import html
import json

from common import as_list

CLAIMS = ['iss', 'sub', 'preferred_username', 'azp', 'may_act', 'act', 'aud', 'scope', 'a2a_task']


def hops(result: dict) -> list[dict]:
    """The hops of one run, in the order of the article. Missing parts are left out."""
    reply = _reply(result)
    on = result.get('delegation') == 'on'
    actor_note = ''
    if on:
        actor_note = ' The `act` claim names server-agent as the actor.'
    steps = []

    if result.get('hop1_claims'):
        explain = ('Alice signs in and consents; the Client Agent gets a token that only the '
                   'Server Agent (aud) accepts, for one task (a2a_task).')
        if on:
            explain += (' `may_act` allows server-agent to act for alice further down the '
                        'chain.')
        steps.append({
            'title': 'Hop 1: Client Agent → Server Agent (A2A)',
            'article': 'Hop 1: Client Agent → Server Agent (A2A)',
            'steps': '2–9',
            'how': 'authorization code flow + PKCE at Keycloak A (alice signs in and consents)',
            'explain': explain,
            'requests': [('Token request', result.get('hop1_request'))],
            'claims': result['hop1_claims'],
        })

    if 'mcp_a' in reply:
        article = 'Hop 2: Server Agent → MCP Server A (MCP)'
        if on:
            article += ' / Making the actor visible: Token Exchange Delegation'
        # With delegation on, the Server Agent first gets its own token to send as `actor_token`.
        requests = [
            ("Token request for the Server Agent's own token (actor_token)",
             reply.get('actor_token_request')),
            ('Token request', reply['mcp_a'].get('token_request')),
        ]
        steps.append({
            'title': 'Hop 2: Server Agent → MCP Server A (MCP)',
            'article': article,
            'steps': '10–14',
            'how': reply['mcp_a']['method'],
            'explain': 'The Server Agent does not forward the hop-1 token: it trades it for a new '
                       'token whose audience is only MCP Server A.' + actor_note,
            'requests': requests,
            'claims': reply['mcp_a']['token_claims'],
            'tool_result': reply['mcp_a']['tool_result'],
        })

    if 'mcp_b' in reply:
        steps.append({
            'title': 'Hop 2 across trust domains, part 1: JWT authorization grant from Keycloak A',
            'article': 'Hop 2 across trust domains: Identity Chaining',
            'steps': '15–17',
            'how': 'token exchange at Keycloak A with audience = Keycloak B',
            'explain': 'Keycloak A issues a short-lived token whose only audience is Keycloak B, '
                       'so Keycloak B can trust it.' + actor_note,
            'requests': [('Token request', reply['mcp_b'].get('grant_request'))],
            'claims': reply['mcp_b']['grant_claims'],
        })
        act_note = '.'
        if on:
            act_note = ', and no `act`.'
        steps.append({
            'title': 'Hop 2 across trust domains, part 2: Server Agent → MCP Server B (MCP)',
            'article': 'Hop 2 across trust domains: Identity Chaining',
            'steps': '18–20',
            'how': 'JWT authorization grant (RFC 7523) at Keycloak B with resource indicator '
                   '(RFC 8707)',
            'explain': 'Keycloak B accepts the grant from Keycloak A, maps alice@A to its own '
                       'alice and issues a token for MCP Server B only. Note the new iss and sub'
                       + act_note,
            'requests': [('Token request', reply['mcp_b'].get('token_request'))],
            'claims': reply['mcp_b']['token_claims'],
            'tool_result': reply['mcp_b']['tool_result'],
        })

    if 'analyst' in reply:
        steps.append({
            'title': 'Hop 3: Server Agent → Analyst Agent (A2A)',
            'article': 'Hop 3: Server Agent → Analyst Agent (A2A)',
            'steps': '21–24',
            'how': 'token exchange of the hop-1 token at Keycloak A',
            'explain': 'The Server Agent hands part of the task to a third agent, with a new token '
                       'for exactly that agent and that task.' + actor_note,
            'requests': [('Token request', reply['analyst'].get('token_request'))],
            'claims': reply['analyst']['token_claims'],
            'tool_result': reply['analyst']['reply'].get('analysis'),
        })

    # Drop missing requests, for example the actor token request when delegation is off.
    for step in steps:
        sent = []
        for label, request in step['requests']:
            if request is not None:
                sent.append((label, request))
        step['requests'] = sent
    return steps


def as_curl(request: dict) -> list[str]:
    """A token request as the lines of a curl command. Tokens are shortened, secrets masked."""
    method, url = request['method'], request['url']
    lines = [f'curl -X {method} {url}']
    if 'basic_auth' in request:
        basic_auth = request['basic_auth']
        lines.append(f"  -u '{basic_auth}'")
    for name, value in request['form'].items():
        lines.append(f"  -d '{name}={value}'")
    # A backslash at the end of every line but the last, as in a shell.
    for i in range(len(lines) - 1):
        lines[i] += ' \\'
    return lines


def _value(claim: str, value) -> str:
    if claim == 'aud':
        return ', '.join(as_list(value))
    if isinstance(value, str):
        return value
    return json.dumps(value)


def _rows(claims: dict) -> list[tuple[str, str]]:
    rows = []
    for claim in CLAIMS:
        if claim in claims:
            rows.append((claim, _value(claim, claims[claim])))
    return rows


def _short(tool_result: dict) -> dict:
    """The tool result without the caller's claims, which are already shown in the table."""
    shown = dict(tool_result)
    shown.pop('caller_as_seen_by_mcp_server', None)
    return shown


def _reply(result: dict) -> dict:
    """The Server Agent's reply, or an empty dict if there is none (after an error)."""
    reply = result.get('server_agent_reply')
    if reply is None:
        return {}
    return reply


def _error(result: dict) -> str | None:
    if result.get('error'):
        return result['error']
    return _reply(result).get('error')


def as_text(result: dict) -> str:
    delegation = result.get('delegation', '?')
    out = [f'Delegation (act / may_act): {delegation}', '']
    line = '    ' + '-' * 70
    for number, hop in enumerate(hops(result), start=1):
        title, explain, how = hop['title'], hop['explain'], hop['how']
        article, diagram_steps = hop['article'], hop['steps']
        out.append(f'[{number}] {title}')
        out.append(f'    {explain}')
        out.append(f'    How:     {how}')
        out.append(f'    Article: section "{article}", diagram steps {diagram_steps}')
        for label, request in hop['requests']:
            out.append(f'    {label}:')
            for curl_line in as_curl(request):
                out.append('      ' + curl_line)
        out.append('    Token claims:')
        rows = _rows(hop['claims'])
        width = max(len(claim) for claim, _ in rows)
        out.append(line)
        for claim, value in rows:
            out.append(f'    {claim.ljust(width)}  {value}')
        out.append(line)
        if hop.get('tool_result'):
            shown = json.dumps(_short(hop['tool_result']))
            out.append(f'    Result:  {shown}')
        out.append('')

    check = result.get('passthrough_check')
    if check:
        out.append('[x] No token passthrough: the hop-1 token sent directly to MCP Server A')
        status, challenge = check['status'], check['www_authenticate']
        out.append('    ' + check['explain'])
        out.append(f'    MCP Server A answered: HTTP {status} {challenge}')
        out.append('    Article: section "Hop 2: Server Agent → MCP Server A (MCP)"')
        out.append('')

    error = _error(result)
    summary = _reply(result).get('summary')
    if error:
        out.append(f'ERROR: {error}')
    elif summary:
        out.append(f'Result: {summary}')
    return '\n'.join(out)


def as_html(result: dict) -> str:
    e = html.escape
    delegation = e(result.get('delegation', '?'))
    parts = [f'<p>Delegation (<code>act</code> / <code>may_act</code>): <b>{delegation}</b></p>']
    for number, hop in enumerate(hops(result), start=1):
        title, explain, how = e(hop['title']), e(hop['explain']), e(hop['how'])
        article, diagram_steps = e(hop['article']), e(hop['steps'])
        parts.append(f'<h2>{number}. {title}</h2><p>{explain}</p>')
        parts.append(f'<p class="meta">How: {how}<br>'
                     f'Article: section “{article}”, diagram steps {diagram_steps}</p>')
        for label, request in hop['requests']:
            curl = '\n'.join(as_curl(request))
            parts.append(f'<p class="meta">{e(label)}:</p><pre>{e(curl)}</pre>')
        rows = ''
        for claim, value in _rows(hop['claims']):
            rows += f'<tr><th>{e(claim)}</th><td><code>{e(value)}</code></td></tr>'
        parts.append(f'<table>{rows}</table>')
        if hop.get('tool_result'):
            shown = json.dumps(_short(hop['tool_result']))
            parts.append(f'<p class="meta">Result: <code>{e(shown)}</code></p>')

    check = result.get('passthrough_check')
    if check:
        status, challenge = check['status'], check['www_authenticate']
        answer = e(f'HTTP {status} {challenge}')
        explain = e(check['explain'])
        parts.append(f'<h2>✗ No token passthrough</h2><p>{explain}</p>'
                     f'<p class="meta">MCP Server A answered: <code>{answer}</code></p>')

    error = _error(result)
    summary = _reply(result).get('summary')
    if error:
        parts.append(f'<p class="error">Error: {e(error)}</p>')
    elif summary:
        parts.append(f'<p><b>Result:</b> {e(summary)}</p>')
    return ''.join(parts)
