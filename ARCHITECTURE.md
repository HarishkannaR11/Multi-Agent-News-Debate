# Architecture

See [operator monitoring](README.md#operator-monitoring) for metadata-only tracing, metrics and alerts.

Full technical design of Counterpoint. For setup and usage see
[README.md](README.md).

- [1. Overview](#1-overview)
- [2. System topology](#2-system-topology)
- [3. The debate graph](#3-the-debate-graph)
- [4. Node reference](#4-node-reference)
- [5. State schema and lifecycle](#5-state-schema-and-lifecycle)
- [6. Guardrails layer](#6-guardrails-layer)
- [7. LLM layer](#7-llm-layer)
- [8. Persistence layer](#8-persistence-layer)
- [9. Runtime flows](#9-runtime-flows)
- [10. Frontend architecture](#10-frontend-architecture)
- [11. Observability](#11-observability)
- [12. Configuration reference](#12-configuration-reference)
- [13. Failure modes](#13-failure-modes)
- [14. Deployment topology](#14-deployment-topology)
- [15. Known limitations](#15-known-limitations)

---

## 1. Overview

Counterpoint runs a structured debate between five LLM personas over a single
news story, then synthesizes a verdict and measures how ideologically slanted
each participant was.

Three properties drove the design:

| Goal | Consequence in the architecture |
|---|---|
| Perspectives must be visibly distinct | Personas are separate graph nodes with separate system prompts, not one prompt asking for "multiple viewpoints" |
| The user should watch it happen | The orchestration layer is a state machine that emits per-node deltas, streamed over a WebSocket |
| Generated argument is untrusted text | Validation sits at the pipeline boundaries, and one validator gates a conditional edge |

The backend is one FastAPI process holding three things: the compiled LangGraph
graph, an APScheduler instance, and a Redis client. Nothing else is stateful.

---

## 2. System topology

```mermaid
flowchart LR
    subgraph Client["Browser"]
        UI["Next.js 15 (App Router)"]
    end

    subgraph Backend["FastAPI · uvicorn"]
        REST["REST routers<br/>debate.py · opinion.py"]
        WSR["WebSocket router<br/>ws.py"]
        SCHED["APScheduler<br/>daily 07:00"]
        GRAPH["Compiled LangGraph"]
        GUARD["Guardrails validators"]
        LLM["Groq client wrapper<br/>config.py"]
    end

    subgraph Ext["External"]
        GROQ["Groq API"]
        NEWS["NewsAPI / GNews"]
        LS["LangSmith"]
    end

    REDIS[("Redis")]

    UI -->|"HTTP"| REST
    UI -->|"WebSocket"| WSR
    WSR --> GRAPH
    SCHED --> GRAPH
    GRAPH --> GUARD
    GRAPH --> LLM
    GRAPH --> NEWS
    REST --> REDIS
    SCHED --> REDIS
    REST --> LLM
    LLM --> GROQ
    GRAPH -.->|"traces"| LS
```

**Module map**

```
backend/
  main.py                     FastAPI app, CORS, router mounting, startup hook
  scheduler.py                APScheduler cron job + topic slugify + save
  config.py                   Settings (env) + Groq client wrapper (`llm`)
  graph/
    graph.py                  build_graph(): nodes, edges, conditional edge
    state.py                  DebateState TypedDict
    nodes/
      fetcher.py              NewsAPI → GNews, truncation, input guardrail
      extractor.py            article → one-line debate topic
      agents.py               PERSONAS + make_debate_node factory
      rebuttal.py             cross-examination round + output guardrail
      moderator.py            verdict synthesis + bias scoring
      opinion.py              user-opinion agent (outside the graph)
    guardrails/
      input_guard.py          ToxicLanguage + ValidLength
      output_guard.py         ToxicLanguage + DetectPII
  routers/
    debate.py                 GET /api/debates, GET /api/debate/{id}
    opinion.py                POST /api/opinion/{debate_id}
    userdebates.py            POST /api/debates (+ retry, followup, feedback), GET /api/archive, GET /api/debates/options
  userdebate/                 Visitor-question pipeline: schemas (validation, claim labels), sources (real related
                              articles only), prompts, pipeline (concurrent analysts, retries, partial state),
                              synthesis (grounded disagreement map, structured verdict), followup
    ws.py                     WS /ws/debate/{id}
  services/
    redis_service.py          key construction, (de)serialization, TTLs
```

Imports are relative within the `backend.` package, which is why the server
must be launched from the project root as `backend.main:app` rather than from
inside `backend/`.

---

## 3. The debate graph

```mermaid
flowchart TD
    START([entry]) --> A["fetch"]
    A --> B["extract"]
    B --> L["left"]
    B --> R["right"]
    B --> E["economist"]
    B --> G["geo"]
    B --> D["devil"]
    L & R & E & G & D --> RB["rebuttal"]
    RB -->|"guardrail_output_pass = false<br/>(≤ 2 retries)"| RB
    RB -->|"guardrail_output_pass = true"| V["review"]
    V -->|"needs_second_round = false"| M["moderator"]
    V -->|"needs_second_round = true"| X["crossfire"]
    X --> M
    M --> FIN([finish])
```

Three structural patterns are doing the work:

**Fan-out.** `extract` has five outgoing edges. The personas share one node
factory (`make_debate_node`) and differ only by the system prompt selected from
the `PERSONAS` dict, so a sixth perspective is a prompt plus two edges.

**Fan-in.** All five personas have an edge into `rebuttal`, which LangGraph
resolves by waiting for every inbound branch to finish before running the node
once. That barrier is what lets each persona see all four opposing arguments.

**Conditional edges.** `rebuttal` loops back on guardrail failures, and the moderator's
`review` decides whether the debate gets one extra round:

```python
g.add_conditional_edges("rebuttal", route_after_rebuttal,
                        {"review": "review", "rebuttal": "rebuttal"})
g.add_conditional_edges("review", route_after_review,
                        {"crossfire": "crossfire", "moderator": "moderator"})
g.add_edge("crossfire", "moderator")   # no edge back to "review": the extra round happens at most once
```

`review` asks the fast model whether the analysts left a specific point unresolved
(strict JSON: `needs_second_round`, `focus`). If so, every analyst writes one short closing
statement answering the moderator's `focus` question (`crossfire`), and the moderator reads
those too. Everything is optional by design: a failed review call, a blocked question or a
`SECOND_ROUND_ENABLED=false` setting simply skips the round. This is what makes the system more
than a fixed pipeline: the moderator's output changes the control flow.

The retry ceiling is enforced *inside* the node rather than in the predicate:
`rebuttal_node` tracks `_rebuttal_retries` on the state and, once it hits
`MAX_REBUTTAL_RETRIES` (2), sets `guardrail_output_pass = True` so the graph
advances regardless. Without that, a validator that fails deterministically
would loop forever, since regenerating from an unchanged state tends to produce
similar output.

Node names differ from persona keys in one case: the node is registered as
`geo` while the persona key written into state is `geopolitical`.

---

## 4. Node reference

| Node | Reads | Writes | LLM call | Budget |
|---|---|---|---|---|
| `fetch` | — | `news_context`, `date`, `round=1`, `arguments={}`, `rebuttals={}`, `guardrail_input_pass`, `status` | none | — |
| `extract` | `news_context` | `topic`, `status` | 1 | 100 tok |
| persona ×5 | `topic`, `news_context`, `arguments` | `arguments[key]` | 1 each | 400 tok |
| `rebuttal` | `topic`, `arguments` | `rebuttals`, `guardrail_output_pass`, `round=2`, `status` | 5 | 350 tok each |
| `review` | `arguments`, `rebuttals`, `topic` | `second_round`, `focus` | 1 (fast model) | 200 tok |
| `crossfire` (only if asked for) | `focus`, the transcript | `crossfire` | 5 | 250 tok each |
| `moderator` | `arguments`, `rebuttals`, `crossfire`, `topic` | `verdict`, `bias_scores`, `status` | 2 | 500 + 200 tok |

A full run is **14 LLM calls** (19 when the moderator asks for the extra round): 1 extract + 5 openings + 5 rebuttals + 1 review + 2
moderator (verdict and bias scoring are separate calls so the scoring prompt
can demand strict JSON without constraining the prose verdict).

### fetch

Tries NewsAPI `/v2/top-headlines` (`category=general`, `language=en`,
`pageSize=5`), and falls back to GNews `/v4/top-headlines` when the key is
absent, the request raises `httpx.HTTPError`, or the response has no articles.
Takes the first article, concatenates title + description + content, and
truncates to `MAX_NEWS_CONTEXT_CHARS` (8000 ≈ 2000 tokens) to bound the context
that five agents each pay for.

If neither source yields an article it raises `RuntimeError` — the run aborts
rather than debating an empty topic.

### extract

Collapses the article into one neutral, debatable sentence. This matters
because that sentence is interpolated into all ten subsequent prompts; a
loaded framing here would bias every persona downstream.

### persona nodes

Generated by `make_debate_node(persona_key)`. Each receives the topic, the
article context, and whatever is already in `arguments`. Because the five run
in parallel, in practice that dict is empty for all of them — the devil's
advocate's prompt instructs it to attack the other four positions, but during
round 1 it must anticipate them rather than read them. It gets the real
arguments in the rebuttal round.

### rebuttal

For each persona, builds a prompt containing that persona's own opening plus
the other four (`others` dict), and asks for a defense/counter capped at 150
words. Then joins all five rebuttals and runs the output guardrail over the
combined text, setting `guardrail_output_pass` and the retry counter.

### moderator

Builds a transcript by interleaving each persona's opening and rebuttal, then
makes two calls: a neutral synthesis (≤250 words, explicitly instructed not to
declare a winner), and a bias audit returning JSON mapping persona → 0–1 slant.
The JSON is recovered with a `re.search(r"\{.*\}", ..., re.DOTALL)` and parsed
defensively — on `JSONDecodeError` or no match, `bias_scores` becomes `{}` and
the chart simply renders its empty state rather than failing the run.

---

## 5. State schema and lifecycle

```python
class DebateState(TypedDict):
    topic: str
    date: str
    news_context: str
    round: int
    arguments: dict
    rebuttals: dict
    guardrail_input_pass: bool
    guardrail_output_pass: bool
    verdict: str
    bias_scores: dict
    status: str
```

Every node takes the state and returns it mutated. That uniformity is what
makes the streaming layer trivial: the transport doesn't need to know anything
about which node ran, it just forwards the fields it cares about.

**`status` transitions**

```
fetching ──(fetch)──> fetching ──(extract)──> debating ──(rebuttal)──> rebuttal ──(moderator)──> done
```

The frontend maps each value to a status line. Note the TypedDict comment lists
a `verdict` status that no node actually sets — the moderator goes straight to
`done`.

**Field ownership**

| Field | Written by |
|---|---|
| `news_context`, `date`, `guardrail_input_pass` | `fetch` |
| `topic` | `extract` |
| `arguments[persona]` | that persona's node |
| `rebuttals`, `guardrail_output_pass` | `rebuttal` |
| `verdict`, `bias_scores` | `moderator` |
| `round` | `fetch` (1), `rebuttal` (2) |

`_rebuttal_retries` is written at runtime but is deliberately not declared in
the TypedDict — it's internal bookkeeping, not part of the debate record, and
TypedDict is only statically enforced so the extra key is legal at runtime.

---

## 6. Guardrails layer

Validation is placed at the two boundaries where untrusted text enters or
leaves the pipeline, rather than wrapped around every individual LLM call.

| | Location | Validators | On failure |
|---|---|---|---|
| Input | `fetch` | `ToxicLanguage(threshold=0.3)`, `ValidLength(max=2000)` | Records `guardrail_input_pass=False`; run continues |
| Output | `rebuttal` | `ToxicLanguage(threshold=0.4)`, `DetectPII` | Sets `guardrail_output_pass=False`; graph retries, ≤2 times |

Both are constructed at import time:

```python
input_guard = Guard().use(
    ToxicLanguage(threshold=0.3, on_fail="exception"),
    ValidLength(max=2000, on_fail="fix"),
)
```

The input threshold is stricter (0.3 vs 0.4) because one toxic article
propagates into thirteen downstream calls, whereas a toxic rebuttal affects one
card and is caught by the retry loop.

**Cost of this placement.** The validators are ML-backed: `ToxicLanguage` loads
a detoxify/torch checkpoint (~45MB) and `DetectPII` loads presidio with the
`en_core_web_lg` spaCy model (~400MB). Because the `Guard` objects are module
level, importing `graph.py` transitively loads both models before the ASGI app
can bind its socket — roughly 30s of startup on a warm cache and a
multi-hundred-MB resident footprint. Moving construction behind a lazy
singleton would trade slower first-request latency for faster boot.

---

## 7. LLM layer

All model access goes through one wrapper in `config.py`:

```python
class _LLMWrapper:
    def invoke(self, system: str, user: str, max_tokens: int = 1024) -> str:
        response = _client.chat.completions.create(
            model=settings.GROQ_MODEL_MAIN,
            max_tokens=max_tokens,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
        )
        return response.choices[0].message.content

llm = _LLMWrapper()
```

Every node imports this single `llm` object and calls `.invoke(system=, user=,
max_tokens=)`. The nodes never touch a provider SDK directly, which is what
made the original Anthropic → Groq migration a change to one file plus an
import rename across five call sites; the prompts and graph were untouched.

`GROQ_MODEL_FAST` is configured but not yet used — the intended split is the
cheap model for `extract` and bias scoring, the main model for argumentation.

---

## 8. Persistence layer

```
debate:{YYYY-MM-DD}:{topic-slug}
    HASH    status, topic, news_context, verdict,
            arguments      (JSON string)
            rebuttals      (JSON string)
            bias_scores    (JSON string)
    TTL     Daily editions persist unless DAILY_TTL_SECONDS is positive. Visitor debates expire after 30 days.

opinions:{YYYY-MM-DD}:{topic-slug}:{user_id}
    LIST    JSON strings: { user_opinion, agent_response,
                            followup, mode, timestamp }
    TTL     7 days
```

The composite key is the debate id the API exposes (`{date}:{topic-slug}`);
routers split it with `split(":", 1)`. Slugs come from
`re.sub(r"[^a-z0-9]+", "-", topic.lower())`, truncated to 60 chars with a
`"topic"` fallback so an empty or punctuation-only topic can't produce an empty
key segment.

Nested dicts are JSON-encoded into hash fields rather than flattened into
separate keys, so a debate is one `HGETALL` and one round trip.

`redis.asyncio` is used throughout and the client is created at module import
with `decode_responses=True`. Connections are lazy, so an unreachable Redis
doesn't prevent startup — it surfaces as a 500 on the first request that
touches it.

`list_debates` does `SCAN` over `debate:*` and then a `get_debate` per key,
sorting the keys in reverse so the newest date sorts first (lexicographic
ordering works because keys are ISO dates).

---

## 9. Runtime flows

### 9.1 Scheduled daily run

```mermaid
sequenceDiagram
    autonumber
    participant S as APScheduler
    participant G as LangGraph
    participant N as NewsAPI/GNews
    participant Q as Groq
    participant R as Redis

    S->>G: ainvoke(initial_state) at 07:00
    G->>N: top headline
    N-->>G: article
    G->>Q: extract topic
    par five personas in parallel
        G->>Q: opening ×5
    end
    G->>Q: rebuttals ×5
    G->>Q: verdict + bias scores
    G-->>S: final state
    S->>R: save_debate(date, slug, state) · TTL 30d
```

Registered in `main.py`'s startup hook as a cron job with
`id="daily_news_debate"` and `replace_existing=True`, so a reload re-registers
rather than duplicating it.

### 9.2 Live streaming run

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant W as ws.py
    participant G as LangGraph

    B->>W: connect /ws/debate/{id}
    W->>W: build fresh initial_state
    loop per completed node
        W->>G: astream(...)
        G-->>W: {node_name: state_delta}
        W-->>B: {node, status, data, verdict, bias_scores}
    end
    B->>B: merge into React state, re-render
```

The payload is uniform for every node:

```python
await websocket.send_json({
    "node": node_name,
    "status": payload.get("status"),
    "data": payload.get("arguments", {}),
    "verdict": payload.get("verdict", ""),
    "bias_scores": payload.get("bias_scores", {}),
})
```

`verdict` and `bias_scores` are included on every frame (empty until the
moderator runs) so the client has one message shape to handle instead of
branching on node name.

Two deliberate notes: the connection **triggers a new debate** rather than
replaying a stored one, and `debate_id` is only a client-side label — it is not
read by the handler. `WebSocketDisconnect` is caught so a client closing
mid-debate doesn't raise.

### 9.3 Opinion submission

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant O as opinion.py router
    participant R as Redis
    participant Q as Groq

    B->>O: POST /api/opinion/{id} {user_id, opinion}
    O->>R: get_debate(date, slug)
    alt not found
        R-->>O: None
        O-->>B: 404
    else found
        R-->>O: debate record
        O->>Q: OPINION_PROMPT (topic, 4 analysts, verdict, user text)
        Q-->>O: "[Mode: CHALLENGE] ..."
        O->>O: parse mode, strip tag, split trailing question
        O->>R: append_opinion(...) · TTL 7d
        O-->>B: {mode, agent_response, followup, timestamp}
    end
```

This path sits **outside** the graph — it's one call from the route handler,
because it's a single-turn response over an already-finished debate with no
multi-node orchestration to coordinate.

Response parsing in `handle_opinion`:

1. `re.search(r"\[Mode:\s*(AGREE|CHALLENGE|EXPAND)\]", ...)` → mode, defaulting
   to `EXPAND` when the model omits the tag.
2. Strip the tag line from the body.
3. Split on sentence boundaries; if the last sentence ends in `?`, lift it out
   as `followup` so the UI can render it separately in italic.

The prompt gets the left/right/economist/geopolitical arguments and the
verdict, but not the devil's advocate — the counter-arguments come from the
four substantive positions.

---

## 10. Frontend architecture

```
app/
  layout.tsx          fonts (next/font/google), 860px centered shell
  page.tsx            today's debate  → Header + DebateStream
  debate/[id]/page.tsx archived debate → Header + DebateStream
  archive/page.tsx    client-side table + pagination
components/
  DebateStream.tsx    ← owns the WebSocket and all debate state
    AgentStatusDots.tsx
    AgentCard.tsx ×5
    VerdictPanel.tsx
      BiasChart.tsx
    OpinionBox.tsx
      OpinionResponse.tsx
  Header.tsx
lib/
  api.ts              typed REST client + WebSocket connector
```

`DebateStream` is the only stateful component. It opens the socket in an
effect keyed on `debateId`, closes it on unmount, and holds four pieces of
state: `status`, `args`, `verdict`, `biasScores`. Incoming `data` is merged
(`{...prev, ...event.data}`) rather than replaced, so each persona's card fills
in as it arrives. Status-dot states are derived, not stored — `done` if the run
finished, `active` if that persona has an argument, else `waiting`.

Everything else is presentational and takes props. `api.ts` centralizes the two
base URLs (`NEXT_PUBLIC_API_URL`, `NEXT_PUBLIC_WS_URL`) and exports the
`Debate`, `OpinionResponse`, and `DebateStreamEvent` types shared across
components.

`BiasChart` is hand-rolled divs with percentage widths rather than a charting
library — the design calls for flat 6px bars with no axes, grid, legend, or
title, so a library would have been configuration to remove its own defaults.

Design tokens are CSS custom properties in `globals.css`, mapped into Tailwind
theme colors in `tailwind.config.ts`, so `bg-paper`/`text-ink` resolve through
`var(--paper)`/`var(--ink)` and dark mode is a single
`prefers-color-scheme` block redefining the variables. Animations
(status-dot pulse, response fade-in, tab underline) are defined once and
wrapped in `@media (prefers-reduced-motion: no-preference)`.

---

## 11. Observability

LangGraph is auto-instrumented by LangChain's tracing when
`LANGCHAIN_TRACING_V2=true` and `LANGCHAIN_API_KEY` is set, giving a trace per
run with per-node latency and input/output state under `LANGCHAIN_PROJECT`.
Runs are named `daily_debate` and tagged with the date (see `run_config` in
`graph/graph.py`).

The LLM is called through the raw Groq client, which LangSmith does not wrap, so
individual prompts, completions and token counts are **not** captured; only the
node-level spans are. Wrapping `llm.invoke` with `langsmith.traceable` would add them.

Worth watching per run: cost per persona, latency per node (the five parallel
openings should overlap, not serialize), guardrail pass/fail counts, and the
AGREE/CHALLENGE/EXPAND distribution as a signal of whether the opinion agent is
actually pushing back or just agreeing.

---

## 12. Configuration reference

All settings load from `.env` via `python-dotenv` into a plain `Settings`
class. Every value uses `os.environ.get` with a default, so a missing key
surfaces at call time with a provider error rather than at import.

| Variable | Default | Used by |
|---|---|---|
| `GROQ_API_KEY` | `""` | Groq client |
| `GROQ_MODEL_MAIN` | `llama-3.1-70b-versatile` | every LLM call |
| `GROQ_MODEL_FAST` | `llama-3.1-8b-instant` | reserved |
| `NEWSAPI_KEY` | `""` | `fetch` (primary) |
| `GNEWS_API_KEY` | `""` | `fetch` (fallback) |
| `REDIS_URL` | `redis://localhost:6379` | `redis_service` |
| `LANGCHAIN_TRACING_V2` | `false` | LangChain tracing |
| `LANGCHAIN_API_KEY` | `""` | LangSmith |
| `LANGCHAIN_PROJECT` | `news-debate-system` | LangSmith |
| `SCHEDULER_HOUR` / `SCHEDULER_MINUTE` | `7` / `0` | cron trigger |
| `CORS_ORIGINS` | `http://localhost:3000` | CORS middleware (comma-separated) |
| `NEXT_PUBLIC_API_URL` / `NEXT_PUBLIC_WS_URL` | localhost | frontend |

Non-configurable constants in `config.py`: `MAX_NEWS_CONTEXT_CHARS = 8000`,
`DEBATE_TTL_SECONDS = 30d`, `OPINION_TTL_SECONDS = 7d`.

---

## 13. Failure modes

| Failure | Behavior |
|---|---|
| Both news sources fail | `fetch` raises `RuntimeError`; run aborts, nothing written |
| NewsAPI down or keyless | Silent fallback to GNews |
| Input guardrail fails | Recorded in state; run proceeds |
| Output guardrail fails | Retry rebuttal, ≤2 times, then proceed |
| Bias JSON unparseable | `bias_scores = {}`; chart shows empty state |
| Mode tag missing | Defaults to `EXPAND` |
| Redis unreachable | Startup unaffected; Redis-backed endpoints 500 |
| Debate id not found | 404 from both `GET /api/debate/{id}` and the opinion route |
| Client disconnects mid-stream | `WebSocketDisconnect` caught, generator abandoned |
| Groq rejects the key | Exception propagates as a 500 / WS error |

---

## 14. Deployment topology

```mermaid
flowchart LR
    U["User"] --> V["Vercel<br/>Next.js frontend"]
    V -->|"NEXT_PUBLIC_API_URL<br/>NEXT_PUBLIC_WS_URL"| RW["Railway<br/>FastAPI container"]
    RW --> RD[("Redis<br/>Railway plugin or managed")]
    RW --> GQ["Groq API"]
    RW --> NW["NewsAPI / GNews"]
```

The backend image (`backend/Dockerfile`, python:3.11-slim) copies
`backend/` into `/app` and runs `uvicorn backend.main:app` so the package path
matches local development. `CORS_ORIGINS` must include the deployed frontend
origin, and the WebSocket URL must be `wss://` in production.

Because APScheduler runs in-process, the daily job is tied to the backend
container's lifecycle — see limitations.

---

## 15. Known limitations

What the design still doesn't do:

1. **`user_id` is client-supplied.** The UI shows a user's earlier opinions on a
   debate, keyed by a random per-browser id, but there is no authentication: anyone
   can send any id, so threads are a convenience, not private.
2. **Output guardrail failures degrade, not fail.** A persona whose opening never
   passes sits the debate out, failing rebuttals are dropped, and a blocked verdict is
   replaced by fixed fallback text. Only a debate with zero passing openings is an error.
3. **News context is short.** NewsAPI/GNews return ~200 characters of `content`;
   the pipeline doesn't fetch full article text.
4. **One topic per day.** The pipeline fetches a single headline.
5. **Guardrail models are heavy.** They pull torch, transformers and a spaCy
   model, load lazily on first use (not at import), and need a couple of GB of RAM.
6. **Replay isn't live streaming.** The WebSocket sends three stage events from
   the stored debate rather than per-node deltas.

Resolved since the first version: parallel-write crash in the graph, unbounded
rebuttal retry loop, live runs never persisted / every page load spending 13 LLM
calls, deprecated Groq models, `SCAN`-based archive listing (now a sorted-set
index), scheduler duplication across replicas (Redis lock + admin endpoint), and
the blind devil's advocate (now runs after the other four).


## Visitor-started debates (added)

Flow: `POST /api/debates` validates and normalises the question, deduplicates on
`client_request_id` (a double click returns the same debate), writes a
`generating` record and starts `userdebate.pipeline` as a background task.
Stages: `sources` → `perspectives` (five analysts via `asyncio.gather`, each with
its own bounded retries, timeout and per-persona idempotency lock) → `synthesis`
(disagreement map, then verdict; both validated in code: map items must cite
claim ids that exist and an agreement/conflict needs two analysts; the verdict's
sufficiency is capped by how many analysts and sources exist). Each analyst is
persisted the moment it finishes, so a refresh shows partial results. Reads
reconcile stalled jobs (no job lock) so state is never stuck on `generating`.
The daily LangGraph pipeline is unchanged; its plain-text debates render in the
same UI without claims or sources.


## Market debate (added)

`markets/` is a second, independent pipeline that shares only Redis, the LLM wrapper and the content filter with the
news debate. Flow: `providers.collect` (never raises) -> `build.build_packet` (anchor = NIFTY's last trading day on or
before the requested date; series aligned, staleness checked) -> `signals.compute_signals` (pure functions: facts,
attribution, regime) -> packet stored with its SHA-256 -> `pipeline._run_day` (Bull and Bear concurrently, then the
Skeptic with their accepted positions, then the moderator) -> every answer passes `validator` before it is stored.

The retry edge lives in `pipeline.ask_with_validation`: parse, validate against the packet, screen, and on rejection
re-ask with the rejection reasons appended; each attempt is appended to the agent's audit list. Retry is bounded
(`MARKETS_MAX_ATTEMPTS`), so a model that cannot comply fails that analyst only; the day becomes `partial` and the verdict
uses the validated analysts. Resuming reuses the stored packet, so a reproducible verdict never depends on a re-fetch.

Attribution lags the US-session factors (dollar index, Brent, gold, copper, US 10-year) by one trading day because India closes before
the US session; USD/INR is same-day. The fit is a ridge regression over the trailing 60 days, and confidence is never
reported above "moderate". Redis keys: `market:{date}` (hash), `market:index` (sorted set), `market:flows` (hash).

**Stalled job recovery**: If the server restarts mid-job, any debate stuck in `"generating"` state is repaired on read: unfinished analysts are marked `failed` and the job lock is released, so the page never spins forever. Use `Retry` on the page to re-run. This mirrors the visitor-debate reconciliation logic in `userdebate/pipeline.py::reconcile_stalled`.
