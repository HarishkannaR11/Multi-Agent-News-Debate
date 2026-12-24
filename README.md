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

Two deliberate design choices follow from that:

- **The agents are openly biased, not neutral.** A single "balanced" summary
  hides its assumptions. Five explicit perspectives argue in the open, where
  you can see and weigh them.
- **Bias is measured, not hidden.** After the debate the moderator scores each
  analyst's ideological slant from 0 to 1, rendered as a bar chart, so the
  strength of a case is visibly separate from how one-sided it is.

## Architecture

The debate is a LangGraph state machine. Each node reads and writes one shared
`DebateState` dict, which is what makes streaming possible — every completed
node emits a state delta that the WebSocket forwards to the browser.

```mermaid
flowchart TD
    A["fetch<br/>NewsAPI → GNews fallback<br/>+ input guardrail"] --> B["extract<br/>one-line debate topic"]
    B --> L[left]
    B --> R[right]
    B --> E[economist]
    B --> G[geopolitical]
    B --> D[devil's advocate]
    L & R & E & G & D --> RB["rebuttal<br/>+ output guardrail"]
    RB -->|guardrail fails · max 2 retries| RB
    RB -->|pass| V["review<br/>moderator decides"]
    V -->|no| M["moderator<br/>verdict + bias scores"]
    V -->|"yes (at most once)"| X["crossfire<br/>closing statements"]
    X --> M
```

**fetch** pulls the top headline from NewsAPI, falling back to GNews if that
fails or returns nothing, and truncates the article to fit the context budget.
**extract** condenses it into a single neutral, debatable topic sentence.

The five personas then run as a **parallel fan-out** — they share the same node
factory and differ only by system prompt, so adding a sixth perspective means
adding a prompt and an edge. They **fan back in** to the rebuttal node, where
each persona sees the other four opening arguments and attacks the weakest
points.

The devil's advocate runs after the other four so it can read the arguments it
is meant to attack.

The graph has two **conditional edges**. The first is in the rebuttal node, which validates
each rebuttal through the output guardrail; on failure it regenerates only the
failing ones, capped at two retries (`MAX_REBUTTAL_RETRIES`). Rebuttals that
still fail are **dropped, never published**, and the debate continues with what
passed. The graph also runs with a hard `recursion_limit`, so a stuck loop fails
fast instead of burning LLM calls.

The second is the **moderator's review**. A fast model reads the debate and answers in strict
JSON whether an important point was left unresolved. If so, every analyst writes one short closing
statement answering the moderator's question (the `crossfire` node), and the graph has no edge back,
so this happens at most once. The step is optional by design: a model error, a blocked question or
`SECOND_ROUND_ENABLED=false` just skips it. The **moderator** then writes the verdict and
scores each persona's slant for the bias chart.

Validation sits at the pipeline boundaries rather than around individual LLM
calls: toxicity and length on the fetched article in `fetch` (a rejected article is
skipped and the next candidate tried), toxicity and PII on rebuttals in
`rebuttal`, and on user opinions and the agent's reply in the opinion endpoint.
If a guardrail can't run at all (missing model, import error) the request fails
rather than passing unchecked; set `GUARDRAILS_ENABLED=false` only for local dev.

The graph is only ever run by the **daily job** (APScheduler at 7 AM, or the
protected `POST /internal/run-daily` for EventBridge/cron/manual kick-offs). A
Redis lock makes it idempotent across replicas and retries, and the fetcher
skips articles debated in the last 14 days. Results are saved to Redis; a
browser opening `WS /ws/debate/{id}` **replays** the stored debate stage by
stage, so viewing a page never triggers LLM calls. The opinion agent
sits outside the graph: a single call that loads a stored debate, classifies
your submission as AGREE / CHALLENGE / EXPAND, and answers in that mode.

📐 **[ARCHITECTURE.md](ARCHITECTURE.md)** has the full design — system
topology, node-by-node reference, state lifecycle, Redis schema, sequence
diagrams for all three runtime flows, frontend component tree, failure modes,
and known limitations.

## Stack

