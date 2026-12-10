#!/usr/bin/env bash
# Upload the hosted connectors' secrets to Google Secret Manager.
# Reads deploy/secrets/hosted.env (git-ignored). Creates each secret if missing,
# otherwise adds a new version. Does NOT deploy anything.
set -euo pipefail

PROJECT="${GCP_PROJECT:-$(gcloud config get-value project 2>/dev/null)}"
ENV_FILE="${1:-deploy/secrets/hosted.env}"
[ -n "$PROJECT" ] || { echo "Set GCP_PROJECT or run: gcloud config set project <id>" >&2; exit 1; }
[ -f "$ENV_FILE" ] || { echo "Missing $ENV_FILE (copy deploy/secrets/hosted.env.example)" >&2; exit 1; }

set -a; . "$ENV_FILE"; set +a

put_value() {  # put_value <secret-name> <value>
  local name="$1" value="$2"
  [ -n "$value" ] || { echo "skip  $name (empty)"; return; }
  if ! gcloud secrets describe "$name" --project "$PROJECT" >/dev/null 2>&1; then
    gcloud secrets create "$name" --project "$PROJECT" --replication-policy=automatic >/dev/null
  fi
  printf '%s' "$value" | gcloud secrets versions add "$name" --project "$PROJECT" --data-file=- >/dev/null
  echo "saved $name"
}

put_file() {  # put_file <secret-name> <path>
  local name="$1" path="$2"
  [ -n "$path" ] || { echo "skip  $name (no file)"; return; }
  [ -f "$path" ] || { echo "Missing file for $name: $path" >&2; exit 1; }
  if ! gcloud secrets describe "$name" --project "$PROJECT" >/dev/null 2>&1; then
    gcloud secrets create "$name" --project "$PROJECT" --replication-policy=automatic >/dev/null
  fi
  gcloud secrets versions add "$name" --project "$PROJECT" --data-file="$path" >/dev/null
  echo "saved $name"
}

put_value mcp-gc-auth-secret      "${MCP_GC_AUTH_SECRET:-}"
put_value mcp-gc-owner-password   "${MCP_GC_OWNER_PASSWORD:-}"
put_value mcp-gc-revenuecat-key   "${REVENUECAT_API_KEY:-}"
put_value mcp-gc-appfollow-key    "${APPFOLLOW_API_KEY:-}"
put_file  mcp-gc-google-sa        "${GOOGLE_SERVICE_ACCOUNT_FILE:-}"
put_file  mcp-gc-admob-token      "${ADMOB_TOKEN_FILE:-}"
put_file  mcp-gc-apps-json        "${APPS_JSON_FILE:-}"

echo "Done. Grant the Cloud Run service account roles/secretmanager.secretAccessor on these secrets."
