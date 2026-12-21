#!/usr/bin/env bash
# mp-bridge poll hook. Save as ~/hooks/scripts/<hook-id>.sh in Muse.
#
# Asks the queue whether a job is waiting and wakes the worker if one is. It
# holds no key: the poll URL's random token is its only secret, and the poll
# endpoint only ever answers with a job ID. The woken agent claims the job with
# the agent key.
set -euo pipefail

[[ ${HATCH_HOOK_ID-} =~ ^[a-z0-9][a-z0-9_-]{0,63}$ ]]
# shellcheck source=/dev/null
source "${HATCH_HOOK_RUNTIME:?Use the registered hook runtime}"

# Fill in your Worker URL and POLL_TOKEN.
POLL_URL='https://mp-bridge.YOUR-SUBDOMAIN.workers.dev/v1/poll/YOUR_POLL_TOKEN'

if ! body=$(curl -fsS --max-time 8 -H 'Accept: application/json' "$POLL_URL"); then
    silent poll_failed '{}'
    exit 0
fi

job_id=$(jq -r '.job_id // empty' <<<"$body" 2>/dev/null || true)
if [[ $job_id =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then
    wake bridge_job "$(jq -cn --arg id "$job_id" '{job_id: $id}')"
else
    silent idle '{}'
fi
