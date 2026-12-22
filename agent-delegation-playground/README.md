# Keycloak agent delegation playground

This playground runs the example from the Keycloak blog post *Keycloak as the Authorization Server for Multi-hop Delegation Chains in Agentic AI*.
Three AI agents and two tool servers pass a task along a chain, and Keycloak gives every hop its own access token.
You can see each token and compare it with the tables in the article.

The agents are simple programs without a large language model (LLM).
You need no API keys and no LLM account.

## What it shows

Alice asks the **Client Agent** to summarize her quarterly report.
The Client Agent hands the task to the **Server Agent**, which calls two tool servers and another agent:

```
alice ──> Client Agent ──(A2A, hop 1)──> Server Agent ──(MCP, hop 2)──> MCP Server A          (trust domain A)
                                              │
                                              ├──(MCP, hop 2, identity chaining)──> MCP Server B  (trust domain B)
                                              │
                                              └──(A2A, hop 3)──> Analyst Agent                (trust domain A)
```

* **A2A** (Agent2Agent) is the protocol that agents use to hand tasks to each other.
* **MCP** (Model Context Protocol) is the protocol that agents use to call tools.
* **Keycloak A** (realm `a2a`) issues the tokens in trust domain A.
* **Keycloak B** (realm `reports`) belongs to another organization and protects MCP Server B.

The rule behind every hop: never forward a token you received.
Each token names exactly one recipient (`aud`), the user it acts for (`sub`) and, for agents, the task (`a2a_task`).

## Prerequisites

