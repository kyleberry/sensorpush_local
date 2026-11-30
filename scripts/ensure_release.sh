#!/usr/bin/env bash
# Create a release on one host unless that host already has one for the tag,
# so finalize-release can be run again after a partial failure (SENS-33).
# Forgejo, Codeberg (also Forgejo) and GitHub all answer
# GET <releases-url>/tags/<tag> with 200 or 404, and POST <releases-url>
# with 201. A 5xx or a connection failure is retried, looking the release up
# again first in case the failed call created it anyway; v1.0.11's Codeberg
# release failed once with an empty HTTP 500.
#
#   AUTH='token ...' scripts/ensure_release.sh <name> <releases-url> <payload.json>
#
# AUTH is the Authorization header's value, passed in the environment so the
# token stays out of the process list.
set -euo pipefail

[[ $# -eq 3 ]] || { echo "usage: AUTH=... $0 <name> <releases-url> <payload.json>" >&2; exit 2; }
name=$1
url=$2
payload=$3
: "${AUTH:?AUTH must hold the Authorization header value}"
tag=$(jq -er .tag_name "$payload")
response=$(mktemp)
trap 'rm -f "$response"' EXIT

request() {
  curl -s -o "$response" -w '%{http_code}' \
    -H "Authorization: $AUTH" -H 'Accept: application/json' "$@" || true
}

attempts=4
for attempt in $(seq 1 "$attempts"); do
  status=$(request "$url/tags/$tag")
  case $status in
    200)
      echo "$name release $tag already exists, leaving it: $(jq -r .html_url "$response")"
      exit 0
      ;;
    404)
      status=$(request -X POST -H 'Content-Type: application/json' -d @"$payload" "$url")
      if [[ $status == 201 ]]; then
        echo "$name release created: $(jq -r .html_url "$response")"
        exit 0
      fi
      what="creating the release"
      ;;
    *)
      what="looking up the release"
      ;;
  esac
  # 000 is curl's code for no HTTP response at all.
  if [[ $status != 000 && $status != 5* ]]; then
    echo "::error::$name: $what failed with HTTP $status"
    cat "$response"
    exit 1
  fi
  echo "::warning::$name: $what failed with HTTP $status (attempt $attempt/$attempts)"
  cat "$response" 2>/dev/null || true
  echo
  [[ $attempt -lt $attempts ]] && sleep 15
done
echo "::error::$name: no release for $tag after $attempts attempts"
exit 1
