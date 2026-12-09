#!/bin/bash
# Exchange a workload JWT-SVID for a Keycloak access token and print the JSON response to stdout.
# After configuring Keycloak and starting the matching SPIRE agent, run
# ./client-credential-grant.sh east or ./client-credential-grant.sh west.
# An optional second argument selects the workload subject. It defaults to the selected domain.

set -euo pipefail
umask 077

cd "$(dirname "$0")"
domain=${1:?usage: client-credential-grant.sh east|west [subject]}

# Keep the JWT-SVID out of curl's process arguments.
mkdir -p .runtime
SPIFFE_JWT_SVID=$(mktemp .runtime/assertion.XXXXXX)
trap 'rm -f "$SPIFFE_JWT_SVID"' EXIT
./fetch-jwt-svid.sh "$domain" "${2:-$domain}" | tr -d '\r\n' > "$SPIFFE_JWT_SVID"

(printf 'Request a Keycloak access token for %s-client\n' "$domain" >&2) || true
curl --silent --show-error --fail-with-body -X POST \
  -d grant_type=client_credentials \
  -d client_id="$domain-client" \
  -d client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-spiffe \
  --data-urlencode "client_assertion@$SPIFFE_JWT_SVID" \
  http://localhost:8180/realms/spiffe/protocol/openid-connect/token