| Layer | Technology |
|---|---|
| Orchestration | LangGraph (fan-out to 5 agents → rebuttal → moderator review → optional second round → verdict) |
| LLM | Groq (`openai/gpt-oss-120b` main, `openai/gpt-oss-20b` fast; set via env) |
| News | NewsAPI with GNews fallback |
| Guardrails | Guardrails AI (toxicity + length on input, toxicity + PII on output) |
| Storage | Redis (configurable daily archive, 7-day opinion threads) |
| Backend | FastAPI + WebSockets |
| Scheduler | APScheduler (daily 7 AM fetch) |
| Observability | LangSmith (per-node cost, latency, traces) |
| Frontend | Next.js 15 + Tailwind |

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

If Docker isn't available (or its WSL backend is broken on Windows), run Redis
inside WSL instead:

```bash
wsl -d Ubuntu -u root -- apt-get install -y redis-server
wsl -d Ubuntu -u root -- redis-server --daemonize yes --bind 0.0.0.0 --protected-mode no
wsl -d Ubuntu -- hostname -I        # get the WSL IP
```

Windows→WSL `localhost` forwarding is unreliable, so put that IP in `.env`:
`REDIS_URL=redis://<wsl-ip>:6379`. The IP can change when WSL restarts. Also
note Ubuntu's packaged systemd unit rebinds Redis to `127.0.0.1` only on boot —
`systemctl disable redis-server` if it keeps reverting.

### Run

```bash
uvicorn backend.main:app --reload    # from news-debate/, NOT from inside backend/
```

```bash
cd frontend && npm install && npm run dev   # http://localhost:3000
```

The site is empty until a debate exists. Generate the first one instead of
waiting for 7 AM (set `ADMIN_TOKEN` in `.env` first):

```bash
curl -X POST -H "X-Admin-Token: $ADMIN_TOKEN" localhost:8000/internal/run-daily
# add ?force=true to run again the same day
```

### Tests

```bash
pip install -r backend/requirements-dev.txt
pytest          # uses fakeredis and a stubbed LLM; no API keys or network needed
ruff check backend && mypy
cd frontend && npm run typecheck && npm run lint && npm test
```

CI (`.github/workflows/ci.yml`) runs all of the above, builds both Docker images, scans them with
Trivy and starts the full stack. Dependabot opens weekly update pull requests.

To check the **prompt quality** with a real key (not part of CI; about 14–20 LLM calls per sample):

```bash
GROQ_API_KEY=... python -m backend.evals.prompt_eval
```

It runs three fixed sample articles through the real graph and reports problems such as a missing
analyst, a refusal, a blocked verdict, identical bias scores or a half-finished second round.

### Dependencies

`backend/requirements.in` lists the top-level packages; `backend/requirements.txt` is the
pinned lock generated from it (the exact `uv pip compile` command is in its header).
The lock deliberately **excludes torch and its CUDA packages**: install CPU torch separately
with `pip install -r backend/requirements-torch.txt` if you want the real guardrail models
locally. The Docker image does this for you.

The relative imports in `backend/` resolve as the `backend.` package, so the
backend must be started from the `news-debate/` root.

**Turn off Guardrails telemetry.** By default the library reports usage metadata (guard and
validator names, not the text) to a third-party endpoint. It is only controlled by
`~/.guardrailsrc`, so run `printf 'enable_metrics=false\n' > ~/.guardrailsrc` (the Docker image
does this) or `guardrails configure --disable-metrics`. The app logs a warning if it is still on.

**First boot is slow (~1–2 min).** The Guardrails validators pull down a ~45MB
toxicity model (detoxify/torch) and a ~400MB spaCy model (`en_core_web_lg`, via
presidio) the first time they're constructed. Both are cached afterwards, so
later restarts take ~30s. Expect this to need a couple of GB of free RAM.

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
| `WS /ws/debate/{id}` | Replays a stored debate as `debating` → `rebuttal` → `done` events; closes with code 4404 if not found |
| `POST /internal/run-daily` | Generate today's debate. Requires `X-Admin-Token`; idempotent (`?force=true` overrides) |
| `GET /health`, `GET /health/ready` | Liveness / Redis readiness |

`{id}` is `YYYY-MM-DD:topic-slug`, a bare `YYYY-MM-DD` (newest that day), or
`latest`. Malformed ids return 404.

Interactive docs at `http://localhost:8000/docs`.

### Debates started from a visitor's own question

