#!/usr/bin/env bash
# Checks a running stack in demo mode: analyze, refuse self-approval, approve with a second person.
set -euo pipefail
url="${1:-http://127.0.0.1:8000}/v1/disputes/${2:-DSP-1009}"

post() { # user path body
  curl --silent --show-error -H "X-API-Key: $1-key" -H "Content-Type: application/json" "$url$2" --data "$3"
}
expect() { # text value
  [[ "$1" == *"$2"* ]] || { echo "expected '$2' in: $1" >&2; exit 1; }
}

case_view="$(post ana /analyze '{}')"
expect "$case_view" '"status":"awaiting_review"'
run="$(python3 -c 'import json, sys; print(json.loads(sys.argv[1])["run_id"])' "$case_view")"
expect "$(post ana /review "{\"run_id\": $run, \"action\": \"approve\"}")" "only an approver"
expect "$(post omar /review "{\"run_id\": $run, \"action\": \"approve\"}")" '"status":"submitted"'
echo "smoke test passed"
