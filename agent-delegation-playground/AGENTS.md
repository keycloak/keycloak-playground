# AGENTS.md

Notes for coding agents working on this repository.

## Purpose

A newcomer-friendly playground for the Keycloak blog post *Keycloak as the Authorization Server for Multi-hop Delegation Chains in Agentic AI*.
Keep it to exactly what the article covers.
Ports, client IDs, scopes, claims and URLs must stay the same as in the article.

## Layout

* `docker-compose.yml`: Keycloak A (18080, realm `a2a`), Keycloak B (18081, realm `reports`), the agents and MCP servers.
  All services share the network namespace of the `net` service, so `localhost` URLs are identical everywhere.
* `keycloak/realm-*.json`: realm-as-code, imported only into an empty database.
* `client_agent.py`, `server_agent.py`, `mcp_client.py`, `mcp_server.py`, `analyst_agent.py`: the components.
* `common.py`: URLs, secrets and helpers. `walkthrough.py`: per-hop output. `demo.py`: browser emulation and CLI.
* `scripts/e2e_test.py`: end-to-end test; `scripts/test-all.sh` runs it with delegation off and on.

## Commands

* Start: `docker compose up -d --build --wait` (set `DELEGATION=on` in `.env` for `act` / `may_act`).
* Demo: `docker compose run --rm demo`.
* Test: `scripts/test-all.sh` (must print `Both runs passed`).
* Reset after editing realm files: `docker compose down -v`, then start again.
* Local checks without Docker: `uv sync`, then `uv run python -c 'import server_agent'`.

## Conventions

* Only Docker is required for users; never add a step that needs local Python, API keys or an LLM.
* Never forward a received token to the next hop; every hop gets its own token.
* Replies and pages show decoded claims only, never raw tokens.
  Token requests are shown as curl commands with shortened tokens and masked client secrets (`describe_token_request` in `common.py`).
* Markdown: one sentence per line.
* Comments only where the code needs clarification.
* Readers are Java, Go and JavaScript developers: write plain, explicit Python (no `|=` on dicts, no `x or {}` chains, no clever unpacking), wrap lines at about 100 characters.
* The `Where to look` table in README.md names the function for each article section; update it when you rename or move one.
* Use public SDK APIs only (for example, no `mcp.shared._*` modules).

## Gotchas

* Use `localhost`, never `127.0.0.1`: the CIMD client ID and the token issuers are `localhost` URLs.
* Keycloak caches the CIMD document for at least 5 minutes, so the Client Agent's key lives in the `keys` volume.
* The realm file defines `clientScopes`, so Keycloak adds no built-in scopes: `basic`, `profile` and `delegation:client` are defined explicitly.
* The e2e test serves a second CIMD document on port 10009 for a moment (unknown CIMD client check); the port is not published.
* The Identity Provider `a2a` at Keycloak B must not be link-only: Keycloak refuses a JWT authorization grant from a link-only provider (`invalid_grant`, "Identity Provider is not allowed to perform a login").
  `hideOnLogin` keeps it off Keycloak B's login page instead.
  It only hides the button: a browser login at Keycloak B through the provider still works with `kc_idp_hint=a2a`, which is acceptable in this playground.
* A subject token with `may_act` cannot be used in a standard token exchange without `actor_token` (`invalid_request`).
* The `net` service uses a fixed image so that rebuilding the agents does not recreate the shared network namespace.
* Every `docker compose` command reads `DELEGATION`; `run` recreates dependencies whose config differs, so set it in `.env` or export it, never only as a prefix to `up`.
