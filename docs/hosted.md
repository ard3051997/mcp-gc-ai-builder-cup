# Hosted connectors (Claude custom connectors)

The `hosted` branch adds `src/mcp_gc_hosted/`, a small web app that serves seven of the
MCP-GC servers over HTTPS so each one can be added to Claude as a **custom connector**.
It reuses each server unchanged and adds two things in front of them:

- **A sign-in.** Claude connects with OAuth. The sign-in page asks for one owner password,
  so nobody else can call your Play Console, RevenueCat or AdMob tools.
- **Read-only by default.** Tools that change anything are hidden unless you set
  `MCP_GC_READ_ONLY=0`.

No secret is stored in this repository or baked into the image. Every key is read from
Google Secret Manager when the service starts.

## Connectors and their addresses

Once deployed at `https://<service-url>`, each connector lives at its own address:

| Connector | Address | Read-only tools | Hidden until `MCP_GC_READ_ONLY=0` |
|---|---|---|---|
| Google Play Console | `/play-store/mcp` | 18 | promote/halt/update rollout, reply to review, update listing, listing images, testers, listing experiment |
| RevenueCat | `/revenuecat/mcp` | 7 | grant/revoke entitlement, refund, create/update offering, create package, attach product |
| Google Analytics (GA4) | `/analytics/mcp` | 10 | none |
| AdMob | `/admob/mcp` | 8 | none |
| ASO keywords | `/aso/mcp` | 12 | none |
| App Store Connect | `/app-store/mcp` | 3 | reply to review, update listing |
| Firebase push (FCM) | `/fcm-push/mcp` | 0 | all three send tools |

`deploy_app`, `deploy_app_multilang` and `batch_deploy` are never hosted, because they upload
an APK or AAB from the server's own disk.

Not hosted yet: funnel engine, Cloud Storage reports, journey map and image generation. They
read and write files on the machine they run on (local SQLite, arbitrary file paths), which
would need changes before they are safe to expose over the web.

## Secrets and settings

| Name | Kind | Used by | Notes |
|---|---|---|---|
| `MCP_GC_PUBLIC_URL` | env | gateway | The service's own `https://` address, no trailing slash |
| `MCP_GC_AUTH_SECRET` | secret | gateway | 32+ random characters; signs all sign-ins. Change it to sign every client out |
| `MCP_GC_OWNER_PASSWORD` | secret | gateway | 16+ characters; typed on the sign-in page |
| `MCP_GC_READ_ONLY` | env | gateway | `1` (default) hides write tools |
| `MCP_GC_CONNECTORS` | env | gateway | Optional subset, e.g. `play-store,admob` |
| `GOOGLE_PLAY_STORE_CREDENTIALS` | secret file path | Play Store | Service account JSON with Play Console access |
| `GOOGLE_APPLICATION_CREDENTIALS` | secret file path | GA4, AdMob fallback, FCM | Same service account file works if it has GA4 and Firebase access |
| `GA4_PROPERTY_ID` | env | GA4 | Numeric property ID |
| `ADMOB_ACCOUNT_ID` | env | AdMob | `pub-...` |
| `ADMOB_TOKEN_PATH` | secret file path | AdMob | OAuth user `token.json`; the AdMob API doesn't accept service accounts |
| `REVENUECAT_API_KEY` | secret | RevenueCat | v2 secret key |
| `REVENUECAT_PROJECT_ID` | env | RevenueCat | |
| `APP_PACKAGE_NAME` | env | RevenueCat | The app the global RevenueCat key belongs to |
| `/app/config/apps.json` | secret file | RevenueCat, others | Optional per-app keys and IDs; overrides the public `config/apps.json` |
| `APPFOLLOW_API_KEY` | secret | ASO | Only for the AppFollow-backed tools |

Known gaps:

- **App Store Connect:** `get_reviews`, `reply_to_review` and `update_listing` call the `asc`
  command-line tool, which isn't in the image yet. `get_app_details` and `get_keyword_rank`
  work without it.
- **ASO:** `prepare_auto_aso_keywords` and `score_auto_aso_metadata` need the AutoASO folder
  (`AUTO_ASO_DIR`), which currently lives on a local drive.

## Deploy (manual)

1. Fill in `deploy/secrets/hosted.env` (copy the `.example`; the folder is git-ignored) and upload:

   ```bash
   GCP_PROJECT=<project-id> deploy/hosted-secrets.sh
   ```

2. Build the image:

   ```bash
   gcloud builds submit --config cloudbuild.hosted.yaml .
   ```

3. Deploy. `--allow-unauthenticated` is needed because Claude must reach the sign-in pages;
   the app itself refuses every connector call without a token. One instance keeps
   refresh-token rotation consistent.

   ```bash
   gcloud run deploy mcp-gc-hosted \
     --image asia-south1-docker.pkg.dev/aibuildercup-mcpgc-181248/app/mcp-gc-hosted:latest \
     --region asia-south1 --allow-unauthenticated --max-instances 1 \
     --set-env-vars "MCP_GC_READ_ONLY=1,MCP_GC_PUBLIC_URL=https://placeholder.invalid,GOOGLE_PLAY_STORE_CREDENTIALS=/secrets/google/sa.json,GOOGLE_APPLICATION_CREDENTIALS=/secrets/google/sa.json,ADMOB_TOKEN_PATH=/secrets/admob/token.json,GA4_PROPERTY_ID=<id>,ADMOB_ACCOUNT_ID=<pub-id>,REVENUECAT_PROJECT_ID=<id>,APP_PACKAGE_NAME=<package>" \
     --set-secrets "MCP_GC_AUTH_SECRET=mcp-gc-auth-secret:latest,MCP_GC_OWNER_PASSWORD=mcp-gc-owner-password:latest,REVENUECAT_API_KEY=mcp-gc-revenuecat-key:latest,APPFOLLOW_API_KEY=mcp-gc-appfollow-key:latest,/secrets/google/sa.json=mcp-gc-google-sa:latest,/secrets/admob/token.json=mcp-gc-admob-token:latest"
   ```

   Leave out any secret you didn't create. Add `,/app/config/apps.json=mcp-gc-apps-json:latest`
   to `--set-secrets` if you uploaded an apps.json.

4. Set the real address:

   ```bash
   URL=$(gcloud run services describe mcp-gc-hosted --region asia-south1 --format 'value(status.url)')
   gcloud run services update mcp-gc-hosted --region asia-south1 --update-env-vars "MCP_GC_PUBLIC_URL=$URL"
   ```

5. Open `$URL` to see each connector's address, and add them in Claude under
   Settings > Connectors > Add custom connector. Claude opens the sign-in page; enter the owner password.

## Run locally

```bash
MCP_GC_PUBLIC_URL=http://localhost:8080 MCP_GC_AUTH_SECRET=$(python3 -c "import secrets;print(secrets.token_urlsafe(48))") \
MCP_GC_OWNER_PASSWORD=<16+ chars> MCP_GC_ALLOWED_REDIRECT_HOSTS=claude.ai,claude.com,localhost \
uv run mcp-gc-hosted
```

Tests: `uv run pytest tests/test_hosted.py`.
