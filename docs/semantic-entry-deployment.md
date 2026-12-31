# Semantic entry service deployment

The service is implemented locally; hosted acceptance remains unverified. On 2026-10-13 the existing public schema and semantic objects were reviewed, migration history was adopted, and the tested citext trigger fix was applied to the user-designated Supabase project. See [scoped database evidence](evidence/semantic-entry/2026-10-13-database-baseline.md). Production metadata inspection and localhost transaction tests do not establish real-user hosted behavior. The service adapts JSONB metadata to the existing string wire contract and validates whole-TWD amounts against the actual numeric column capacity. Hosted acceptance remains unverified. Missing or unresolved categories require clarification before writing. Do not apply `supabase/fixtures/` to production.

## Local container

Use Python 3.12 and uv 0.12.7 (the frontend still uses Node 22):

```sh
uv sync --project services/semantic-entry --locked
uv run --directory services/semantic-entry --locked pytest
uv run --directory services/semantic-entry --locked ruff check .
uv run --directory services/semantic-entry --locked ruff format --check .
uv run --directory services/semantic-entry --locked mypy
docker build -f services/semantic-entry/Dockerfile -t jopie-semantic-entry .
services/semantic-entry/scripts/container-smoke.sh
```

The smoke test injects synthetic dependencies into the real HTTP server and graph. It verifies HTTP/container wiring without a paid model call or live database access. `/health` never calls the model. The Python 3.12 image runs as non-root `semantic` (UID 10001), listens on `0.0.0.0:$PORT` (default 8080), and copies only allowlisted Python source and locked runtime dependencies. Root `.env` files and test fixtures are excluded.

Start the service locally after configuring the backend environment values below:

```sh
uv run --directory services/semantic-entry --locked python -m semantic_entry.server
```

## Configuration

| Variable                    | Value                                                                                                                                                               |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `SUPABASE_URL`              | Existing Supabase project HTTPS origin                                                                                                                              |
| `SUPABASE_PUBLISHABLE_KEY`  | Publishable key; never a service-role key                                                                                                                           |
| `GEMINI_API_KEY`            | Secret Manager secret exposed only to the backend                                                                                                                   |
| `SEMANTIC_AI_GATEWAY_URL`   | Optional gateway base URL for Gemini text and System One. Set with `CF_AIG_TOKEN`.                                                                                  |
| `CF_AIG_TOKEN`              | Optional backend secret, bound from `SEMANTIC_AIG_TOKEN_SECRET`                                                                                                     |
| `SEMANTIC_SYSTEM_ONE_MODE`  | Optional text routing mode. Defaults to `off`.                                                                                                                      |
| `SEMANTIC_RESUME_HMAC_KEY`  | Optional signing secret for category answers.                                                                                                                       |
| `SEMANTIC_RESUME_HMAC_KID`  | Plain numeric version of the signing secret. Both settings are required for signing and resume.                                                                     |
| `CF_WORKERS_AI_TOKEN`       | Optional backend secret, bound from `SEMANTIC_WORKERS_AI_TOKEN_SECRET`                                                                                              |
| `SEMANTIC_MODEL`            | `gemini-3.5-flash-lite` by default                                                                                                                                  |
| `SEMANTIC_MEMBER_NAMES`     | Runtime JSON email-to-name map, e.g. `{"a@example.test":"甲"}`; deployment derives it from GitHub `vars.PUBLIC_EMAIL_NAME_MAPPING`; local tests may set it directly |
| `SEMANTIC_UPLOAD_BUCKET`    | Existing private GCS bucket for caller-owned receipt uploads                                                                                                        |
| `SEMANTIC_ALLOWED_ORIGINS`  | Comma-separated exact frontend origins, without paths/trailing slash                                                                                                |
| `PUBLIC_SEMANTIC_ENTRY_URL` | Frontend build value: Cloud Run origin; client appends `/semantic-entry`                                                                                            |

`SEMANTIC_UPLOAD_BUCKET` is required for image uploads and must match `[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]` in the deployment workflow. The operator creates/configures the private bucket, grants the runtime account scoped object read/write and signed-URL signing permissions, and configures bucket CORS for the exact frontend origins, PUT, and Content-Type. Bucket CORS is separate from service CORS. The operator also configures an appropriate object lifecycle deletion policy; the service does not create the bucket or automatically delete uploaded objects. Signed URLs expire after 15 minutes; URL expiration does not delete objects. Signed GET URLs reuse the PUT signing service account and existing object-read access; no new IAM permissions are expected. This remains an unverified operator item: confirm hosted GET signing and reads with the existing permissions. Display through `<img>` needs no bucket CORS GET permission; `fetch()` reads require GET in bucket CORS. The operator reports a one-day deletion lifecycle, which remains unverified; URL issuance checks existence rather than object age. Verify IAM, CORS and lifecycle separately before enabling images.

Cloud Run allows 90 seconds and 1 GiB. The image analyze service deadline is currently 85 seconds (must be below 90), with 92 seconds allowed by the browser transport. Other semantic operations retain 30-second service/32-second browser deadlines. v3 requests are limited to 64 KiB. See [Contract v3](../packages/semantic-entry-contract/CONTRACT_V3.md) for analyze/revise/commit, SSE, status and upload errors.

The runtime validates Supabase JWTs through HTTPS `/auth/v1/user`, checks the settings allowlist, and sends the same caller JWT to HTTPS Data API/RPC. Cloud Run does not need a PostgreSQL password, direct DB connection, connection pool, or service-role credential. Public Cloud Run ingress and CORS are not authorization. Disable external LangSmith tracing; the server forcibly disables tracing environment flags and emits only sanitized events.

### Optional Langfuse tracing

