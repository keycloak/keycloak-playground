#!/bin/bash
# Fetch a workload JWT-SVID from the local SPIRE agent and print it to stdout.
# Run ./fetch-jwt-svid.sh east or ./fetch-jwt-svid.sh west after starting that agent.
# An optional second argument registers and fetches a custom subject. The default subject is the selected domain.

set -euo pipefail

cd "$(dirname "$0")"
domain=${1:?usage: fetch-jwt-svid.sh east|west [subject]}
case "$domain" in east|west) ;; *) echo 'domain must be east or west' >&2; exit 2 ;; esac
subject=${2:-$domain}
case "$subject" in ''|*[!a-z0-9-]*) echo 'subject must contain only lowercase letters, digits and hyphens' >&2; exit 2 ;; esac

SPIRE="$PWD/.runtime/spire/bin"
DIR="$PWD/.runtime/$domain"
spiffe_id="spiffe://$domain.example.test/client/$subject"

if [ "$subject" != "$domain" ]; then
  (printf 'Register SPIFFE workload %s\n' "$spiffe_id" >&2) || true
  jq -Rn --arg spiffe_id "$spiffe_id" --arg uid "$(id -u)" \
    '{entries: [{parent_id: input, spiffe_id: $spiffe_id, selectors: [{type: "unix", value: ("uid:" + $uid)}]}]}' < "$DIR/agent-id" \
    | "$SPIRE/spire-server" entry create -socketPath "$DIR/server.sock" -data - >/dev/null
fi

(printf 'Fetch a JWT-SVID for %s\n' "$spiffe_id" >&2) || true
"$SPIRE/spire-agent" api fetch jwt -output json -socketPath "$DIR/agent.sock" \
  -audience http://localhost:8180/realms/spiffe -spiffeID "$spiffe_id" | jq -er '.[0].svids[0].svid'