`POST /api/debates` stores the exact (whitespace-normalised) question and runs the
five analysts **concurrently**, then a moderator step builds a claim-grounded
disagreement map and a structured verdict. The page polls `GET /api/debate/{id}`
while `status` is `generating` (`stage`: sources → perspectives → synthesis).

- Each analyst returns validated JSON (position, strongest argument, claims,
  counterargument, assumptions, uncertainties); bad output is retried with
  backoff (`PERSPECTIVE_MAX_ATTEMPTS`), then marked `failed` for that analyst
  only. Final status is `done`, `partial` (≥1 failed) or `failed`.
- Claims are labelled `opinion`, `assumption`, `unverified` or `disputed`.
  **Nothing is ever labelled `verified`**: there is no fact-checking step.
  Citations may only point at real related articles (`S1`…); invented ids are
  dropped. Sources need `NEWSAPI_KEY` or `GNEWS_API_KEY`.
- Visitor debates are **unlisted** (random 10-hex id, not in the public index);
  "My debates" and "Saved" are remembered per browser (no accounts).
- Limits and kill-switch: `USER_DEBATES_ENABLED`, `USER_DEBATE_RATE_LIMIT` (per
  IP per hour), `USER_DEBATES_PER_DAY` (site-wide, 0 = unlimited),
  `USER_DEBATE_MAX_CONCURRENT`, `USER_DEBATE_MIN_CHARS/MAX_CHARS`. A debate costs
  about 7 LLM calls. If a worker dies, the next read marks unfinished analysts
  failed so the page never spins forever; use Retry.

### The daily market debate

A second mode, **Markets** (`/markets`), debates one trading day of the Indian market: NIFTY 50, SENSEX and USD/INR,
with the global drivers (dollar index, US 10-year yield, India VIX), the commodities that move Indian markets (Brent and
WTI crude, gold, silver, copper, natural gas) and FII/FPI flows. It runs on
India time after the close (`MARKETS_SCHEDULE_HOUR/MINUTE`) or on demand with `POST /internal/run-markets`.

1. **Fetch** each series through pluggable providers (`markets/providers.py`): Yahoo (no key, unofficial), FRED (free
   key) and NSE flows. A source that fails leaves a labelled gap, never an invented number.
