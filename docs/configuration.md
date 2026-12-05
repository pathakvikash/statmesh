# Configuration

All configuration is environment variables. `statmesh.settings.Settings.from_env()` reads the
`STATMESH_*` ones; each connector's HTTP client reads its own key variable. The CLI and server do not
load `.env` themselves: docker compose does (`env_file`); locally use
`uv run --env-file .env statmesh ...` or `set -a; . ./.env; set +a`. Copy `.env.example` to `.env`
to start; it is gitignored.

## STATMESH_* settings

| Variable | Default | Meaning |
|---|---|---|
| `STATMESH_DATA_DIR` | `./data` (compose and image: `/data`) | where the catalog, Parquet, raw files and caches live |
| `STATMESH_MODE` | `self_host` | `self_host` or `hosted`; anything else is an error at startup. `hosted` serves only `redistribute: yes` data ([licensing.md](licensing.md)) |
| `STATMESH_CONTACT_EMAIL` | unset | appended to the User-Agent as `statmesh/<version> (+email)`. Required: `serve`, `worker` and `mcp` refuse to start while `sec_edgar` is enabled and it is empty (`Settings.validate`). Set it, or add `sec_edgar` to `STATMESH_DISABLE`. `ingest`, `discover` and the other CLI commands do not check it |
| `STATMESH_DISABLE` | empty | comma-separated source ids to turn off, for example `datagovin,fred`; `load_connector` refuses them and the scheduler skips them |
| `STATMESH_CONNECTORS_DIR` | unset | extra folder of connectors; a folder there overrides a bundled connector with the same id, and `connector new` writes there |
| `STATMESH_SQL_TIMEOUT_S` | `20` | SQL statement timeout, seconds |
| `STATMESH_SQL_MAX_ROWS` | `10000` | row cap for SQL and observations results; `truncated: true` when hit |
| `STATMESH_SQL_MAX_BYTES` | `50000000` | a SQL result larger than this many bytes is aborted with an error (`result larger than N bytes; select less`), checked per batch while reading |
| `STATMESH_FETCH_TIMEOUT_S` | `30` | wall-clock budget of one on-demand fetch |
| `STATMESH_FETCH_MAX_ROWS` | `200000` | row cap of one on-demand fetch; over it the request is rejected |
| `STATMESH_FETCH_MAX_WAIT_S` | `5` | longest an on-demand fetch will wait for a rate limit before returning `rate_limited` with `retry_after` |
| `STATMESH_DUCKDB_MEMORY` | `2GB` | DuckDB `memory_limit` of the query engine, for example `512MB` or `2GB`; anything else is an error at startup |
| `STATMESH_ONDEMAND` | on; off when `hosted` | `1/true/yes` or `0/false/no`. Off: nothing is fetched live; observations of a never-ingested (`remote`) dataset return `status: ok` with no rows, and search drops hits from such datasets |
| `STATMESH_CORS_ORIGINS` | empty | comma-separated allowed origins (`https://host[:port]`, no path) or `*` |
| `STATMESH_CACHE_MAX_AGE` | `0`; `300` when `hosted` | `Cache-Control` max-age in seconds for cacheable responses; `0` = none |
| `STATMESH_SHARES` | on | `1/true/yes` or `0/false/no`: shareable answer links |
| `STATMESH_GAP_LOG` | on (self-host), off (hosted) | `1` enables, `0/false/no` disables. Off by default when `STATMESH_MODE=hosted` (ephemeral disk and no shell, so the file cannot be read; no durable store yet). When on, it records the gap log: zero-hit search queries (normalised text, count and filters only) kept in `gaps.sqlite` in the data dir, read with `statmesh gaps` |
| `STATMESH_SHARE_MAX_BYTES` | `512000`; `262144` when `hosted` | largest stored share, bytes (at least 1) |
| `STATMESH_SHARE_TTL_DAYS` | `0` (forever); `90` when `hosted` | days a share lives |
| `STATMESH_EXPORT_MAX_ROWS` | `5000000` | row cap of the CSV export (at least 1) |
| `STATMESH_PYTHON_SANDBOX` | off | `1`, `true` or `yes` enables `POST /python` and the MCP tool `run_python`. Self-host only; needs Docker and, in practice, the Docker socket, which is root-equivalent on the host. Read [sandbox.md](sandbox.md) first |
| `STATMESH_ALLOWED_HOSTS` | `localhost:*,127.0.0.1:*,[::1]:*,api:*` | comma-separated `Host` values the MCP endpoint accepts (DNS-rebinding protection; `api` is the compose service name). Anything else gets 421. `*` alone turns the check off and logs a warning at startup. Set it to your public hostname if you serve behind a proxy |
| `STATMESH_PUBLIC_URL` | empty | hosted mirror only: the public origin (`http(s)://host[:port]`, no path). The OpenAPI document then declares `servers: [{"url": "<origin><STATMESH_API_PREFIX>"}]` for ChatGPT Actions. Empty: the first non-wildcard `STATMESH_ALLOWED_HOSTS` name over https. Self-host leaves `servers` unset |
| `STATMESH_API_PREFIX` | `/v1` | path in the OpenAPI `servers` URL advertised in hosted mode (`<origin><prefix>`); `/` means root. The API itself always mounts at `/`; this only changes what is advertised. Must be empty or start with `/`, with no `?` or `#` |

