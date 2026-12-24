# Counterpoint — Multi-Agent News Debate

Five AI analysts with different worldviews debate the day's top news story, a
moderator synthesizes a bias-balanced verdict, and you can submit your own
opinion to have it challenged or strengthened.

The personas: progressive policy analyst, conservative commentator,
macroeconomist, geopolitical analyst, and a devil's advocate who attacks the
weakest assumptions in all four.

## Motivation

News is consumed passively, and usually through a single ideological lens. The
same event reads completely differently to an economist, a geopolitical
analyst, and commentators on either side of the aisle — but you almost never
see those readings side by side, on the same page, on the same day.

Counterpoint puts them there, then goes one step further: it takes your opinion
and argues with it. Depending on what you write, an agent either strengthens
your position with evidence from the debate, counters it using the analysts'
own arguments, or acknowledges an angle the panel missed.

The goal is an **opinion gym** — something that makes you think harder about
the news rather than just consume more of it.

## Architecture

The scheduler claims a Redis lock for the server date. It skips a day that already
has an edition. Up to three reports are matched by title keywords and host.
This heuristic does not verify claims or guarantee independent coverage.

Four analysts run in parallel. LangGraph merges their individual argument maps
before the devil's advocate reads them. Each of the five then responds to the
other four. Validation failure stops publication after two rebuttal retries.
The moderator generates a verdict and estimated slant scores. A successful run
uses 13 model calls before reader opinions.

Redis stores the completed debate and daily lookup together. New editions have
no expiration. Back up the Redis volume. Existing records keep their original
expiration. WebSocket readers see progress and the saved result. Opening a page
never starts a model run. Opinions use a seven-day guest session and a limit
of five requests per IP per minute. Deploy the API and UI on the same site
for cookie continuity.

## Stack

| Layer | Technology |
|---|---|
| Orchestration | LangGraph (4 parallel analysts plus a critic → rebuttal → verdict) |
| LLM | Groq (configurable model) |
| News | NewsAPI with GNews fallback |
| Guardrails | Guardrails AI (toxicity + length on input, toxicity + PII on output) |
| Storage | Redis (30-day debate archive, 7-day opinion threads) |
| Backend | FastAPI + WebSockets |
| Scheduler | APScheduler (daily 7 AM fetch) |
| Observability | LangSmith (per-node cost, latency, traces) |
| Frontend | Next.js 14 + Tailwind |

## Prerequisites

- Python 3.11+, Node 18+
- A Redis instance (see below)
- API keys: [Groq](https://console.groq.com) (required),
  [NewsAPI](https://newsapi.org) or [GNews](https://gnews.io) (at least one),
  [LangSmith](https://smith.langchain.com) (optional, for tracing)

## Setup

```bash
cd news-debate
python -m venv .venv
.venv\Scripts\activate              # Windows;  source .venv/bin/activate on macOS/Linux
pip install -r backend/requirements.txt

cp .env.example .env                # then fill in your keys
```

### Redis

Either works — the app only cares that `REDIS_URL` points at a reachable Redis.

```bash
docker compose up -d redis
```

For a local installation keep Redis bound to loopback with protected mode enabled.

### Run

```bash
uvicorn backend.main:app --reload    # from news-debate/, NOT from inside backend/
```

```bash
cd frontend && npm install && npm run dev   # http://localhost:3000
```

The relative imports in `backend/` resolve as the `backend.` package, so the
backend must be started from the `news-debate/` root.

**First boot is slow (~1–2 min).** The Guardrails validators pull down a ~45MB
toxicity model (detoxify/torch) and a ~400MB spaCy model (`en_core_web_lg`, via
presidio) the first time they're constructed. Both are cached afterwards, so
later restarts take ~30s. Expect this to need a couple of GB of free RAM.

### Publish and test

The scheduler uses server time, defaulting to 07:00. Before the first scheduled
run the home page displays a pending edition. To publish immediately from the
repository root, run `python -m backend.scheduler`. This uses configured provider
quotas if the edition does not exist. Run `python -m unittest backend.test_debate`
for offline checks. Set `TEST_REDIS_URL` to a disposable Redis database to also
run the persistence test.

## API

| Endpoint | Purpose |
|---|---|
| `GET /api/debates` | List archived debates |
| `GET /api/debate/{id}` | Full debate: arguments, rebuttals, verdict, bias scores |
| `POST /api/opinion/{debate_id}` | Submit an opinion → agree/challenge/expand response |
| `WS /ws/debate/{id}` | Use today for progress and the saved edition, or a full ID for a saved result |

IDs use YYYY-MM-DD:topic-slug. POST a JSON object containing only the opinion string under the key `opinion`.

Interactive docs at `http://localhost:8000/docs`.

## Project layout

```
backend/
  graph/          LangGraph state, nodes (fetcher, extractor, agents,
                  rebuttal, moderator, opinion), and guardrails
  routers/        REST + WebSocket endpoints
  services/       Redis and LangSmith helpers
  config.py       Env vars and the Groq client wrapper
frontend/
  app/            Home (live debate), /debate/[id], /archive
  components/     AgentCard, BiasChart, VerdictPanel, OpinionBox, etc.
```

## Design

System fonts, a warm paper palette and automatic light and dark themes
keep rendering independent of external font services.

## Deploying

- **Backend → Railway**: build from `backend/Dockerfile`, set the same env vars
  as `.env`, attach a Redis instance.
- **Frontend → Vercel**: import `frontend/`, point `NEXT_PUBLIC_API_URL` and
  `NEXT_PUBLIC_WS_URL` at the deployed backend.

## Note

`.env` holds live API keys — keep it out of version control. `.env.example` is
the template and should never contain real values.

## Operator monitoring

Start the API from the repository root using the virtual environment. Open
[the dashboard](http://localhost:8000/observability) with username `admin`.
Read the local password using `Get-Content .observability-password` in PowerShell.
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
  the configured model. Estimates use reported token counts. Calls with missing
  usage or pricing are excluded. Provider retry charges may not appear.
- Metrics are local to one worker and reset at restart. P95 uses 256 recent
  samples per operation. The activity list keeps 60 records. Scrape each worker
  separately. A standalone scheduler command runs in a separate process.
- Debate hits and misses count Redis hash reads. Pipelines count as one operation.

### Optional local history and alerts

With the local password file present and no overriding password variable, run

```sh
docker compose -f docker-compose.yml -f compose.monitoring.yml up -d --build
```

[Prometheus](http://127.0.0.1:9090) scrapes every 15 seconds into a named
volume. The Alerts page evaluates availability, generation failure, Redis failure
and API server error rules. No external notifications are configured. Query
`sum(rate(counterpoint_calls_total{kind="api"}[5m]))` for requests per second.

Run `python -m unittest backend.test_debate backend.test_observability` to check
the workflows, export failure isolation, dashboard access and metadata privacy.
