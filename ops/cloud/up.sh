#!/bin/bash
# Starts the production-like stack in a Claude cloud session (compose.cloud.yaml says what differs from
# production). Safe to run again: after a code change it restarts web and worker on the new code.
set -euo pipefail
cd "$(dirname "$0")/../.."

# Throwaway values for this machine only, never production's
export POSTGRES_USER=trialwatch POSTGRES_PASSWORD=trialwatch POSTGRES_DB=trialwatch
export TRIALWATCH_DOMAIN=localhost

if ! docker info >/dev/null 2>&1; then
  nohup dockerd >/tmp/dockerd.log 2>&1 &
  for _ in $(seq 30); do
    if docker info >/dev/null 2>&1; then break; fi
    sleep 1
  done
fi
docker info >/dev/null

stack=(docker compose -p trialwatch-cloud --env-file /dev/null -f compose.coolify.yaml -f compose.cloud.yaml)
"${stack[@]}" up -d --wait db
"${stack[@]}" up -d --wait --force-recreate --no-deps web worker
"${stack[@]}" ps