Tracing is off by default. To enable it for a test project, configure the FastAPI process with `LANGFUSE_TRACING_ENABLED=true`, the project's `LANGFUSE_BASE_URL` (including the correct region), `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`. Inject `LANGFUSE_SECRET_KEY` from the operator's secret store. Keep all four settings out of browser builds. Restart after configuration changes. Unset the flag and restart to disable export. The [GitHub Actions workflow](#optional-langfuse-release-settings) provisions these settings on Cloud Run.

Deploy the backend CORS update before the browser sends the new optional headers, even when tracing is disabled. Older backends may reject preflight. Existing clients can continue to omit both headers. Pages deploys automatically on pushes to `master`, while the service release runs manually from `master`. Land the backend changes first or hold the Pages release until the service accepts both headers on POST and status GET preflights.

- Set `SEMANTIC_TRACE_KEY` to a dedicated high-entropy secret shared by service replicas to enable correlation. Keep it in server-side secret storage. After authentication, the server derives separate HMAC-SHA256 session and request keys from the verified user and UUIDs. With tracing enabled and a nonblank key, authenticated `POST /semantic-entry` attempts for the same user and request UUID share a deterministic 32-hex trace ID. The Langfuse seed is a separate HMAC over `["trace", user.id, requestId.lower()]`, independent of conversation headers. The root and authenticate observations start after verification, so their durations exclude the authentication call. Status GETs, requests without verified identity and deployments without a key retain random IDs. Historical random traces cannot receive linked feedback. Match a commit's `sourceRequestKey` to the generating request's `requestKey` within its session. These hints cannot prove ownership. Missing keys leave traces unlinked. Rotation starts new links and does not rewrite old traces.
- Optional `SEMANTIC_TRACE_RATES` is a server-only JSON object keyed by exact model, with USD per million tokens for each usage type. A synthetic example is `{"gemini-2.5-flash":{"input":1,"output":2,"reasoning":2},"clairic":{"input":1,"output":0}}`. Use the provider's applicable rate card and record its version and effective date with the deployment. The app labels this source `configured`. It multiplies each reported count by its rate divided by one million, once per generation. Gemini requires input and output, Workers AI requires input, and every additional reported type needs a rate. Missing or invalid rates or incomplete required counts omit explicit cost. Sum generation costs only. Langfuse may independently infer prices, so validate hosted totals separately.
- Inspect [Langfuse observations](https://langfuse.com/docs/observability/sdk/instrumentation) under `semantic-entry` for POST and `semantic-status` for GET. By default the server exports only metadata. Allowed data includes fixed step names, timing, result and error enums, action, mode, routing branch, pseudonymous keys, known model names, usage and cost. Unknown fields, free text, raw identifiers, authorization headers, receipt bytes, paths, expense values, history, tokens and raw exceptions are excluded. A masking or exporter failure may drop telemetry. LangSmith stays disabled.

Conversation logging defaults to off. Only exact lowercase `LANGFUSE_LOG_IO=true` with tracing enabled and an initialized client sends authenticated entry POST messages to Langfuse. Both the root `semantic-entry` span and one model-free `conversation-io` generation receive the cleaned input message list (up to three question/answer turns, action text, image counts, and draft summaries). `conversation-io` always receives the human-readable Chinese summary (replies, clarification labels, expense details and outcome codes, including replays) for session conversation review and debugging. For eligible text `analyze` and `revise` results (single `created`, single complete `drafts`, `scheduled_created`, `needs_input`, `rejected` with issues, or non-empty `reply`), the root `semantic-entry` output instead stores an eval-ready JSON object and root metadata adds `referenceDate`, a de-identified `evalContext` (preserving household size and cleaned category names with synthetic `a@example.test`, `b@example.test`, … members and synthetic category UUIDs), and `today` only when it differs from `referenceDate`. Unsupported results (multiple expenses/drafts, incomplete drafts, errors, `rejected` without issues, images, `commit`, truncated inputs, missing context, or oversized/failing conversions) keep the readable summary on root without eval metadata. Status GETs, feedback, routing and model observations carry no conversation content. Input, output, and the added root metadata are each capped at 16 KiB of serialized JSON; the service shortens message content at character boundaries with `…[truncated]`. Embedded summaries may be incomplete.

Enable this only where sending personal spending descriptions to Langfuse is acceptable. `conversation-io` uses trace-local member codes (`member_1`, …) and excludes email addresses and UUIDs; the root eval output and `evalContext` include only synthetic `example.test` emails, synthetic member IDs/names, synthetic category UUIDs, household member count, and cleaned category names. Real member emails, real member display names, real expense/category UUIDs, authorization headers, resume tokens, image data, paths and signed URLs, system prompts, raw history-tool rows and exception stacks are excluded. Free-text scrubbing is best effort: names and other personal details in conversation text or custom category names can remain. After deployment, verify both Trace I/O (root `semantic-entry`) and Session Messages (`conversation-io`), especially when several generations share a trace.

Before enabling real traffic, run synthetic text and receipt fixtures with mocked providers and storage against an isolated test project. Check routing, nested model attempts, cancellation, errors, usage, costs, session isolation and draft source links. Search exported fields for fixture markers. Export is buffered until background delivery or graceful shutdown. Abrupt termination may lose spans.

### Feedback scores

Send one JSON object per `POST /semantic-entry/{requestId}/feedback` (8,192 bytes maximum) with the usual Supabase bearer and allowlist checks. Use the direct analyze UUID or the last analyze/revise UUID that generated the drafts, never the commit UUID. No model or ledger operation runs. The service cannot verify that an unpersisted draft existed. An unknown UUID can produce an orphan score scoped to the verified user.

- `{"drafts":[{"draftIndex":0,"edited":true,"editedFields":["categoryId"]},{"draftIndex":1,"edited":false,"editedFields":[]}]}` sends 1–20 entries with unique integer indices 0–19. All three keys are required. The boolean must equal whether the list is nonempty. Only unique names from `note`, `amount`, `currency`, `date`, `categoryId`, `scope`, `payerEmail`, `splitMemberEmails`, `shares` are accepted. Each draft produces a BOOLEAN `draft_edited` score and each changed name produces a CATEGORICAL `edited_fields` score.
- `{"rating":"up","path":"draft","input":"image","draftCount":2}` sends one BOOLEAN `user_feedback` score. Only `rating` is required (`up` = 1, `down` = 0). Optional metadata is limited to `path` (direct/draft), `input` (text/image) and integer `draftCount` (0–20). Re-rating on the same UTC day replaces the vote (see below). There is no deletion.

Mixed shapes, extra keys, comments, raw values and personal data are rejected. Score IDs use a separate HMAC over user, normalized request UUID, score name and applicable draft index and field name. The SDK timestamps scores with the current UTC time when they are written, so they appear in the Traces list score columns when the selected time window includes them. [Langfuse overwrites a score](https://langfuse.com/faq/all/tracing-data-updates) only when its ID, name and the UTC date of its timestamp all match. Re-rating or resending the same feedback on a different UTC day can create an additional score instead of replacing the earlier one. Scores written before this change keep their fixed 2026-01-01 UTC timestamp, so they stay hidden from the Traces list score columns, and re-rating such a request after deployment adds a new score next to the old one. Verify overwrites in the hosted project before rollout.

Valid requests return 204 even when tracing is disabled, the key is blank or export fails. The service logs a sanitized skip or detected failure and waits up to two seconds for a worker-thread flush before responding. A timeout cannot stop a running thread. While a flush remains outstanding, the process still queues scores but skips additional flushes and logs `flush_busy`. With tracing enabled, the service replaces Langfuse warning and error details with a fixed failure event. A 204 does not confirm remote delivery. Authentication, origin, method and validation errors retain their normal HTTP errors.

## Rollout order

For #132, wait for the GitHub Pages frontend with support for `status: "reply"` and optional `reply` on `drafts`, `created` and `needs_input` to finish deploying. Refresh older cached tabs before manually dispatching `semantic-entry-deploy.yml` for Cloud Run. Older clients reject the new status and extra keys during strict response validation.

For the clarification-options release, merge first, wait for the GitHub Pages frontend deployment to complete, then dispatch the semantic-entry deployment. The new frontend accepts both old and new response shapes; older cached bundles reject the added option fields. Reload stale open tabs before using the updated service.

## Hosted setup (operator action, not performed)

Confirm project, region, budget, IAM permissions, Secret Manager access, actual schema/RLS compatibility, and available expense categories before deployment. Build/push the image to the chosen Artifact Registry repository. Deploy with request-based CPU billing, minimum zero instances, maximum two, one vCPU, 1 GiB memory, and a 90-second request timeout. Limit the runtime service account's secret access to the required secret only; do not grant project-wide secret access or database administration. Configure secrets with Secret Manager bindings, not plaintext committed environment files. Pin versions when releasing.

Set the frontend's public URL to the service origin, rebuild under the GitHub Pages base path, and configure the frontend origin in CORS. The backend uses the Gemini Developer API with an API key, not Vertex AI. The runtime account needs Secret Manager Secret Accessor on the Gemini key secret; it does not need Vertex AI permissions for this adapter. No member-name secret is required.

The service uses FastAPI with Uvicorn and accepts `POST /semantic-entry`, `POST /semantic-entry/:requestId/feedback`, `POST /semantic-entry/uploads`, `POST /semantic-entry/uploads/urls`, `GET /semantic-entry/:requestId`, `OPTIONS`, and `GET /health`. For ordinary input the pure text adapter uses one structured model call, an 800-token output cap, minimal thinking for the default model, a 15-second model deadline, and no model retries. The image/revise adapter uses the Google GenAI SDK with a 4096-token cap and 75s/25s model deadlines respectively; commit does not call the model. The REST `generationConfig.responseFormat.text.mimeType` is the enum `APPLICATION_JSON`, not the MIME string `application/json`. [Gemini structured output reference](https://ai.google.dev/gemini-api/docs/generate-content/structured-output) and [model reference](https://ai.google.dev/gemini-api/docs/models/gemini-3.5-flash-lite).

The v3 POST endpoint accepts analyze/revise/commit and negotiates JSON or SSE with `semantic-version=3`; both text and image analyze retain bounded clarification history. Request-level payer, members, category and split questions use server-generated options; per-item missing fields remain editable drafts. For legacy requests, clients requesting `Accept: text/event-stream; semantic-version=2` also receive bounded Gemini analysis fragments before the usual events. Unversioned clients retain the old event set, and ordinary JSON POST is unchanged. Analysis is informational; completeness and fixed questions remain rule-based. For ordinary input the pure text provider retains one call per round, an 800-token output cap, and a 15-second total model deadline. Analysis and extraction must both fit that cap; hosted compatibility and latency still need authorized live verification.

History-reference text, image supplementation and revise can use one read-only caller-JWT Data API query and a schema-only final model call through a bounded LangGraph `ToolNode` subgraph. The first call offers only the tool schema, without JSON schema enforcement; the final call offers only the existing JSON schema. SDK automatic function execution remains disabled. A valid first answer without a tool call needs no final call. Total model/extraction budgets remain 15s text, 75s image and 25s revise, including both calls and lookup; image analyze keeps its 85s overall deadline. The final image round reattaches the original image parts; revise forwards no images. History-triggered text does not emit analysis fragments, while ordinary text streaming remains unchanged. One request consumes quota once. See [historical household splits](database.md#historical-household-splits) for the trigger, exact-member selection, integer conversion, fallback and mandatory non-equal confirmation rules.

Production RLS permitting caller-visible household reads is an operator-reported assumption from the existing app. This task verifies adapter request shapes and backend rules offline, not deployed RLS or Gemini interoperability. No new production RPC, SQL, IAM, deployment configuration or dependency is required. Hosted acceptance should include the two-call image budget and zero-write behavior after a failed lookup or refused second tool call.

The SSE lifecycle retains its existing behavior; no new agent endpoint or conversation table is required. See [wire and idempotency contracts](database.md#semantic-entry-service). The hosting path must forward `text/event-stream` incrementally without buffering. A `persisting` event precedes the RPC; accepted writes continue in an in-process task after response disconnection, subject to the request deadline and instance lifetime. Verify this on the hosted path, including proxy buffering, lost responses, cold starts, and instance shutdown. The browser also stores an account-scoped conversation and retry payload for 24 hours; see [semantic entry architecture](architecture.md#semantic-entry).

Hosted acceptance still requires a verified-user smoke test, rejected-input zero-write checks, same-request concurrency, a lost-response retry, edited/deleted expense replay, cross-account isolation, real Taiwan-day quota behavior, subpath navigation/session propagation, observed logs without private data, cold start/deadline behavior, and budget/usage monitoring. Local mocks and container success do not establish these results. Paid live evaluation requires separate authorization and must never persist expenses.

## Error diagnostics

Cloud Run POST request logs can show HTTP 200 when an accepted SSE stream ends with `event: error`. Inspect the event's `error.code` and correlate structured application logs by `requestId`; transport status alone does not establish success.

Graph failures emit one sanitized structured log with `severity: ERROR`, `node`, `status: error`, `requestId`, `elapsedMs`, `errorCode`, and a fixed `errorMessage` summary. Semantic errors also include the application `httpStatus` and `uncertain` flag. Unexpected exceptions include their type, without raw exception text or traceback. Status lookup failures and request deadlines are logged separately; errors before a valid UUID is parsed omit `requestId`. Logging failures do not change request or accepted-write outcomes.

Text adapter errors raised after the request starts include allowlisted `upstreamVia=direct` or `upstreamVia=ai_gateway`, identifying the request route rather than proving which processor caused the error. `provider_configuration` failures raised before a request (partial or invalid gateway settings, missing key or model) carry no `upstreamVia`. For non-success responses, logs include `upstreamHttpStatus`. Gateway 401, 429, and 5xx responses use `provider_error` just like direct responses; timeout remains `provider_timeout` with HTTP 504. An error body of at most 8 KiB can additionally supply an allowlisted `upstreamCode` and recognized `upstreamField`. For example, an invalid format enum identifies `generation_config.response_format.text.mime_type` and the summary `Gemini rejected parameter: generation_config.response_format.text.mime_type.` HTTP transport errors retain only their exception type. Raw upstream messages, user descriptions, context, API keys, and JWTs are never logged; unrecognized messages retain only the HTTP status and generic summary. For malformed successful responses, `provider_invalid` logs include a fixed `validationStage` (`response`, `candidate`, `content`, `json`, `envelope`, `analysis`, `usage`, `sse`, or `completion`) and exception type. A token-limit finish instead records `validationStage=candidate` and the allowlisted `finishReason=MAX_TOKENS`; partial output never becomes an expense. For the non-streaming and streaming text entries these diagnostics are attached as described; history-tool (`with_tool`) `provider_invalid` failures record only `upstreamVia`, while a `MAX_TOKENS` finish keeps `validationStage=candidate` and `finishReason=MAX_TOKENS` there too. A well-formed envelope whose `extraction` object fails schema validation is not a `provider_invalid` error (for `with_tool`, only after its schema-only final call): each schema-invalid handoff to the graph is logged as `node: extract`, `status: extraction_schema_invalid` with `extractionSchemaInvalid: true`, `issues` (`extraction`/`invalid`), `providerEntry`, and `upstreamVia`, and a retry it triggers adds `extractionSchemaInvalid: true` to the `retry` node's `started` log. These diagnostics do not include model text, field values, or raw exception messages. Diagnostics stay server-side: JSON/SSE browser error payloads remain `{error:{code,uncertain}}`.

## Production migrations

The chain is `20261011000000_existing_public_baseline.sql` → `202610120001_semantic_entry.sql` → `202610130001_semantic_trigger_citext.sql` → `202610280001_semantic_entry_batch.sql` → `202611140001_semantic_entry_custom_shares.sql` → `202611220001_add_sport_category.sql` → `202612260001_semantic_scheduled_expense.sql`. The latest migration adds `public.create_semantic_scheduled_expense(uuid,text,jsonb)` (`SECURITY DEFINER`, `search_path = ''`, execute granted only to `authenticated`) to validate and insert one `scheduled_expenses` row and record its idempotent snapshot in `semantic_entry_requests` in one transaction. Deployment order is strict: apply `202612260001_semantic_scheduled_expense.sql` before deploying the updated backend (missing RPC surfaces `502 database_error` and never falls back to direct insert), and deploy the updated frontend before the updated backend because older `parseResponseV3` rejects `scheduled_created`. Earlier in the chain, `202611140001_semantic_entry_custom_shares.sql` replaces both single and batch semantic RPCs so text and draft writes accept custom shares. The new migrations have not been applied or verified against production. The baseline captures existing public schema without application data. Its older version establishes ordering; it was captured on 2026-10-13. On the designated project, baseline and existing semantic migration were recorded as applied after verification; only the trigger fix was executed. Never rerun adopted schema DDL or mark unverified changes applied.

The repository's `supabase/config.toml` remains the disposable test configuration. Production CLI operations use an initialized independent workdir with only the reviewed migration files. Compare `migration list`, review `db push --dry-run`, then apply pending changes with `db push --yes`. Future migrations must follow the adopted chain; do not edit applied files or run a remote reset.

`.github/workflows/supabase-migrations.yml` verifies the full schema chain on PRs. Production execution is manual, master-only, defaults to dry-run, checks the designated project and adopted baseline, and serializes migration jobs. Create the GitHub `supabase-production` environment with:

| Setting                                | Purpose                                                               |
| -------------------------------------- | --------------------------------------------------------------------- |
| Variable `SUPABASE_PROJECT_REF`        | The designated project ref, enforced by the workflow                  |
| Secret `SUPABASE_ACCESS_TOKEN`         | CLI platform authentication; never put this in public frontend config |
| Optional secret `SUPABASE_DB_PASSWORD` | Database connection password if CLI temporary login is unavailable    |

Scope the token to the designated project. Grant Read access to Project Settings, API Keys, API Key Secrets, and Connection Pooling, plus Read-write access to Database for temporary CLI login roles. CLI 2.120.0 can finish `link` even when fetching pooler configuration fails; the workflow requires a cached pooler URL before continuing so IPv4-only runners fail with an actionable message. The baseline query explicitly requests non-agent JSON, and only a result of `baseline_ready: true` permits migration preview or apply.

Configure environment reviewers as appropriate. First run with the default `dry_run=true`, review pending changes, then explicitly use `dry_run=false` for an authorized apply. The workflow does not bootstrap migration history, seed app settings, or modify Cloud Run. Hosted workflow execution remains unverified.

For a fresh local chain test without production access:

```sh
services/semantic-entry/scripts/baseline-db-test.sh
```

This uses a disposable PostgreSQL 17 container, synthetic auth helpers and data, and removes its container on exit. It verifies actual public-schema triggers/types plus semantic replay/quota behavior; it does not verify GoTrue or the entire Supabase platform.

## Disposable database tests

The full Supabase CLI path used by Linux CI starts local services with automatic migrations disabled, installs the synthetic expense fixture first, then installs the draft RPC. On a fresh disposable stack:

```sh
supabase start
docker exec -i supabase_db_jopie-semantic-entry-test psql -U postgres -v ON_ERROR_STOP=1 < supabase/fixtures/semantic-entry-test-schema.sql
docker exec -i supabase_db_jopie-semantic-entry-test psql -U postgres -v ON_ERROR_STOP=1 < supabase/migrations/202610120001_semantic_entry.sql
docker exec -i supabase_db_jopie-semantic-entry-test psql -U postgres -v ON_ERROR_STOP=1 < supabase/migrations/202610280001_semantic_entry_batch.sql
docker exec -i supabase_db_jopie-semantic-entry-test psql -U postgres -v ON_ERROR_STOP=1 < supabase/migrations/202611140001_semantic_entry_custom_shares.sql
docker exec -i supabase_db_jopie-semantic-entry-test psql -U postgres -v ON_ERROR_STOP=1 < supabase/migrations/202612260001_semantic_scheduled_expense.sql
supabase status -o env > /tmp/jopie-semantic-supabase.env
set -a
. /tmp/jopie-semantic-supabase.env
set +a
TEST_SUPABASE_URL="$API_URL" uv run --directory services/semantic-entry --locked pytest -o addopts="" tests/test_db_integration.py
supabase stop --no-backup
```

Use only the dedicated local test project; the fixture is not safe for an existing database. Do not commit or print the generated credential file. Local service-role test credentials are privileged and never belong in the application runtime. Tests reject non-local URLs before constructing privileged clients.

On the development Mac, CLI 2.120.0 failed in its realtime migration with an OS monotonic-clock error. The locally verified fallback uses dedicated PostgreSQL 17/PostgREST containers with synthetic auth helpers/JWTs; it does not verify GoTrue or full Supabase bootstrap:

```sh
services/semantic-entry/scripts/local-db.sh
docker exec -i jopie-semantic-test-db psql -U postgres -v ON_ERROR_STOP=1 < supabase/migrations/202610120001_semantic_entry.sql
docker exec -i jopie-semantic-test-db psql -U postgres -v ON_ERROR_STOP=1 < supabase/migrations/202610280001_semantic_entry_batch.sql
docker exec -i jopie-semantic-test-db psql -U postgres -v ON_ERROR_STOP=1 < supabase/migrations/202611140001_semantic_entry_custom_shares.sql
docker exec -i jopie-semantic-test-db psql -U postgres -v ON_ERROR_STOP=1 < supabase/migrations/202612260001_semantic_scheduled_expense.sql
TEST_SUPABASE_URL=http://127.0.0.1:55421 TEST_STANDALONE_POSTGREST=1 uv run --directory services/semantic-entry --locked pytest -o addopts="" tests/test_db_integration.py
docker rm -f jopie-semantic-test-rest jopie-semantic-test-db
```

These commands initialize a fresh stack; they are not a rerunnable migration procedure. Full Supabase Linux CI remains unverified until its workflow executes.

## GitHub Actions release

FastAPI routing retains the existing `python -m semantic_entry.server` container entrypoint and `PORT` handling. Automatic API documentation endpoints are disabled.

The public health endpoint is `/health`. Avoid `/healthz`: Cloud Run reserves some URL paths ending in `z`, which can return a Google frontend 404 before reaching the container. See [Cloud Run reserved URL paths](https://docs.cloud.google.com/run/docs/known-issues#reserved-url-paths). After pushing the endpoint and workflow changes to `master`, start a new workflow run; rerunning an old run uses its original source revision.

The release target is the existing **Cloud Run container service**, rather than a Functions Framework source entry point. `.github/workflows/semantic-entry-deploy.yml` is manual-only and runs only from `master`. Its separate verification job runs Python pytest/Ruff/mypy checks and a mocked container smoke before the deployment job obtains credentials. CI and local fixture evaluation do not use the model key.

Configure GCP in the console after code review:

1. Select project/region and enable Cloud Run, Artifact Registry, Secret Manager, IAM, IAM Credentials, and Security Token Service APIs. Create a Docker Artifact Registry repository in the chosen region; set a budget/alerts.
2. Create separate deployer and runtime service accounts. Give the deployer Artifact Registry Writer on that repository, Cloud Run Developer for the intended service (project scope is needed for initial creation), and Service Account User only on the runtime account. The deployer does not need to read the model secret or administer the database. Grant the runtime Secret Manager Secret Accessor on the Gemini key and any optional Cloudflare or tracing secrets it uses. Member display names are ordinary runtime configuration derived from GitHub `vars.PUBLIC_EMAIL_NAME_MAPPING`, the same source used by the frontend.
3. Create a GitHub OIDC Workload Identity pool/provider. Restrict its attribute condition to your repository/owner IDs and `refs/heads/master`; grant the matching principal Workload Identity User only on the deployer account. Do not upload a service-account JSON key to GitHub. Follow [Google's authentication action setup](https://github.com/google-github-actions/auth#setting-up-workload-identity-federation).
4. Create a Secret Manager version for the Gemini API key. Record numeric versions, not `latest`. Verify the actual expense schema/RLS, install only the reviewed production-compatible migration, and confirm the caller can read existing expense categories before releasing. This workflow never applies SQL.
5. Configure public browser access for the Cloud Run service in the console. Supabase bearer JWT authentication remains enforced inside the application. The deployer does not change IAM/public invocation policy. If the first deployment creates a private service, its unauthenticated health check fails after deployment; configure public invocation and rerun. The failed health step does not roll back the deployed revision. See [public access configuration](https://docs.cloud.google.com/run/docs/authenticating/public) and [required deployment roles](https://docs.cloud.google.com/run/docs/deploying).

Create the GitHub environment `semantic-entry-production`, restrict it to `master`, and configure required reviewers if desired. Add these environment variables:

| Name                               | Value                                                                                              |
| ---------------------------------- | -------------------------------------------------------------------------------------------------- |
| `GCP_PROJECT_ID`                   | Selected project ID                                                                                |
| `GCP_REGION`                       | Selected region, e.g. `asia-east1`                                                                 |
| `GCP_ARTIFACT_REPOSITORY`          | Docker repository name                                                                             |
| `GCP_CLOUD_RUN_SERVICE`            | Dedicated service name, e.g. `jopie-semantic-entry`                                                |
| `GCP_DEPLOY_SERVICE_ACCOUNT`       | Deployer service account email                                                                     |
| `GCP_RUNTIME_SERVICE_ACCOUNT`      | Separate runtime service account email                                                             |
| `GCP_WORKLOAD_IDENTITY_PROVIDER`   | Full `projects/<number>/locations/global/workloadIdentityPools/<pool>/providers/<provider>` name   |
| `SEMANTIC_UPLOAD_BUCKET`           | Existing private receipt upload bucket; forwarded to runtime                                       |
| `SEMANTIC_GEMINI_SECRET`           | Secret name plus numeric version, e.g. `semantic-gemini-key:1`                                     |
| `SEMANTIC_AI_GATEWAY_URL`          | Optional full Google AI Studio gateway base URL; paired with `SEMANTIC_AIG_TOKEN_SECRET`           |
| `SEMANTIC_AIG_TOKEN_SECRET`        | Optional Secret Manager `name:version`, numeric version, bound to backend `CF_AIG_TOKEN`           |
| `SEMANTIC_SYSTEM_ONE_MODE`         | Empty or `off` by default. `shadow` and `on` are forwarded to runtime.                             |
| `SEMANTIC_RESUME_HMAC_SECRET`      | Optional pinned Secret Manager reference for category answers.                                     |
| `SEMANTIC_WORKERS_AI_TOKEN_SECRET` | Secret Manager `name:version`, bound to `CF_WORKERS_AI_TOKEN` only in `shadow` and `on`.           |
| `SEMANTIC_MODEL`                   | Optional; defaults to `gemini-3.5-flash-lite`                                                      |
| `PUBLIC_EMAIL_NAME_MAPPING`        | Single source: JSON email-to-object map, e.g. `{"a@example.test":{"name":"甲","color":"#808080"}}` |
| `SEMANTIC_ALLOWED_ORIGINS`         | Exact HTTPS frontend origins, comma-separated without whitespace, path, or trailing slash          |
| `PUBLIC_SUPABASE_URL`              | Existing Supabase project HTTPS origin                                                             |

The existing Python release-validation step calls [`derive_member_names.py`](../services/semantic-entry/scripts/derive_member_names.py) with `vars.PUBLIC_EMAIL_NAME_MAPPING`. It requires a JSON object with email keys and object values containing non-empty string `name`; arrays, malformed JSON, missing names and invalid shapes fail deployment without echoing values. An empty object is valid. The helper discards frontend-only `color`, producing the existing `{email: name}` runtime `SEMANTIC_MEMBER_NAMES`, injected through `--env-vars-file`. The service parser is unchanged and never reads `PUBLIC_*` directly. No `vars.SEMANTIC_MEMBER_NAMES` fallback is used, and the map is not baked into the image or stored in Secret Manager. Fixture tests run with backend pytest in `semantic-entry-check.yml`.

After merging this workflow to `master`, the operator must start a new `workflow_dispatch` deployment for the source change to take effect, then remove the obsolete GitHub `vars.SEMANTIC_MEMBER_NAMES` after successful deployment. Local services and tests may still set the runtime `SEMANTIC_MEMBER_NAMES` JSON map directly. Production variable contents and the deployed revision remain unverified by repository tests.

The map does not grant database authorization, which remains controlled by Supabase. Unmapped members use their email as their name. Backend matching accepts member id, email, or a case-insensitive exact configured name only when uniquely matched; unknown or duplicate names require clarification. Relationship words and fuzzy matching are not resolved. Bare 「平分」 without participants or headcount defaults to all allowed members; an explicit complete list takes precedence. Missing payer defaults to the caller, but an explicitly unresolved payer never does. Custom shares must be non-negative integers summing exactly to the total. An impossible integer difference returns split candidates rather than silently rounding.

Add the environment secret `PUBLIC_SUPABASE_PUBLISHABLE_KEY` (publishable key only). The workflow writes a temporary runtime environment file, binds secret references, pushes an image tagged with the source SHA, and deploys the resolved immutable digest. The environment file and secret bindings are authoritative for this dedicated service. It uses request-based CPU allocation, zero minimum/two maximum instances, one vCPU, 1 GiB, and a 90-second request timeout. It does not set up IAM, create secret versions, or run paid evaluation. The workflow definition has been inspected locally; Google authentication, permissions, Artifact Registry push, and hosted behavior require the first authorized execution.

For v3, first have the operator verify the batch RPC migration and upload bucket configuration, then manually deploy the service from the reviewed backend revision. Only after the v3 service is ready should the owner merge the frontend and rebuild Pages. The previous backend cannot accept v3 actions/uploads; merging frontend code does not deploy Cloud Run.

After deployment, set repository variable `PUBLIC_SEMANTIC_ENTRY_URL` to the emitted service origin for both Pages/build workflows. Release/rebuild Pages separately. Cloud Run deployment does not rebuild the frontend. `/health` checks process reachability only; complete the hosted acceptance items above before claiming the expense flow works in production. Use Cloud Run revision traffic controls for an operator-directed rollback.

## Gemini model configuration

`SEMANTIC_MODEL` is read from GitHub repository/environment variables and injected at deployment. Supported identifiers are `gemini-3.5-flash-lite` (default), `gemini-3.6-flash`, `gemini-3.8-flash`, `gemini-2.5-flash`, and `gemini-2.5-flash-lite`. The 3.8 model uses LOW thinking; other supported 3.x models use MINIMAL; 2.5 Flash models use thinkingBudget 0. Older 2.5 availability can be limited to existing users; verify access for the actual key before release. Model access, schema acceptance, latency and extraction quality remain unverified without an authorized live call.

Set `SEMANTIC_GEMINI_SECRET=semantic-gemini-key:1` and create that enabled Secret Manager version with the API key. The workflow binds it to `GEMINI_API_KEY`. `SEMANTIC_OPENAI_SECRET`, `OPENAI_API_KEY`, and `SEMANTIC_MEMBER_NAMES_SECRET` are no longer consumed. Remove old secrets only after checking other services and revisions for references. The pure text adapter uses REST generateContent with `x-goog-api-key`, one candidate, an 800-token generation cap, JSON schema output and optional bounded read-only history function calling through `Provider.with_tool`, without automatic retries. Application tracing remains disabled; this does not make a claim about Gemini provider-side retention.

### Optional Cloudflare AI Gateway for text

By default both `SEMANTIC_AI_GATEWAY_URL` and `CF_AIG_TOKEN` are empty and text requests remain identical to direct Gemini requests. Set both to route only `Provider.__call__`, `Provider.with_tool`, and `Provider.stream` through the Google AI Studio provider-native endpoint. Image analysis and revise use `DraftProvider` and stay direct, including their history tools. The Cloudflare dashboard therefore shows text-path usage only. Authorized live text evaluation uses the same resolver; fixture evaluation reads no keys.

The base URL must match `https://gateway.ai.cloudflare.com/v1/<32-hex-account>/<gateway-id>/google-ai-studio`. The gateway ID accepts only ASCII letters, digits, underscores, and hyphens. A single trailing slash is stripped. HTTP, other hosts, userinfo, port overrides, queries, fragments, and other paths are rejected before sending the Gemini key. Runtime settings with only one value or an invalid URL fail text requests with `502 provider_configuration`; startup, health, images, and revise remain available. The deployment validation rejects incomplete settings before deployment without printing their values.

Text calls append `/v1beta/models/{model}:generateContent` or `:streamGenerateContent` with `alt=sse`. They retain `x-goog-api-key` and add `cf-aig-authorization: Bearer <token>`, `cf-aig-collect-log-payload: false`, and `cf-aig-skip-cache: true`. Compact `cf-aig-metadata` contains only `app=jopie-semantic` and `path=text`, `text-tool`, or `text-stream`. Model, prompt, thinking configuration, 800-token cap, 15-second deadline, quota consumption, and browser JSON/SSE contracts are unchanged. The adapter adds no retries, fallback, caching, or dynamic routing.

Enabling the gateway adds Cloudflare as a processor of the text prompt and response. Each request sends `cf-aig-collect-log-payload: false` to request metadata-only logging. Also configure the gateway default logging to avoid storing payloads. Application tracing stays disabled. These settings do not establish Gemini or Cloudflare provider-side retention guarantees, or prove that hosted log storage honors the header.

Enable the gateway through these operator actions, which this PR does not perform:

1. Create or confirm an authenticated Cloudflare AI Gateway and configure its dashboard rate limit. Leave retries, caching, and fallback disabled.
2. Create a dedicated token with only `AI Gateway Run` permission. This permission covers the account's gateways, rather than a single gateway. Keep the Gemini key in GCP Secret Manager; this integration does not use Cloudflare BYOK.
3. Create an enabled numeric Secret Manager version for the token and grant the Cloud Run runtime service account Secret Accessor on that secret.
4. Set repository variables `SEMANTIC_AI_GATEWAY_URL` and `SEMANTIC_AIG_TOKEN_SECRET` together. The latter uses the same `name:version` validation as `SEMANTIC_GEMINI_SECRET`; do not put the token itself in a repository variable.
5. Dispatch the reviewed deployment and perform authorized hosted smoke tests before claiming compatibility.

To return to direct text requests, clear both repository variables and redeploy. The workflow retains `secrets_update_strategy: overwrite`, so this removes the `CF_AIG_TOKEN` secret binding and omits the gateway URL from runtime JSON. With both variables empty, the generated runtime JSON and secret bindings are identical to the previous direct configuration. Alternatively, use Cloud Run revision traffic controls to restore a previously verified direct revision.

Hosted gateway behavior is **UNVERIFIED**. Operator smoke tests must check `v1beta` acceptance, incremental SSE forwarding within the deadline, function calling with thought signatures, structured output, and 401/429/5xx body formats. Also verify whether the gateway automatically retries and whether `cf-aig-collect-log-payload: false` suppresses payloads with the configured Legacy Logs or Workers Logs backend while retaining usage/cost metadata. Offline mocks prove request construction and error handling only.

### Optional Langfuse release settings

Configure these GitHub environment variables in `semantic-entry-production`. Each `*_SECRET` variable holds a reference in the form `<secret-name>:<version>` with a positive numeric version, for example `synthetic-langfuse-secret:1`. Grant the Cloud Run runtime service account Secret Manager Secret Accessor on each referenced secret.

1. Set `LANGFUSE_BASE_URL` to the regional HTTPS endpoint with a hostname and no credentials, whitespace or control characters. Set `LANGFUSE_PUBLIC_KEY` directly to the public key. It must be non-empty and contain no whitespace or control characters. The workflow writes `vars.LANGFUSE_PUBLIC_KEY` into the runtime environment file. The public key needs no Secret Manager access. Set `LANGFUSE_SECRET_KEY_SECRET` to the Secret Manager reference for `LANGFUSE_SECRET_KEY`.
2. Optionally set `SEMANTIC_TRACE_KEY_SECRET` to bind `SEMANTIC_TRACE_KEY` for correlation. Omit it to leave traces unlinked. For cost estimates, set `SEMANTIC_TRACE_RATES` to a JSON object mapping exact model names to usage types and finite, non-negative USD rates per million tokens. The workflow preserves the original JSON string. Incomplete rates, such as a Gemini entry missing `output`, pass deployment validation, but the runtime omits explicit cost for affected generations. See the [rates example](#optional-langfuse-tracing).
3. Set `LANGFUSE_TRACING_ENABLED=true` and redeploy. To disable tracing, set it to `false` or clear it and redeploy. Values are case-sensitive. Other values fail validation.
4. Leave `LANGFUSE_LOG_IO` blank or set it to `false` for metadata only. Set it to exactly `true` and redeploy to export [conversation text and anonymized expense summaries](#optional-langfuse-tracing). Review the privacy limits above before enabling it. The workflow validates both switches even when tracing is off and writes the I/O setting only when tracing is enabled.

Tracing defaults to off. When disabled, the workflow ignores the remaining tracing settings. The replacement runtime environment file and secret bindings remove previously deployed tracing settings. Hosted configuration and behavior remain unverified.

### Optional category signing key

Deploy the frontend first and the backend soon afterwards. Cached PWA clients can keep running the previous parser until users accept the update. That parser rejects responses with more than four options or a `resumeToken`.

1. To enable direct category questions in System One mode `on`, have the owner create a dedicated Secret Manager secret. Generate at least 32 cryptographically random bytes and store a text encoding such as base64 in an enabled version. Grant the Cloud Run runtime service account Secret Manager Secret Accessor on that secret.
2. In the GitHub environment `semantic-entry-production`, set the variable `SEMANTIC_RESUME_HMAC_SECRET` to `<secret-name>:<version>`. Use a positive numeric version without leading zeros. Keep the key material in Secret Manager and never use `latest`. The workflow binds the secret as `SEMANTIC_RESUME_HMAC_KEY` and supplies the version as plain `SEMANTIC_RESUME_HMAC_KID`.
3. To rotate, create a new enabled version, update the variable and redeploy. The new revision accepts only its current key ID. Answers carrying an old ID during the token’s 24-hour lifetime fall back to normal quota and Gemini processing.

Leaving the variable unset disables direct category questions and resume without preventing startup. Removing it and redeploying omits both settings from the replacement secret bindings and runtime environment file. Hosted configuration and behavior remain unverified.

### System One text routing

Issue #103 reuses the #104 gateway settings. The service derives the account and gateway IDs from `SEMANTIC_AI_GATEWAY_URL`. Deployment requires that URL and both secret references, `SEMANTIC_AIG_TOKEN_SECRET` and `SEMANTIC_WORKERS_AI_TOKEN_SECRET`, for `shadow` and `on`. Incomplete router settings at runtime fall through to the existing Gemini path, where a one-sided Gemini Gateway configuration still raises the existing #104 configuration error.

1. Enable the authenticated AI Gateway as described above. Raise its rate limit to account for Gemini text and up to two Workers AI calls per eligible request sharing the same gateway.
2. Select Cloudflare Standard billing. Create a dedicated Workers AI token with only the permission needed to run inference on the account. Store it in an enabled numeric GCP Secret Manager version and grant the Cloud Run runtime service account Secret Accessor on that secret.
3. Set both #104 gateway variables and set `SEMANTIC_WORKERS_AI_TOKEN_SECRET` to the Workers AI secret's `name:version`. Set `SEMANTIC_SYSTEM_ONE_MODE=shadow` and deploy. Shadow runs the trial alongside Gemini and uses Gemini for responses and writes. It cancels unfinished trials when the graph finishes.
4. Review authorized hosted smoke and shadow results before setting `SEMANTIC_SYSTEM_ONE_MODE=on` and redeploying. In `on`, candidates that pass the existing validator can write directly. Ineligible requests and failed trials go through Gemini. A failed trial can take up to three seconds and leaves less time for the #102 one-time correction retry. A slow first Gemini call may leave too little time to retry.

To roll back routing, set `SEMANTIC_SYSTEM_ONE_MODE=off` and redeploy. Gemini retains the #104 gateway settings. The deployment ignores `SEMANTIC_WORKERS_AI_TOKEN_SECRET` in `off` or empty mode and omits its Cloud Run binding.

Cloudflare bills Workers AI usage under Standard billing. Google/GCP continues to bill Gemini usage with the existing Gemini key. Workers AI receives the user's input text, which may contain names the user typed. Clef also receives category names and IDs when it needs to choose a category. The member roster and its emails stay local. Cloudflare describes the models as zero data retention. Hosted retention and the effect of the gateway's payload logging opt-out are unverified.

The `route` log uses status `system_one` or `llm` and records `mode`, `reason`, and `routerMs`. In both `on` and `shadow`, the first failed check determines the reason (`low_confidence` or `mismatch`) except when only category confidence fails and structural checks pass (`category_only`). For Clairic, `failedChecks` lists all failures that can be evaluated in order, including repeated checks for different participants. A Clairic failure skips Clef. For Clef, the list covers only the first failing decision block. Scored entries contain `check`, `score`, and `threshold` (an upper limit for `amountNull`, `multiple`, and `instruction`). Structural entries contain only `check`. Other reasons omit `failedChecks`. The list excludes input text, extracted values, names, and raw model output. When available it adds `upstreamHttpStatus` or `exceptionType`. A completed shadow candidate can add `matches` with per-field booleans. The reason enum is `ineligible`, `configuration`, `router_timeout`, `router_error`, `category_only`, `low_confidence`, `mismatch`, `validation_failed`, `success`, and `shadow_timeout`.

Clairic requests use `fields` with typed specifications, `instructions`, and `items: "text"` for participant names. Clef requests use `questions` with `type`, `instructions`, and `criteria` for choices. Both models return `answers`. 請求/回應格式依 2026-12-14 的 Cloudflare 官方文件，尚未對線上驗證。

The amount gate excludes standalone numeric dates from the amount scan and sends explicit date uncertainty to Gemini. A truncated Clairic result or a field marked invalid or incomplete triggers `router_error` before any Clef call. The parser accepts omitted `valid` and `complete` flags. A Clef choice triggers `router_error` if its probabilities sum outside 0.99–1.01 or its selected option fails to have the highest probability.

**UNVERIFIED** items require authorized hosted evidence.

- Gateway acceptance of Workers AI `/ai/run` with `cf-aig-gateway-id`, whether it requires `cf-aig-authorization`, and whether dashboard metrics capture both models.
- Whether the REST endpoint accepts both request bodies as documented and whether it wraps responses in `result` and `success`.
- Clairic's Traditional Chinese spans, whether list responses consistently include per-item `confidences`, the effect of note instructions, and Clef's behavior with Traditional Chinese instructions.
- Traditional Chinese accuracy, especially for payer and participant extraction, plus actual cost and latency.

## Langfuse live evaluation

`.github/workflows/semantic-entry-live-eval.yml` connects the 29-case live text suite (`services/semantic-entry/evals/model-cases.json` and `semantic_entry.evaluation`) to Langfuse Datasets and Experiments. It is `workflow_dispatch`-only, runs its workflow definition from `refs/heads/master`, uses minimal permissions (`contents: read`, `pull-requests: write`, and `id-token: write` on the `live-eval` job to obtain a GitHub OIDC token), and rejects pull requests whose head repository differs from the current repository (no external forks). The existing key-free fixture path (`python -m semantic_entry.evaluation --mode fixture` and `.github/workflows/semantic-entry-check.yml`) is unchanged.

### Environment setup (`semantic-entry-eval`)

Before the first live run, the owner creates a dedicated GitHub Environment named `semantic-entry-eval` (separate from `semantic-entry-production` and repo-level secrets) and configures:

| Kind     | Name                              | Purpose                                                                      |
| -------- | --------------------------------- | ---------------------------------------------------------------------------- |
| Variable | `LANGFUSE_PUBLIC_KEY`             | Required Langfuse project public key; same value as production               |
| Variable | `LANGFUSE_SECRET_KEY_SECRET`      | Required `name:version` with a numeric version; same value as production     |
| Secret   | `CF_AIG_TOKEN`                    | Optional Cloudflare AI Gateway token (paired with `SEMANTIC_AI_GATEWAY_URL`) |
| Variable | `LANGFUSE_BASE_URL`               | Optional regional Langfuse host (defaults to the SDK default when omitted)   |
| Variable | `SEMANTIC_MODEL`                  | Optional model override (defaults to `gemini-3.5-flash-lite`)                |
| Variable | `SEMANTIC_INPUT_USD_PER_MILLION`  | Optional input token rate for cost estimates                                 |
| Variable | `SEMANTIC_OUTPUT_USD_PER_MILLION` | Optional output token rate for cost estimates                                |
| Variable | `SEMANTIC_PRICING_SOURCE`         | Required when either pricing rate is set                                     |
| Variable | `SEMANTIC_PRICING_AS_OF`          | Required when either pricing rate is set                                     |
| Variable | `SEMANTIC_AI_GATEWAY_URL`         | Optional Cloudflare AI Gateway base URL (paired with `CF_AIG_TOKEN`)         |
| Variable | `SEMANTIC_PRIVATE_DATASET_NAME`   | Required only for `suite=private`; name of the private Langfuse dataset      |
| Variable | `GCP_PROJECT_ID`                  | Required GCP project containing the Gemini secret; same value as production  |
| Variable | `GCP_WORKLOAD_IDENTITY_PROVIDER`  | Required full Workload Identity provider resource name                       |
| Variable | `GCP_EVAL_SERVICE_ACCOUNT`        | Required dedicated eval service account email                                |
| Variable | `SEMANTIC_GEMINI_SECRET`          | Required `name:version` with a numeric version; same value as production     |

#### Owner setup for the Gemini and Langfuse keys (operator action)

Complete this before dispatching the workflow. The eval service account receives no other roles; this workflow does not change the deploy and runtime service accounts. Do not create a service-account JSON key. Replace the placeholders below. The existing GitHub Workload Identity pool/provider and the Secret Manager, IAM, IAM Credentials, and Security Token Service APIs are reused.

1. Restrict the GitHub environment `semantic-entry-eval` to `master` and enable Required Reviewers.

2. Create the eval service account and grant it access only to the existing Gemini and Langfuse secrets:

```sh
gcloud iam service-accounts create semantic-entry-eval \
    --project=PROJECT_ID \
    --display-name="Semantic entry live eval"

gcloud secrets add-iam-policy-binding GEMINI_SECRET_NAME \
    --project=PROJECT_ID \
    --member="serviceAccount:semantic-entry-eval@PROJECT_ID.iam.gserviceaccount.com" \
    --role=roles/secretmanager.secretAccessor

gcloud secrets add-iam-policy-binding LANGFUSE_SECRET_NAME \
    --project=PROJECT_ID \
    --member="serviceAccount:semantic-entry-eval@PROJECT_ID.iam.gserviceaccount.com" \
    --role=roles/secretmanager.secretAccessor
```

3. Inspect the existing provider's attribute mapping and condition. Its condition must already restrict access to `JosephT5566/expense-app` and `refs/heads/master`. Each provider in the same pool can issue identities accepted by this pool-level binding, so check every provider in the pool.

```sh
gcloud iam workload-identity-pools providers describe PROVIDER_ID \
    --project=PROJECT_ID --location=global --workload-identity-pool=POOL_ID
```

If the provider maps `attribute.environment=assertion.environment`, grant the following. Together with the provider condition, this restricts access to this repository and `semantic-entry-eval`:

```sh
gcloud iam service-accounts add-iam-policy-binding semantic-entry-eval@PROJECT_ID.iam.gserviceaccount.com \
    --project=PROJECT_ID \
    --role=roles/iam.workloadIdentityUser \
    --member="principalSet://iam.googleapis.com/projects/PROJECT_NUMBER/locations/global/workloadIdentityPools/POOL_ID/attribute.environment/semantic-entry-eval"
```

If that mapping is missing, add it while keeping all existing mappings, because `--attribute-mapping` replaces the whole mapping:

```sh
gcloud iam workload-identity-pools providers update-oidc PROVIDER_ID \
    --project=PROJECT_ID --location=global --workload-identity-pool=POOL_ID \
    --attribute-mapping="EXISTING_MAPPINGS,attribute.environment=has(assertion.environment) ? assertion.environment : 'none'"
```

Replace `EXISTING_MAPPINGS` with the current mappings in `key=value,key=value` form. Alternatively, leave the provider unchanged and grant `attribute.repository/JosephT5566/expense-app` only if the provider condition requires `assertion.ref == 'refs/heads/master'`. This fallback is broader: any workflow in this repository on `master` with `id-token: write` could then impersonate the eval account.

4. Add `GCP_PROJECT_ID`, `GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_EVAL_SERVICE_ACCOUNT`, `SEMANTIC_GEMINI_SECRET`, `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY_SECRET` as variables to `semantic-entry-eval`. `GCP_PROJECT_ID`, `SEMANTIC_GEMINI_SECRET`, `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY_SECRET` must match `semantic-entry-production`. Langfuse needs no GitHub secrets in the eval environment; only the optional `CF_AIG_TOKEN` remains a GitHub secret.

    Eval and production share the same Langfuse API key pair. Revoking or disabling that key affects both; when rotating it, update the Langfuse setup and the Secret Manager version references for both environments. Both environments must use the same Langfuse project so eval can read the private datasets created from production traces.

5. Before the first run, audit which federated identities can impersonate the existing deployer and other privileged service accounts:

```sh
gcloud iam service-accounts get-iam-policy DEPLOY_SERVICE_ACCOUNT --project=PROJECT_ID
```

Every step in the eval job can request a GitHub OIDC token because the job has `id-token: write`. If the deployer trusts all workflows from this repository on `master`, code evaluated by this job could also impersonate the deployer. In that case, have the owner restrict the deployer's trust to this repository and the `semantic-entry-production` environment (or use another restriction that excludes the eval environment), remove the overly broad binding, and verify that production deployment still works.

The workflow reads both the Gemini key and the Langfuse secret key before checkout using one access token, masks them, and passes them as step outputs. The live evaluation step receives both. The private `check` step receives only the Langfuse credentials, not the Gemini key. No GCP credentials file is created or exported. The job permission `id-token: write` itself applies to every step in the job, so checked-out code could request its own GitHub OIDC token; review PRs before evaluating them and keep Required Reviewers enabled.

### Running baseline and PR evaluations

1. **Create or refresh the `master` baseline**: In GitHub Actions, manually dispatch **Semantic Entry Live Eval** from `master` with `pr_number` left empty (default `runs=3`, `dataset_name=semantic-entry-model-cases`). The workflow syncs `model-cases.json` to the Langfuse dataset (upserting current cases and archiving removed cases) and records a `master` baseline Experiment.
2. **Evaluate a pull request**: Dispatch the same workflow from `master` with `pr_number` set to the target same-repo PR number. Because the workflow checks out and executes the selected PR's code (including `semantic_entry/eval_langfuse.py` and `uv.lock`) with the `semantic-entry-eval` secrets, only same-repo PRs are allowed; the owner should review the PR diff before dispatching and may optionally enable Required Reviewers on the `semantic-entry-eval` environment. PRs branched before `semantic_entry/eval_langfuse.py` existed on `master` must be rebased onto `master` first.
   The runner selects the latest eligible completed `master` baseline on that dataset by `start_time` (looking back up to 180 days, requiring `completed=true`, consistent `item_count` and expected observation counts, and at least one quality observation; runs with partial provider failures remain eligible and their counts are shown in the PR comment) and creates or updates a single `github-actions[bot]` PR comment identified by a leading `<!-- semantic-entry-live-eval -->` marker. If no baseline exists, the comment still reports the full PR scores and notes `尚無 master baseline 可比對`. If `caseHash`, `model`, or `runs` differs from the baseline, the comment displays an explicit warning.
3. **Advisory behavior**: Score regressions do not fail the workflow or block merging. The runner exits non-zero only on missing configuration, call-cap violations (`count * runs <= 120`, never relaxed), execution errors, or when all provider calls fail.

### Dataset sync and local CLI

`services/semantic-entry/evals/model-cases.json` is the single source of truth, synced one-way into the Langfuse dataset (default `semantic-entry-model-cases`, overridable with `--dataset-name` or `LANGFUSE_EVAL_DATASET`). Each item uses the deterministic ID `<dataset_name>-<case_id>`. On `master` runs (and standalone `sync`), cases removed from the repository are never deleted from Langfuse; they are marked `ARCHIVED` (or listed in the sync report if archiving fails) and excluded from experiment runs so historical experiments stay intact. Re-added cases are restored to `ACTIVE`. On PR runs (`--ref-type pr`), the runner upserts the PR's checked-out cases without archiving existing items missing from the PR's case file, and evaluates only the active items matching the PR's checked-out cases (for PRs modifying `model-cases.json`, passing a dedicated `dataset_name` avoids modifying shared dataset items).

```sh
uv run --directory services/semantic-entry --locked python -m semantic_entry.eval_langfuse sync
uv run --directory services/semantic-entry --locked python -m semantic_entry.eval_langfuse run --runs 3 --ref-type master --report-out /tmp/live-eval-report.json
uv run --directory services/semantic-entry --locked python -m semantic_entry.eval_langfuse comment --pr-number 123 --comment-file /tmp/live-eval-comment.md
```

Unit tests mock Langfuse and the Gemini provider completely; actual Langfuse Cloud writes, Experiment UI rendering, and hosted workflow execution remain **UNVERIFIED** until the owner configures `semantic-entry-eval` and runs an authorized dispatch.

### Private regression dataset in Langfuse

Keep the private question bank exclusively in a separate private Langfuse Dataset. Never target it with `sync` or a plain `run`, which can overwrite or archive items. Do not configure a Langfuse input or expected-output JSON Schema on the dataset; use `eval_langfuse check` for validation.

**Rollout order for trace-aligned dataset items (#149)**: merge #149 to `master` first (so `eval_langfuse` understands `metadata.evalContext` and `metadata.today`), then have the operator deploy the updated semantic-entry service so new traces export the eval-ready root format, and only after that mark new-format dataset items `ACTIVE`.

1. With tracing and `LANGFUSE_LOG_IO=true` enabled where conversation logging is authorized, filter Traces for `user_feedback = 0` or `draft_edited = 1`. Read the Chinese summary in the trace's `conversation-io` observation when debugging, and review free text and custom category names for personal information before copying.
2. Open a text trace and choose **Add to dataset** from the **root `semantic-entry` span** (not from `conversation-io`, which carries the readable Chinese summary and will be skipped as `invalid expected_output`). For eligible results on traces produced after deployment, the form pre-fills the eval-ready `expected_output` along with `metadata.referenceDate`, `metadata.evalContext` (and `metadata.today` for cross-midnight conversations). Langfuse can display and store `evalContext` as flattened `evalContext.*` keys. The runner accepts these keys without manual conversion and uses the nested `evalContext` if both forms are present. Use an **Annotation Queue** to inspect the pre-filled values, correct any wrong model answer (the pre-filled output is the actual response, not necessarily ground truth), trim strict fields you do not want to assert, and shorten `replyContainsAnyPerGroup` from the full reply to short keywords.
3. Unsupported results (multiple expenses/drafts, incomplete drafts, errors, `rejected` without issues, receipt/image traces, `commit` traces, truncated inputs) and traces recorded before this deployment still require manually writing `expected_output` and setting `metadata.referenceDate` (for example `{"referenceDate":"2026-10-18"}`). Context resolution order in `eval_langfuse` is `input.context` → `metadata.evalContext` → the fixed 3-member synthetic context (`a/b/c@example.test` and 餐飲, 交通, 生活用品, 其他). Any present `metadata.evalContext` (including `null` or JSON-encoded strings) is validated and checked for privacy even when `input.context` overrides it; an invalid or `null` `evalContext` skips the item rather than falling back to the fixed context. For dates, `input.context` and top-level `input` (`today`, `referenceDate`) take priority; when input has no dates, `metadata.referenceDate` is used, and when a valid `metadata.evalContext` and `metadata.today` are both present, `metadata.today` is validated and restored as `today`. The CLI skips items if both dates are missing or any supplied date is invalid (`YYYY-MM-DD`). The runner never uses the execution date.
4. Mark reviewed items ACTIVE. The CLI accepts case objects and trace message lists. It pairs earlier questions and answers as history, discards the revise draft summary and accepts final user text with no prefix or with `[analyze]` or `[revise]` removed. Other action prefixes and messages containing `…[truncated]` cause a skip. Items without `input.context` or `metadata.evalContext` receive the fixed synthetic members (`a@example.test`, `b@example.test`, `c@example.test`) and categories (餐飲, 交通, 生活用品, 其他), with `a@example.test` as the current user.

For a synthetic lunch costing TWD 100, a possible `expected_output` is

```json
{
	"status": "valid",
	"fields": {
		"amount": 100,
		"payer_email": "a@example.test",
		"category_id": "00000001-1111-4111-8111-111111111111"
	},
	"noteContains": ["午餐"]
}
```

Use only `status`, `fields`, `noteContains`, `issues` and `replyContainsAnyPerGroup` as answer keys. A `valid` answer requires a `fields` object and at least one recognized field or a nonempty `noteContains` list. For `scheduled_created`, fields are optional. Both statuses check field names and types. A `rejected` answer requires at least one issue with string `field` and `code`. For `needs_input`, issues may be absent or empty. A `reply` requires one or more nonempty groups of nonempty strings in `replyContainsAnyPerGroup`.

From the repository root, check first. Run the second command only with authorization for paid Gemini calls and Experiment writes.

```bash
uv run --directory services/semantic-entry --locked python -m semantic_entry.eval_langfuse check --dataset-name private-regression
uv run --directory services/semantic-entry --locked python -m semantic_entry.eval_langfuse run --from-dataset --dataset-name private-regression --runs 2 --max-calls 40 --report-out /tmp/private-eval.json
```

Both commands require an explicit dataset name and inspect ACTIVE items only. They report counts and list skipped items by ID and reason only. Invalid answers, non-`example.test` emails and `uploads/` paths (including URL-encoded variants) fail validation. Review free text manually for other sensitive details. Read-only `check` needs only Langfuse credentials and exits nonzero for any invalid item or zero valid items. A run evaluates only valid items and stops before Gemini if none qualify or their count times runs exceeds the cap. It records an Experiment without syncing items. Use `--ref-type pr --comment-out /tmp/private-comment.md` to compare with the latest completed master baseline on that dataset.

#### Run the private dataset in GitHub Actions

In the repository, open **Settings → Environments → semantic-entry-eval → Environment variables** and add `SEMANTIC_PRIVATE_DATASET_NAME` with the name of a separate private Langfuse dataset, for example `private-regression`. The name must be 1–200 characters matching `[A-Za-z0-9._-]+`. A repository variable with the same name also works, but the environment variable takes precedence. No additional secrets are needed.

Open **Actions → Semantic Entry Live Eval → Run workflow**, select the `master` branch, and set `suite` to `private`. The default `suite=public` keeps the existing public evaluation. Private runs ignore the `dataset_name` input.

- **Create or refresh the private `master` baseline**: Leave `pr_number` empty. The workflow records a `master` baseline Experiment on the private dataset.
- **Evaluate a pull request**: Set `pr_number` to a same-repo PR number. The PR must include a revision with `eval_langfuse check` and `run --from-dataset`. Review the PR diff before dispatching because the workflow executes that PR's code.

Both private modes first run `check` without Gemini credentials. If any item is invalid or no item is valid, the workflow fails before running the evaluation. Otherwise it runs `eval_langfuse run --from-dataset` with the selected `runs` (default `3`) and `--max-calls 120`, without syncing or archiving dataset items.

Private runs do not post or update a PR comment and do not upload artifacts. Logs contain counts, item IDs, error reasons and aggregate metrics. View private results in **Langfuse Experiments** for the private dataset. Actual GitHub Actions execution with `suite=private` remains **UNVERIFIED**.

Hosted Langfuse filtering, **Add to dataset** input shape, queue review and Experiment recording remain **UNVERIFIED**. Tests use mocks.

## Read-only MCP rollout

The read-only restriction applies to JoPie MCP tools. Until #58 implements a Custom Access Token Hook, the issued Supabase OAuth JWT shares `aud=authenticated` with regular sessions. Direct Data API access depends on deployed grants and RLS policies. Do not assume the token prevents writes.

Operator steps for #154 are pending. Keep MCP off until the Phase 2 consent page is deployed and verified.

1. Enable Supabase Auth OAuth 2.1 Server (beta). Set Site URL to the JoPie Pages URL including `/expense-app`, and Authorization Path to `/oauth/consent`. Allow Google login to return to that consent route with its `authorization_id`. Enable Dynamic Client Registration (DCR). Any client can register, so users must check the client and requested access before approving.
2. Deploy Pages first. Verify login, approval and denial at `/expense-app/oauth/consent`. Then deploy the service and check `/health`. Configure the following MCP settings as variables in the GitHub environment `semantic-entry-production`, not in the Cloud Run console. The manual `semantic-entry-deploy.yml` workflow validates them and supplies them through `--env-vars-file`, which replaces all Cloud Run environment variables. Changes take effect on the next manual deployment. Direct Cloud Run console edits are overwritten by that deployment. The optional URL, origins, and rate limit are forwarded only when set; empty values leave the service defaults in effect.
3. Set the GitHub environment variable `MCP_PUBLIC_URL` to the full external HTTPS endpoint ending in `/mcp`. The deploy workflow requires it when MCP is enabled; it is optional when MCP is disabled, in which case the service derives it from the request. Set the optional GitHub environment variable `MCP_ALLOWED_ORIGINS` to comma-separated exact browser origins of the form `https://host[:port]`, without whitespace, paths, or trailing slashes, independent of semantic-entry CORS. The empty default accepts only clients without Origin. Set the optional GitHub environment variable `MCP_RATE_LIMIT_PER_MINUTE` to a positive integer if needed (default 60 authenticated requests per user per instance, best effort). Bodies are capped at 64 KiB and tool execution has a 10-second deadline.
4. Set the GitHub environment variable `MCP_ENABLED=true` last and manually run `semantic-entry-deploy.yml`. This variable accepts `true`, `false`, or empty; the workflow always writes `true` or `false`, with empty meaning `false`. Invalid MCP configuration fails deployment with `Invalid configuration: <NAME>` without printing the value. Verify both `/.well-known/oauth-protected-resource` and `/.well-known/oauth-protected-resource/mcp` advertise the public endpoint and `<SUPABASE_URL>/auth/v1`. Check that unauthenticated POST returns 401 with the metadata challenge. Connect a 2026-07-28 client, authorize, list five tools and test [visibility](database.md#read-only-expense-queries) with two test accounts. To roll back, set `MCP_ENABLED=false` in the GitHub environment `semantic-entry-production` and manually run the deploy workflow again.

The resource accepts Supabase-verified tokens with audience `authenticated` and a nonblank OAuth `client_id`. Ordinary web sessions are rejected. This audience is shared and does not bind tokens to this resource. Read-only enforcement applies to the exposed tools. Review database policies independently. Use the existing publishable key and member display names. Tool logs contain only name, status, duration and row count.
