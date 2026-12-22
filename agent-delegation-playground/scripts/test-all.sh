#!/bin/sh
# Runs the end-to-end test with delegation off and on. Needs only Docker.
set -e
cd "$(dirname "$0")/.."
for mode in off on; do
  echo "### Delegation $mode"
  export DELEGATION=$mode
  docker compose up -d --build --wait --quiet-pull
  docker compose run --rm e2e
done
echo "### Back to delegation off"
export DELEGATION=off
docker compose up -d --wait
echo "### Both runs passed"