* [Docker](https://docs.docker.com/get-docker/) with Docker Compose (Docker Desktop, or Docker Engine with the Compose plugin).
* Free ports 18080, 18081, 10001, 10002, 10003, 10005 and 10006 on your machine.

That is all: Keycloak, the agents and the tests run in containers.

## Quickstart

```bash
docker compose up -d --wait      # 1. start everything (the first start downloads images and takes a few minutes)
docker compose run --rm demo     # 2. run the chain as alice and print every hop
docker compose down -v           # 3. stop and remove everything
```

Instead of step 2 you can use your browser:

1. Open http://localhost:10002.
2. Click **Start the chain**.
3. Sign in as `alice` with the password `alice`, and accept the consent screen.
4. The page then shows every hop with its token.

The admin consoles of Keycloak A (http://localhost:18080) and Keycloak B (http://localhost:18081) accept `admin` / `admin`.

## What you will see

The demo prints one block per hop.
Each block has a plain-language explanation, the article section it belongs to, the token request that was sent and the token claims that matter.
The token request is printed as a curl command, so you can follow it in any language.
It shows what the component actually sent, with tokens shortened and client secrets replaced by `****`.
This is a shortened sample:

```
[1] Hop 1: Client Agent → Server Agent (A2A)
    Alice signs in and consents; the Client Agent gets a token that only the Server Agent (aud) accepts, for one task (a2a_task).
    How:     authorization code flow + PKCE at Keycloak A (alice signs in and consents)
    Article: section "Hop 1: Client Agent → Server Agent (A2A)", diagram steps 2–9
    Token request:
      curl -X POST http://localhost:18080/realms/a2a/protocol/openid-connect/token \
        -d 'grant_type=authorization_code' \
        -d 'code=bd48932c-7053-cc4c-3...' \
        ...
    Token claims:
    ----------------------------------------------------------------------
    iss                 http://localhost:18080/realms/a2a
    sub                 5d1f3a0e-7c2b-4e8a-9b6d-2f4c8a1e0b11
    preferred_username  alice
    azp                 http://localhost:10002/client-metadata.json
    aud                 server-agent
    scope               openid a2a-task:process-task profile a2a-delegate
    a2a_task            process-task
    ----------------------------------------------------------------------

[2] Hop 2: Server Agent → MCP Server A (MCP)
    ...
    Token request:
      curl -X POST http://localhost:18080/realms/a2a/protocol/openid-connect/token \
        -u 'server-agent:****' \
        -d 'grant_type=urn:ietf:params:oauth:grant-type:token-exchange' \
        -d 'subject_token=eyJhbGciOiJSUzI1NiIs...' \
        -d 'subject_token_type=urn:ietf:params:oauth:token-type:access_token' \
        -d 'requested_token_type=urn:ietf:params:oauth:token-type:access_token' \
        -d 'audience=http://localhost:10003/mcp' \
        -d 'scope=mcp-tools' \
        -d 'resource=http://localhost:10003/mcp'
    Token claims:
    ...
    azp                 server-agent
    aud                 http://localhost:10003/mcp
    scope               mcp-tools profile

[4] Hop 2 across trust domains, part 2: Server Agent → MCP Server B (MCP)
    ...
    iss                 http://localhost:18081/realms/reports
    sub                 8b2e6c1d-4f3a-4d5e-9a7b-1c2d3e4f5a6b
    azp                 server-agent
    aud                 http://localhost:10005/mcp

[x] No token passthrough: the hop-1 token sent directly to MCP Server A
    The hop-1 token has aud=server-agent, so MCP Server A refuses it. ...
    MCP Server A answered: HTTP 401 Bearer error="invalid_token", ...
```

The hops, in the order of the article:

| # | Hop | How the token is obtained | Article section | Diagram steps |
|---|---|---|---|---|
| 1 | Client Agent → Server Agent | Authorization code flow with PKCE; alice signs in and consents | Hop 1: Client Agent → Server Agent (A2A) | 2–9 |
| 2 | Server Agent → MCP Server A | Token exchange at Keycloak A | Hop 2: Server Agent → MCP Server A (MCP) | 10–14 |
| 3 | JWT authorization grant | Token exchange at Keycloak A with Keycloak B as audience | Hop 2 across trust domains: Identity Chaining | 15–17 |
| 4 | Server Agent → MCP Server B | JWT authorization grant at Keycloak B, with a resource indicator | Hop 2 across trust domains: Identity Chaining | 18–20 |
| 5 | Server Agent → Analyst Agent | Token exchange at Keycloak A | Hop 3: Server Agent → Analyst Agent (A2A) | 21–24 |

Things to look for:

* `aud` changes at every hop: each token is accepted by exactly one recipient.
* `sub` stays alice in trust domain A, and becomes alice's own account in trust domain B.
* `azp` is the Client Agent in hop 1 and `server-agent` afterwards.
* `a2a_task` says which task is delegated: `process-task` in hop 1, `analyze-report` in hop 3.
* The last block shows that the hop-1 token is rejected by MCP Server A.

The values in `scope` can appear in another order than in the article.
The order has no meaning.

## Turn on delegation (`act` and `may_act`)

The article presents token exchange delegation as an optional preview feature.
It makes the acting agent visible in the tokens.
To turn it on, open the file `.env` next to `docker-compose.yml` and change `DELEGATION=off` to `DELEGATION=on`.
Then apply the change and run the demo again:

```bash
docker compose up -d --wait
docker compose run --rm demo
```

To turn it off again, change the line back to `DELEGATION=off` and run `docker compose up -d --wait`.

With delegation on, you will see these differences:

* The consent screen also asks you to allow `server-agent` to act on your behalf.
* The hop-1 token has `may_act` with `client_id: server-agent`.
* Before hop 2, the Server Agent gets its own token (`client_credentials`), and every token exchange sends it as `actor_token`.
* The tokens for MCP Server A, Keycloak B (the grant) and the Analyst Agent have `act` with `client_id: server-agent`.
* The token from Keycloak B has no `act`, because `act` does not cross the domain boundary.
* MCP Server A requires `act` with `client_id: server-agent`, and answers a token without it with HTTP 401.

## Run the tests

```bash
docker compose run --rm e2e      # tests the running playground (about 30 checks)
scripts/test-all.sh              # tests with delegation off, then on
```

The test runs the chain and checks the claims of every token.
It also checks that Keycloak and the services reject what they should, for example:

* A token passed through to the next hop is rejected with HTTP 401.
* A token for another task is rejected with HTTP 403.
* A JWT authorization grant cannot be used twice (`invalid_grant`).
* Invalid task values are rejected (`invalid_scope`).
* The Analyst Agent refuses a task that another client than `server-agent` delegates (`azp`).

The section *Things to know* of the article is checked as well:

* `resource` is ignored in token exchange; the audience comes from `audience`.
* A CIMD client that never sent an authorization request gets `invalid_client` for `client_credentials` and token exchange.
  Keycloak does not even fetch its metadata document.
* `resource` in the hop-1 authorization request is refused: the CIMD client policy accepts only a `resource` from its allow-list (`cimd-resource-indicator-allow-list`), which is empty in `realm-a2a.json`.
  Keycloak shows an error page ("The requested resource is invalid, missing, unknown, or malformed.") and does not redirect back to the client with `invalid_target`.
* With delegation on: `act` does not cross the domain boundary, and a token with `may_act` needs an `actor_token`.
  MCP Server A also refuses a token without `act`.

## Where to look

The table maps each section of the article to the one function that implements it.
Start there; you can read each function without knowing Python well.

| Article section | File | Function | What to look for |
|---|---|---|---|
| Hop 1: Client Agent → Server Agent (A2A) | `client_agent.py` | `callback` | Exchanges the authorization code for the hop-1 token and sends the task (`start` builds the authorization request from the Agent Card) |
| The Client Agent is a CIMD client | `cimd.py` | `CimdClient` | The metadata document, and `token_auth` for the signed client assertion (`private_key_jwt`) |
| The token says what task is delegated (parameterized scope check) | `server_agent.py` | `check_hop1_token` | Checks `aud`, the scope `a2a-delegate` and `a2a_task` |
| Hop 2: Server Agent → MCP Server A (MCP) | `mcp_client.py` | `get_mcp_token` | Discovery, then token exchange with the MCP server as `audience` (the MCP server checks the token in `mcp_server.py` `KeycloakTokenVerifier.verify_token`; with delegation on, MCP Server A also requires `act`) |
| Making the actor visible: Token Exchange Delegation | `mcp_client.py` | `exchange_at_home` | Adds `actor_token`, which `get_actor_token` obtains, when delegation is on |
| Hop 2 across trust domains: Identity Chaining | `mcp_client.py` | `get_mcp_token` | The second half: a grant for Keycloak B from Keycloak A, then the `jwt-bearer` grant with `resource` at Keycloak B |
| Hop 3: Server Agent → Analyst Agent (A2A) | `server_agent.py` | `delegate_analysis` | Token exchange for `analyst-agent`, then the A2A call (the Analyst Agent checks the token in `analyst_agent.py` `check_hop3_token`: `aud`, `azp` = `server-agent`, the scope `a2a-delegate-analyst` and `a2a_task`) |

The rest is SDK plumbing that you can skip on a first read:

* The `AgentCard(...)` definitions, which build the Agent Card JSON with the A2A SDK's classes.
* The `*AgentExecutor`, `ClaimsContextBuilder` and `build_app` parts of the agents, which connect the A2A SDK to the web server.
* `BearerToken` and `TokenUser` in `common.py`, which hand a token to the A2A SDK and back.
* The `Client` and `streamable_http_client` calls in `mcp_client.py` `call_tool`, and the `MCPServer` setup in `mcp_server.py`, which belong to the MCP SDK.
* `walkthrough.py` and `demo.py`, which only print the results and play alice in the browser.

The `BearerAuthMiddleware` classes in the agents are worth a look: they run the token check before each A2A call and answer with HTTP 401 or 403.

## Where things are

| File | What it does |
|---|---|
| `docker-compose.yml` | Starts both Keycloak servers and all components |
| `keycloak/realm-a2a.json` | Keycloak A: the Client Agent policy (CIMD), `server-agent`, the scopes and alice |
| `keycloak/realm-reports.json` | Keycloak B: the Identity Provider `a2a`, `server-agent` and alice@B |
| `client_agent.py` | Client Agent (port 10002): signs alice in and starts the chain |
| `server_agent.py` | Server Agent (port 10001): checks the hop-1 token and calls the next hops |
| `mcp_client.py` | How the Server Agent gets a token for each MCP server (token exchange, identity chaining) |
| `mcp_server.py` | MCP Server A (port 10003) and MCP Server B (port 10005) |
| `analyst_agent.py` | Analyst Agent (port 10006) |
| `cimd.py` | The Client Agent's Client ID Metadata Document and key |
| `walkthrough.py`, `demo.py` | Print the hops; `demo.py` plays alice in the browser |
| `scripts/e2e_test.py` | The end-to-end test |

The Keycloak configuration follows the section *Configuring Keycloak* of the article.
Keycloak A starts with `--features=token-exchange-delegation,parameterized-scopes,cimd,resource-indicators`.
Keycloak B starts with `--features=cimd,resource-indicators`, as in the article, although no CIMD client uses Keycloak B in this playground.

Token exchange delegation needs three things in `keycloak/realm-a2a.json`:

* `adminPermissionsEnabled: true`, which turns on fine-grained admin permissions (FGAP v2) for the realm.
* The FGAP v2 permission with the scope `delegate` on users, whose policy names `server-agent` as the allowed actor.
* The parameterized client scope `delegation:client` (type `client-delegation`), whose mappers write `may_act` and add the actor to the audience.
  Keycloak adds this scope to a new realm by itself.
  The realm file must define it because a realm file that defines `clientScopes` gets no built-in scopes.

Both MCP server clients have the attribute `resource_url`, not only the one at Keycloak B.
The Server Agent sends `resource` in the token exchange at Keycloak A too, as the article's hop 2 shows, although Keycloak 26.8 takes the audience from `audience`.

The Client Agent's metadata document lists `delegation:client` in its `scope`, so that it may request `delegation:client:server-agent`.

All containers share one network, so `http://localhost:<port>` means the same in Keycloak, in the agents and in your browser.
That is why the URLs in the tokens are the same as in the article.

## Troubleshooting

**`Bind for 127.0.0.1:18080 failed: port is already allocated`**
Another program uses one of the ports.
Find it with `docker ps` or `ss -ltnp` (Linux) or `lsof -i :18080` (macOS), and stop it, or stop this playground's old containers with `docker compose down -v`.

**`dependency failed to start` or `container ... is unhealthy`**
Keycloak did not start in time, which can happen on the first start or on a slow machine.
Run `docker compose up -d --wait` again, and look at `docker compose logs keycloak-a keycloak-b` if it still fails.

**Keycloak shows "Page not found" or "Realm does not exist"**
Keycloak could not read the realm files.
On Linux with SELinux (Fedora, RHEL), the `z` option in `docker-compose.yml` should handle this.
Check `docker compose logs keycloak-a` for `Permission denied`.

**The demo prints `ERROR: ...`**
The message says which step failed.
`docker compose logs server-agent` shows the details.
After you change a realm file, run `docker compose down -v` and start again: Keycloak imports the realm files only into an empty database.

**The browser shows "This login is unknown or expired"**
Use `http://localhost:10002`, not `http://127.0.0.1:10002`.
Keycloak sends you back to a `localhost` address, and your browser keeps the login state per address.

**I changed the Python code, but nothing changed**
Rebuild the image with `docker compose up -d --build --wait`.

## Credits and license

This playground is a stripped-down version of [keycloak-a2a-mcp-xaa-playground](https://github.com/tnorimat/keycloak-a2a-mcp-xaa-playground) by Takashi Norimatsu.
The original also covers MCP URL-mode elicitation, ID-JAG, attestation-based client authentication and pre-registered clients.
This version keeps only what the blog post describes.

Licensed under the [Apache License 2.0](LICENSE).

This is a playground for learning.
It uses fixed passwords and secrets, plain HTTP and Keycloak's development mode, so do not use it in production.
