"""Run the whole chain once and print what happened at each hop.

It plays alice in a browser: it starts the Client Agent, logs in at Keycloak A as alice/alice,
accepts the consent screen, and then prints the walkthrough that the Client Agent also shows at
http://localhost:10002/result.

    docker compose run --rm demo
"""

import html
import re
import sys
from urllib.parse import urljoin

import httpx

import walkthrough
from common import CLIENT_AGENT_URL, KEYCLOAK_A, KEYCLOAK_B

USERNAME = 'alice'
PASSWORD = 'alice'
MAX_STEPS = 25


def is_keycloak_form(resp: httpx.Response) -> bool:
    url = str(resp.url)
    from_keycloak = url.startswith(KEYCLOAK_A) or url.startswith(KEYCLOAK_B)
    return resp.status_code == 200 and from_keycloak and '<form' in resp.text


def follow(browser: httpx.Client, resp: httpx.Response, username: str = USERNAME,
           password: str = PASSWORD, stop=None) -> httpx.Response:
    """Act like a browser: fill in Keycloak's login and consent forms and follow redirects.

    `stop` is an optional function that gets a redirect target URL.
    Returns the redirect for which `stop` returns True, or the first page that is not a Keycloak
    form.
    """
    for _ in range(MAX_STEPS):
        # Browsers send `Secure` cookies to http://localhost; httpx does not, so emulate that here.
        for cookie in browser.cookies.jar:
            cookie.secure = False

        if is_keycloak_form(resp):
            action = re.search(r'<form[^>]*action="([^"]+)"', resp.text)
            if not action:
                raise RuntimeError(f'Unexpected Keycloak page: {resp.text[:300]}')
            url = urljoin(str(resp.url), html.unescape(action.group(1)))
            if 'id="kc-form-login"' in resp.text:
                resp = browser.post(url, data={'username': username, 'password': password})
            else:  # the consent screen
                code = re.search(r'name="code" value="([^"]+)"', resp.text).group(1)
                resp = browser.post(url, data={'code': code, 'accept': 'Yes'})
            continue

        if resp.status_code in (302, 303):
            location = urljoin(str(resp.url), resp.headers['location'])
            if stop is not None and stop(location):
                return resp
            resp = browser.get(location)
            continue

        return resp
    raise RuntimeError('Too many redirects')


def main() -> int:
    try:
        with httpx.Client(timeout=180) as browser:
            print('Signing in as alice at Keycloak A and starting the chain '
                  '(this takes a few seconds) ...\n')
            follow(browser, browser.post(f'{CLIENT_AGENT_URL}/start'))
            result = browser.get(f'{CLIENT_AGENT_URL}/result.json').json()
    except httpx.ConnectError as e:
        print(f'Cannot reach the playground ({e}).', file=sys.stderr)
        print('Is it running? Start it with: docker compose up -d --wait', file=sys.stderr)
        return 1
    if not result:
        print('The chain did not run. See the logs with: docker compose logs', file=sys.stderr)
        return 1
    print(walkthrough.as_text(result))
    print(f'\nThe same walkthrough is at {CLIENT_AGENT_URL}/result')
    if result.get('status') != 'TASK_STATE_COMPLETED':
        print('\nSomething went wrong. See the logs with: docker compose logs server-agent',
              file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
