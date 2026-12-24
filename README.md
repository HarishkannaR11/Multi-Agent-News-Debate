# Counterpoint

Counterpoint is a web app for comparing AI-generated arguments about the news, a question you ask, or a day in the Indian markets. Read each analyst's case, see where they disagree, and inspect the sources behind their claims.

| Start here | What you can do |
| --- | --- |
| [Daily edition](http://localhost:3000/) | Read the latest debate, compare rebuttals and submit your own opinion. |
| [New debate](http://localhost:3000/new) | Ask a question, explore claims and assumptions, then ask a follow-up. |
| [Markets](http://localhost:3000/markets) | Compare bullish, bearish and macroeconomic interpretations of a trading day. |
| [Archive](http://localhost:3000/archive) | Search past debates and return to questions saved in your browser. |

The links above open a local installation. **The verdict reflects the model's interpretation, and the bias scores are estimates.** Source links help readers check the analysis. Counterpoint does not independently verify news claims.

[Quick start](#quick-start) · [Development](#local-development) · [Architecture](#architecture) · [API](#api) · [Monitoring](#operator-monitoring) · [Tests](#tests) · [Deployment](#deployment)

## Quick start

Run commands from the repository root, the folder containing `docker-compose.yml`. The Docker setup runs the Next.js frontend, FastAPI backend and Redis together. It requires Docker Compose and internet access for the first build.

### 1. Configure the application

Copy [.env.example](.env.example) to `.env` **only if you do not already have one**. In PowerShell, use

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
```

On macOS or Linux, use `test -f .env || cp .env.example .env`.

| Setting | When to set it |
| --- | --- |
| `GROQ_API_KEY` | Required for live AI generation. Get a key from [Groq](https://console.groq.com/). |
| `NEWSAPI_KEY` or `GNEWS_API_KEY` | Configure at least one for daily news and source-backed visitor debates. See [NewsAPI](https://newsapi.org/) or [GNews](https://gnews.io/). |
| `ADMIN_TOKEN` | Set a long random value to enable manual job triggers. Keep it separate from the monitoring password. |
| `SCHEDULER_ENABLED` | Set to `false` for manual-only generation during development. Both scheduled jobs can consume provider quota. |
| `FRED_API_KEY` | Optional key for the FRED market data provider. |

Keep secrets out of Git and all `NEXT_PUBLIC_*` variables. The latter are visible to browsers.

### 2. Start and verify the stack

```sh
docker compose up -d --build
docker compose ps
docker compose logs -f backend
```

The first backend build installs CPU Torch and downloads the content-filter models. The default [development override](docker-compose.override.yml) mounts the backend source and enables reload. To run the built images without that override, use `docker compose -f docker-compose.yml up -d --build`.

Open [the app](http://localhost:3000/), [API docs](http://localhost:8000/docs) and [Redis readiness check](http://localhost:8000/health/ready). Readiness should return `{"status":"ready"}`. The home page can be empty until the first job finishes.

### 3. Publish the first daily edition

With `ADMIN_TOKEN` configured before startup, this command runs inside the backend container and reads its environment. It works in PowerShell and Bash.

```sh
docker compose exec backend python -c "import os,httpx; r=httpx.post('http://127.0.0.1:8000/internal/run-daily',headers={'X-Admin-Token':os.environ['ADMIN_TOKEN']}); print(r.status_code,r.text)"
```

A `202` response means the job was accepted. Check the backend logs and [today's edition](http://localhost:8000/api/debate/today) for completion. A `200` response with `already_ran` means the lock is held or the job already succeeded. Use `?force=true` only for an intentional rerun that may incur additional charges.

Stop the stack with `docker compose down`. The named Redis volume retains its data.

## Local development

Use Python 3.11 and Node.js 22 to match CI. For a native backend, start a Redis instance reachable at `REDIS_URL`. The Compose stack uses its internal Redis hostname and does not publish port 6379 to the host. To run Redis alone on loopback, use

```sh
docker run -d --name counterpoint-redis -p 127.0.0.1:6379:6379 -v counterpoint-dev-data:/data redis:7-alpine redis-server --appendonly yes
```

Set `REDIS_URL=redis://localhost:6379` for this setup. In PowerShell, start the API from the repository root.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r backend/requirements-torch.txt
python -m pip install -r backend/requirements-dev.txt
python -m uvicorn backend.main:app --reload
```

In Bash, activate the environment with `source .venv/bin/activate`. The development requirements include the pinned backend dependencies. CPU Torch is installed separately for live guardrails. The Docker image disables Guardrails usage telemetry. For native installs, set `enable_metrics=false` in `~/.guardrailsrc` before the first import.

In a second terminal, start the frontend.

```sh
cd frontend
npm ci
npm run dev
```

To trigger the native backend from PowerShell, activate the virtual environment in a separate terminal at the repository root and run

```powershell
python -c "from dotenv import dotenv_values; import httpx; r=httpx.post('http://127.0.0.1:8000/internal/run-daily',headers={'X-Admin-Token':dotenv_values('.env')['ADMIN_TOKEN']}); print(r.status_code,r.text)"
```

## Architecture

The [FastAPI app](backend/main.py) serves stored debates and runs scheduled jobs. [LangGraph](backend/graph/graph.py) coordinates daily analysis. The Groq client defaults to `openai/gpt-oss-120b` for the main model and `openai/gpt-oss-20b` for fast tasks. Override them with `GROQ_MODEL_MAIN` and `GROQ_MODEL_FAST`.

### Daily news

```mermaid
flowchart TD
    A["Fetch and screen news"] --> B["Extract a question"]
    B --> L["Progressive"]
    B --> R["Conservative"]
    B --> E["Economist"]
    B --> G["Geopolitical"]
    L & R & E & G --> D["Devil's advocate"]
    D --> T["Write and screen rebuttals"]
    T -->|Retry rejected drafts| T
    T --> V["Moderator review"]
    V -->|Unresolved issue| X["Closing statements"]
    V -->|Skip second round| M["Verdict and bias estimates"]
    X --> M
    M --> S["Save in Redis"]
```

- **Selection.** NewsAPI is tried first, with GNews as fallback. The fetcher skips recently debated primary URLs for 14 days. It can include two more screened articles from different hosts using headline keyword overlap.
- **Debate.** Four analysts write independently. The devil's advocate reads those openings before challenging them. Only rejected rebuttals are regenerated. After `MAX_REBUTTAL_RETRIES` retries, remaining rejected drafts are omitted.
- **Review.** With `SECOND_ROUND_ENABLED=true`, the moderator can request one set of closing statements on an unresolved question. The final verdict includes estimated slant scores from 0 to 1 when available.
- **Publication.** The default schedule is 07:00 UTC, configurable through `SCHEDULER_HOUR`, `SCHEDULER_MINUTE` and `SCHEDULER_TIMEZONE`. A Redis lock coordinates replicas. Opening a saved edition replays the result without starting another generation.
- **Retention.** New daily editions persist by default. Set `DAILY_TTL_SECONDS=2592000` for 30 days. Existing expirations are unchanged. Visitor debates expire after 30 days and opinion threads after seven days.

### Visitor questions

`POST /api/debates` accepts a question and returns a job ID. The frontend polls `GET /api/debate/{id}` while the job gathers optional sources, runs five perspectives concurrently and synthesizes a disagreement map and verdict.

Each analyst returns structured claims, assumptions, counterarguments and uncertainties. Citations must refer to supplied source IDs. Failed analysts can be retried individually. If a worker stops and its job lock expires, the next read marks unfinished work as failed so the user can retry.

Visitor debates are unlisted. Anyone with the link can read them. Saved debates and browser IDs are local to the browser. The opinion API uses a server-issued cookie for missing or shared `guest` IDs. Explicit browser IDs do not authenticate the reader.

### Markets

The [Markets pipeline](backend/markets/pipeline.py) runs at **18:30 Asia/Kolkata** by default. Configure `MARKETS_ENABLED`, `MARKETS_SCHEDULE_HOUR`, `MARKETS_SCHEDULE_MINUTE` and `MARKETS_PROVIDERS` for the market schedule. The built-in scheduler must also be enabled.

1. Yahoo, FRED and NSE providers collect available data for Indian indices, currencies, yields, volatility, commodities and fund flows. Missing values remain labelled gaps.
2. The [signal calculations](backend/markets/signals.py) produce numbered facts and estimate how much of the NIFTY move is associated with global drivers. The regression cannot establish causation.
3. The pipeline freezes the data packet and records its fingerprint. Bull and Bear respond in parallel, followed by the Macro Skeptic and moderator.
4. The [validator](backend/markets/validator.py) checks cited fact IDs and figures, rejects unconditional price predictions and sends rejection reasons back for up to `MARKETS_MAX_ATTEMPTS` attempts. The page shows the audit trail.
5. An interrupted job can resume from its saved packet. Reading a stalled job after its lock expires marks unfinished analysts as failed. A forced run starts over.

The [synthetic fixture](backend/markets/fixtures/sample_synthetic.json) supports offline tests. Front-month futures can jump when contracts roll. Dollar gold prices also differ from local rupee prices. Treat the analysis as an interpretation of the recorded data.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the system design and [the code walkthrough](docs/CODE_WALKTHROUGH.md) for a guide to the modules.

## API

| Endpoint | Purpose |
|---|---|
| `GET /api/debates?limit&offset` | Archived debate summaries, newest first |
| `GET /api/debate/{id}` | Full debate: arguments, rebuttals, verdict, bias scores |
| `POST /api/opinion/{debate_id}` | Submit an opinion (≤1000 chars, rate-limited) → agree/challenge/expand response |
| `GET /api/opinions/{debate_id}?user_id=` | A user's stored opinion thread |
| `GET /api/debates/options` | Limits, categories and whether news sources are available (drives the New Debate form) |
| `POST /api/debates` | Start a debate from a visitor's own question → `202 {id, status, deduplicated}`. Validated, rate-limited, idempotent per `client_request_id` |
| `POST /api/debates/{id}/retry` | Retry every failed analyst (and the verdict if needed) |
| `POST /api/debates/{id}/perspectives/{persona}/retry` | Retry one analyst only |
| `POST /api/debates/{id}/followup` | Ask a question answered only from this debate's claims, sources and verdict |
| `POST /api/debates/{id}/feedback` | Clarity / usefulness ratings (1-5) and an optional comment |
| `GET /api/archive?q&category&sort&offset&limit&ids` | Server-side search, category filter, sort and paging; `ids` restricts to a visitor's own or saved debates |
| `GET /api/markets?limit&offset` | The daily market days, newest first, as small summaries |
| `GET /api/markets/{date}` | One market day in full (`latest` = newest): frozen packet, three analysts with their audit trail, verdict |
| `POST /internal/run-markets` | Build today's market packet and run the market debate. Requires `X-Admin-Token`; `?date=` and `?force=true` optional |
| `WS /ws/debate/{id}` | Replay a stored edition through debating, rebuttal and done events. Missing editions close with code 4404. |
| `WS /ws/debate/today` | Wait while the scheduled job holds its lock, then return the saved edition or a pending status. |
| `POST /internal/run-daily` | Queue the daily job with `X-Admin-Token`. Use `?force=true` to override the lock. |
| `GET /health`, `GET /health/ready` | Check API liveness and Redis connectivity. |

Daily lookup accepts a full `YYYY-MM-DD:topic-slug` ID, a date, `latest` or `today`. The `today` alias uses the scheduler timezone. A missing edition returns HTTP 404. See the [interactive API reference](http://localhost:8000/docs) for request schemas.

### Example visitor question

Send this JSON to `POST /api/debates`. Reuse the same `client_request_id` when retrying the same submission. Choose a new ID for a different question.

```json
{
  "question": "Should cities make public transport free during peak hours?",
  "use_sources": false,
  "client_request_id": "transit-demo-001"
}
```

Read the returned `id` with `GET /api/debate/{id}`. The final status is `done`, `partial` or `failed`. Disabling sources skips news lookup but still uses the model.

## Operator monitoring

For a native setup, start the API from the repository root. For Docker, set `OBSERVABILITY_PASSWORD` in the backend environment or use the monitoring stack below. Open
[the dashboard](http://localhost:8000/observability) with username `admin`.
For a file-based setup, read the password using `Get-Content .observability-password` in PowerShell.
For a new checkout, generate the file once using the following command.

```sh
python -c "from secrets import token_urlsafe; open('.observability-password','x').write(token_urlsafe(32))"
```

The file is ignored by Git. Protect it like an API key. Outside local development
set `OBSERVABILITY_PASSWORD` to a random secret of at least 16 characters and
serve the routes over HTTPS on a restricted network. A configured environment
variable overrides the file. Missing or short passwords disable access.

- `/observability` refreshes every 30 seconds. `/observability/data` returns JSON.
- `/metrics` exports cumulative counters and duration buckets for Prometheus.
- Match the HTTP `X-Request-ID` header with recent activity, structured application
  logs and the root LangSmith run ID for traced workflows. HTTP errors count
  server failures. Client responses have separate status counters.
- `LANGCHAIN_TRACING_V2=true` and `LANGCHAIN_API_KEY` enable LangSmith. The
  equivalent LANGSMITH variables take precedence. Explicit spans carry operation
  names, model and usage metadata. The scheduled graph disables automatic payload
  capture. Export error counters cover synchronous SDK failures only.
- Supply `GROQ_INPUT_USD_PER_MILLION` and `GROQ_OUTPUT_USD_PER_MILLION` for
  the main model. Configure `GROQ_FAST_INPUT_USD_PER_MILLION` and
  `GROQ_FAST_OUTPUT_USD_PER_MILLION` for the fast model. Estimates use reported token counts. Calls with missing
  usage or pricing are excluded. Provider retry charges may not appear.
- Metrics are local to one worker and reset at restart. P95 uses 256 recent
  samples per operation. The activity list keeps 60 records. Scrape each worker
  separately. Trigger the daily job through the authenticated admin route or the scheduler.
- Debate hits and misses count Redis hash reads. Pipelines count as one operation.

### Optional local history and alerts

With the local password file present and no overriding password variable, run the following from the repository root. The backend and Prometheus containers both need read access to the file.

```sh
docker compose -f docker-compose.yml -f compose.monitoring.yml up -d --build
```

[Prometheus](http://127.0.0.1:9090) scrapes every 15 seconds into a named
volume. The Alerts page evaluates availability, generation failure, Redis failure
and API server error rules. No external notifications are configured. Query
`sum(rate(counterpoint_calls_total{kind="api"}[5m]))` for requests per second.

## Tests

Install the backend development requirements and run `npm ci` in `frontend` before testing. From the repository root, with the virtual environment active, run

```sh
python -m pytest
ruff check backend
mypy
cd frontend
npm run typecheck
npm run lint
npm test
npm run build
```

The backend suite uses stubbed model responses and `fakeredis`. To include the real Redis storage test, set `TEST_REDIS_URL` to a **disposable** database. [CI](.github/workflows/ci.yml) supplies Redis, checks the backend and frontend, validates Terraform, builds and scans container images with Trivy, and runs smoke tests.

For an optional **live** prompt evaluation, run `python -m backend.evals.prompt_eval` from the repository root. It uses the configured Groq key and consumes quota. It checks sample debates for missing analysts, refusals, identical bias scores and incomplete closing rounds.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| The home page has no debate | Check `GET /health/ready`, trigger the daily job once, then inspect backend logs. |
| Redis readiness returns 503 | Use `redis://redis:6379` inside Compose and `redis://localhost:6379` for a host process with a published loopback port. |
| The admin trigger returns 401 or 503 | Check that `ADMIN_TOKEN` is configured and matches `X-Admin-Token`. Markets also requires `MARKETS_ENABLED=true`. |
| The dashboard returns 404 | Check the password length, environment override and password file location. Monitoring requires at least 16 characters. |
| Cost shows as unavailable | Configure both input and output prices for the model tier used by the request. |
| Configuration changes have no effect | Restart native processes. Recreate the backend container after editing its environment and rebuild the frontend for `NEXT_PUBLIC_*` changes. |

## Deployment

- [AWS with CloudFormation](docs/DEPLOY_AWS.md) covers EC2, Caddy, CloudFront and the deployment scripts.
- [AWS with Terraform](docs/DEPLOY_TERRAFORM.md) provisions the AWS stack from [Terraform configuration](deploy/terraform/).
- [Hosted frontend, backend and Redis](docs/DEPLOY_FREE.md) describes Vercel, Hugging Face Spaces and Upstash. Check provider requirements before deploying.
- [Docker Compose](docker-compose.yml) defines the base stack. Use the [AWS Compose file](deploy/aws/docker-compose.yml) as a deployment example.

Configure `CORS_ORIGINS` for the public frontend and set `NEXT_PUBLIC_API_URL` and `NEXT_PUBLIC_WS_URL` before building it. Use HTTPS and WSS in production. Keep operator routes on a restricted network. If an external scheduler calls the admin endpoints, set `SCHEDULER_ENABLED=false` and schedule both jobs you intend to run.
