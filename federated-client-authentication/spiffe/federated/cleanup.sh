#!/bin/bash
# Remove the generated .runtime data for the federated demo.
# Stop all demo processes, then run ./cleanup.sh.

set -euo pipefail

cd "$(dirname "$0")"
# Stop the foreground processes before deleting their local data.
(printf 'Remove generated SPIFFE demo data\n') || true
rm -rf .runtime