2. **Signals, no AI** (`markets/signals.py`): numbered facts (M1, M2, ...), a regression-based split of the NIFTY move
   into "imported" (USD/INR, and the previous US session's dollar index, Brent, gold, copper and US yields) and
   "unexplained", and a rule-based regime label (gold up and copper down lean risk-off; the reverse leans risk-on). Confidence is capped at "moderate": it is association, not proof of cause.
3. **Freeze** the packet with a SHA-256 fingerprint. A finished day is never regenerated; an unfinished one resumes
   from its stored packet; `force=true` starts over. The packet hash ensures reproducibility: same data → same facts.
4. **Debate**: Bull and Bear in parallel, then the Macro Skeptic (whose only job is domestic-vs-imported), then a
   moderator.
5. **Validator with a retry edge** (`markets/validator.py`): every claim must cite existing fact ids, every figure it
   quotes must appear in a cited fact, unconditional price predictions are rejected, and the skeptic must cite the
   attribution fact and may not flatly contradict it. A rejected answer goes back to the agent with the exact reasons
   (up to `MARKETS_MAX_ATTEMPTS`); every attempt is stored and shown in the page's audit trail.
6. **Stalled job recovery**: If the server restarts mid-job, any debate stuck in `"generating"` state is repaired on
   read: unfinished analysts are marked `failed` and the job lock is released, so the page never spins forever. Use
   `Retry` on the page to re-run.

Commodity prices come from front-month futures (`BZ=F`, `CL=F`, `GC=F`, `SI=F`, `HG=F`, `NG=F`), which roll to the next
contract periodically; a roll can show up as a one-day jump that is not a real price move, so treat a sudden large
commodity change with suspicion. Gold is the dollar price, not the rupee price that Indian buyers see (that also
depends on USD/INR and import duty).

Costs about 5 LLM calls a day, up to about 15 if the validator keeps rejecting answers. Not investment advice.
Live data providers need outbound internet and were not exercised from the development sandbox: tests use a clearly
labelled synthetic fixture (`backend/markets/fixtures/sample_synthetic.json`, not real prices).

## Project layout

```
backend/
  graph/          LangGraph state, nodes (fetcher, extractor, agents,
                  rebuttal, moderator, opinion), and guardrails
  userdebate/     Visitor-question debates (structured analysts, claims, sources)
  markets/        The daily market debate: packet, providers, signals, validator, pipeline, store
  routers/        REST + WebSocket endpoints
  services/       Redis and LangSmith helpers
  config.py       Env vars and the Groq client wrapper
frontend/
  app/            Home (latest daily debate), /new, /debate/[id], /archive, /markets, /markets/[date]
  components/     DebateComposer, OpinionBox, BiasChart, Header, ThemeToggle
  components/markets/  MarketView, SeriesTable, AttributionPanel, AgentsSection, VerdictCard, FactsSection
  components/debate/  DebateView (page container + polling), PerspectiveExplorer,
                  ClaimList, DisagreementMap, VerdictSection, SourcesSection,
                  FollowUp, FeedbackForm, DebateActions, GenerationStatus
```

## Design

A "Classical Minimalist" newspaper aesthetic — Playfair Display headings, Inter
body, JetBrains Mono for data; warm off-white paper; no shadows, gradients, or
rounded corners. Tokens live in `frontend/app/globals.css`, with light/dark
handled by CSS variables.

## Docker

```bash
cp .env.example .env            # fill in the keys
docker compose up --build       # redis + backend :8000 + frontend :3000
```

`docker-compose.override.yml` (picked up automatically) mounts `./backend` and enables
`--reload`; use `docker compose -f docker-compose.yml up` for the production-like stack.
The backend image installs CPU torch and downloads the guardrail models at **build** time
(large image, slow first build), runs as a non-root user, and has a `/health` healthcheck.
Set `LOG_FORMAT=json` (the image default) for one-JSON-object-per-line logs.

## Deploying

- **AWS (using credits): [docs/DEPLOY_AWS.md](docs/DEPLOY_AWS.md).** One CloudFormation form creates
  a single EC2 server running Redis, backend and frontend behind Caddy, with HTTPS from CloudFront
  (`deploy/aws/`). Not free for long: expect roughly $35–65/month, which your credits cover for a
  few months, with a budget alert built in.
- **AWS with Terraform: [docs/DEPLOY_TERRAFORM.md](docs/DEPLOY_TERRAFORM.md).** The same stack as code
  (`deploy/terraform/`): `terraform apply` instead of the CloudFormation form. Use one or the other.
- **Vercel + Hugging Face Space + Upstash: [docs/DEPLOY_FREE.md](docs/DEPLOY_FREE.md).** Hugging
  Face now requires its paid PRO plan for Docker Spaces, so the backend part is no longer free.
- **Any Docker host:** run `backend/Dockerfile` with `REDIS_URL` and the keys from `.env.example`
  (it needs about 4 GB of RAM for the content filters), and `frontend/Dockerfile` for the site.
  Either keep the built-in scheduler (`SCHEDULER_ENABLED=true`) or call
  `POST /internal/run-daily` from a cron. `deploy/aws/docker-compose.yml` is a complete example.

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
  the main model. Configure GROQ_FAST_INPUT_USD_PER_MILLION and
  GROQ_FAST_OUTPUT_USD_PER_MILLION for the fast model. Estimates use reported token counts. Calls with missing
  usage or pricing are excluded. Provider retry charges may not appear.
- Metrics are local to one worker and reset at restart. P95 uses 256 recent
  samples per operation. The activity list keeps 60 records. Scrape each worker
  separately. Trigger the daily job through the authenticated admin route or the scheduler.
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

Run `python -m pytest` to check
the workflows, export failure isolation, dashboard access and metadata privacy.

### Daily edition compatibility

Daily news editions keep their existing IDs. The latest and date-based routes still
work. The today alias follows the scheduler timezone. The original article may be
supplemented with up to two screened reports matched by headline keywords and
publisher hostname. This heuristic cannot verify factual claims.

New daily editions persist by default. Set DAILY_TTL_SECONDS to 2592000 to restore
30-day daily retention. Existing expirations and visitor debate retention are unchanged.
The opinion API continues to support per-browser IDs. Missing IDs and the shared
guest fallback use a server-issued session cookie. Explicit browser IDs are not
authentication. Use same-site HTTPS for session continuity.