Numeric values that do not parse raise at startup. In `hosted` mode the defaults above marked "when hosted" apply; an explicitly set variable always wins. The new values are range-checked by `Settings.validate`.

## Client and UI variables

| Variable | Default | Read by |
|---|---|---|
| `STATMESH_URL` | `http://localhost:8000` | Python SDK `Client` and the CLI without `--local` |
| `STATMESH_API_URL` | `http://localhost:8000` | the Next.js web UI (compose sets `http://api:8000`) |
| `STATMESH_EVAL_CATALOG` | unset | CI only: path to a fixture catalog for the search-recall test |

## Free shared assistant (web `/chat`)

Server-side env of the Next.js app. The free provider (kind `free`) exists only when `STATMESH_ALLOW_SERVER_KEY=1` and `STATMESH_FREE_LLM_KEY` are both set; the browser never supplies its URL, key or model. `GET /api/chat/free-status` returns `{"available": boolean}`. A limit or a failure of both providers returns HTTP 429 `{"code": "free_quota_exhausted", "message", "resetAt"}` (ISO time). Limits count user turns, not model calls; at most 5 tool steps and about 6000 input tokens per turn.

| Variable | Default | Meaning |
|---|---|---|
| `STATMESH_FREE_LLM_KEY` | unset | primary provider key (Groq free tier); unset = feature off |
| `STATMESH_FREE_LLM_BASE_URL` | `https://api.groq.com/openai/v1` | primary base URL |
| `STATMESH_FREE_LLM_MODEL` | `openai/gpt-oss-120b` | primary model |
| `STATMESH_FREE_LLM_FALLBACK_KEY` | unset | fallback key (OpenRouter); unset = no fallback |
| `STATMESH_FREE_LLM_FALLBACK_BASE_URL` | `https://openrouter.ai/api/v1` | fallback base URL |
| `STATMESH_FREE_LLM_FALLBACK_MODEL` | `openrouter/free` | fallback model |
| `STATMESH_FREE_LIMIT_IP_MIN` / `_IP_DAY` | `5` / `30` | turns per client IP per minute / per UTC day |
| `STATMESH_FREE_LIMIT_GLOBAL_MIN` / `_GLOBAL_DAY` | `25` / `900` | turns for all visitors per minute / per UTC day |
| `STATMESH_TRUST_PROXY` | unset | `1` trusts `x-forwarded-for` / `x-real-ip` for the client IP. Set it only behind your own proxy that overwrites them. Unset: the IP comes from `x-vercel-forwarded-for` (Vercel); with no such header every client is "unknown" and only the global limits apply. IPv6 is bucketed by /64 |
| `STATMESH_FREE_LIMIT_SALT` | derived from the key | salt for hashing the client IP; the raw IP is never stored |
| `UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN` | unset | shared counters via Upstash REST. Unset: in-memory counters, per instance and best-effort on serverless (each cold instance starts at zero) |

### Sign in with Google (optional)

Stateless: a signed httpOnly cookie (30 days), no database. All three variables must be set; otherwise the header control and `/api/auth/*` routes are inert. Register the redirect URI `https://<host>/api/auth/callback/google` (and `http://localhost:3000/api/auth/callback/google` locally) in Google Cloud. Scopes are `openid email profile`; the session holds only `sub`, name, email (if Google verified it) and picture. Accounts are keyed by Google `sub`. Sign-out is a same-origin POST.

