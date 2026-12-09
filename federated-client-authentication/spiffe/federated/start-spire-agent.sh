#!/bin/bash
# Register the default workload and start a local SPIRE agent for east or west.
# After starting the matching server, run ./start-spire-agent.sh east or
# ./start-spire-agent.sh west in its own terminal.

set -euo pipefail
umask 077

cd "$(dirname "$0")"
domain=${1:?usage: start-spire-agent.sh east|west}
case "$domain" in east) port=8081 ;; west) port=8082 ;; *) echo 'domain must be east or west' >&2; exit 2 ;; esac
DIR="$PWD/.runtime/$domain"
rm -rf "$DIR/agent-data" "$DIR/agent-keys"
mkdir -p "$DIR/agent-keys"
SPIRE="$PWD/.runtime/spire/bin"

(printf 'Bootstrap the SPIRE agent for %s.example.test\n' "$domain") || true
# As in the simple demo, the agent joins with a one-time token.
"$SPIRE/spire-server" bundle show -socketPath "$DIR/server.sock" -format pem > "$DIR/bundle.pem"
token=$("$SPIRE/spire-server" token generate -socketPath "$DIR/server.sock" | awk '/^Token:/ {print $2}')
parent_id="spiffe://$domain.example.test/spire/agent/join_token/$token"
printf "%s\n" "$parent_id" > "$DIR/agent-id"

# The parent ID contains the join token. Pass it through stdin and suppress the echoed entry.
jq -Rn --arg spiffe_id "spiffe://$domain.example.test/client/$domain" --arg uid "$(id -u)" \
  '{entries: [{parent_id: input, spiffe_id: $spiffe_id, selectors: [{type: "unix", value: ("uid:" + $uid)}]}]}' < "$DIR/agent-id" \
  | "$SPIRE/spire-server" entry create -socketPath "$DIR/server.sock" -data - >/dev/null

cat > "$DIR/agent.conf" <<CONFIG
agent {
  join_token = "$token"
  trust_domain = "$domain.example.test"
  trust_bundle_path = "$DIR/bundle.pem"
  data_dir = "$DIR/agent-data"
  server_address = "127.0.0.1"
  server_port = "$port"
  socket_path = "$DIR/agent.sock"
}
plugins {
  NodeAttestor "join_token" { plugin_data {} }
  KeyManager "disk" {
    plugin_data { directory = "$DIR/agent-keys" }
  }
  WorkloadAttestor "unix" { plugin_data {} }
}
CONFIG

(printf 'Start the %s SPIRE agent with server at 127.0.0.1:%s\n' "$domain" "$port") || true
exec "$SPIRE/spire-agent" run -config "$DIR/agent.conf"