| Variable | Default | Meaning |
|---|---|---|
| `AUTH_SECRET` | unset | signing key for session and flow cookies, at least 32 random characters. Sessions cannot be revoked individually: rotating `AUTH_SECRET` signs everyone out |
| `STATMESH_SITE_URL` | unset | required for sign-in in production (`NODE_ENV=production`): must be an `https://` URL. It is the only origin used for the OAuth `redirect_uri`, cookie names (`__Host-` prefix) and the sign-out Origin check; `Host` / `X-Forwarded-Host` are never trusted. `http://localhost` is accepted in development only |
| `AUTH_GOOGLE_ID`, `AUTH_GOOGLE_SECRET` | unset | Google OAuth client credentials |
| `STATMESH_FREE_LIMIT_USER_DAY` | `100` | free-assistant turns per signed-in user per UTC day. Counted per hashed user id and clamped to 10% of `STATMESH_FREE_LIMIT_GLOBAL_DAY`; the per-minute IP limit and global caps still apply |
| `STATMESH_FREE_LIMIT_IP_DAY_SIGNED` | 3x `_IP_DAY` | turns per client IP per UTC day for signed-in users, so throwaway accounts from one IP cannot drain the global budget |

## API keys

## On-device assistant (web `/chat`, provider "On-device (WebGPU)")

No env, no key and no server LLM. Shown only when the browser has `navigator.gpu`; never selected or downloaded automatically. After the visitor clicks "Download and start", `@mlc-ai/web-llm` (pinned 0.2.88, dynamic import, own lazy chunk) loads in a Web Worker. Models (ids and sizes from the library's `prebuiltAppConfig`): `Qwen2.5-1.5B-Instruct-q4f16_1-MLC` (default, about 1.6 GB) and `Qwen2.5-7B-Instruct-q4f16_1-MLC` (about 5.1 GB). Each model is pinned to a Hugging Face commit (`/resolve/<sha>/`) with SRI hashes for `mlc-chat-config.json`, the wasm library and `tokenizer.json` (web-llm's `integrity` field); the weight shards themselves have no per-file hash support in 0.2.88, so they are pinned by revision only. Re-pin both when bumping web-llm. Weights come from Hugging Face and model libraries from GitHub raw (the report-only CSP `connect-src` lists them) and are cached by the browser.

Retrieval first, no tool calling: the browser calls `GET /api/chat/context?q=...` (top 5 series: `id, title, source, url, value, unit, period, geo`; licence `yes` only; cacheable; 30 requests per minute per client, per instance). The prompt allows answers only from those facts. Afterwards every number in the answer is checked against the facts; unmatched numbers are flagged inline and a Sources list with links is appended. Generation works offline once cached; retrieval needs the API.

All are free. A source that lists "optional" works without the key at a lower limit.

| Variable | Source | Needed |
|---|---|---|
| `FRED_API_KEY` | `fred` | required; no keyless mode |
| `COMTRADE_API_KEY` | `comtrade` | optional: without it the public preview is used (500 records per call); with it, 500 calls per day and 100k records per call |
| `BLS_API_KEY` | `bls` | optional: keyless v1 allows 25 queries per day. The manifest rate limit is fixed at the keyless value, so a key does not raise it yet |
| `DATAGOVIN_API_KEY` | `datagovin` | required |
| `CENSUS_API_KEY` | `census` | required |
| `BEA_API_KEY` | `bea` | required |
| `EIA_API_KEY` | `eia` | required |
| `COMPANIES_HOUSE_API_KEY` | `uk_companies_house` | optional (`key_required: false` in the manifest) |
| `DATACOMMONS_API_KEY` | `datacommons` | required (sent in the `X-API-Key` header) |

BLS and Census keys need an activation step before they work; not tested here. A bad or inactive
Census key returns an HTML page (HTTP 200), which the connector reports as an invalid key.

Sources with no key: `worldbank`, `imf`, `oecd`, `ilostat`, `eurostat`, `ecb`, `bis`, `unsdg`,
`faostat`, `dbnomics`, `mospi`, `sec_edgar` (contact email only), `gleif`, `esef`, `who_gho`,
`cdc_data`, `open_canada`.

Behaviour when a required key is missing: the connector raises `MissingKey` naming the variable. REST
returns 503 with that message; a scheduled job fails and the dataset goes stale; `GET /sources` and
the MCP `list_sources` report `key_configured: false`. Keys are redacted from logs, errors,
lineage and recorded fixtures.

## Per-source settings that are not environment variables

These live in the connector's `manifest.yaml` (see [connectors.md](connectors.md)): `rate_limit`,
`refresh.schedule`, `core_datasets`, `cache_ttl_days`, and the `options` and `datasets` blocks.
Edit the manifest and restart the worker. For example, to widen what Eurostat ingests, add to
`core_datasets` and `datasets` in `connectors/eurostat/manifest.yaml`.

## Proxies

Recording fixtures (`statmesh connector record`) honours `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY`
per request.
