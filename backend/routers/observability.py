"""Operator-only telemetry. No browser scripts or external resources."""
import os
from html import escape
from pathlib import Path
from secrets import compare_digest
from time import perf_counter

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from ..config import settings
from ..services.langsmith_service import enabled
from ..services.metrics import correlation, metrics, pricing, prometheus

basic = HTTPBasic(auto_error=False)
password_file = Path(__file__).resolve().parents[2] / ".observability-password"


def authorize(credentials: HTTPBasicCredentials = Depends(basic)):
    password = os.getenv("OBSERVABILITY_PASSWORD")
    if password is None:
        try:
            password = password_file.read_text(encoding="utf8").strip()
        except OSError:
            password = ""
    if len(password) < 16:
        raise HTTPException(404)
    if not credentials or credentials.username != "admin" or not compare_digest(
        credentials.password.encode(), password.encode()
    ):
        raise HTTPException(401, "Operator credentials required",
                            headers={"WWW-Authenticate": 'Basic realm="Counterpoint"' })


router = APIRouter(dependencies=[Depends(authorize)], include_in_schema=False)
headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
           "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"}


class Traffic:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or scope["path"] in {
            "/observability", "/observability/data", "/metrics"
        }:
            return await self.app(scope, receive, send)
        socket = scope["type"] == "websocket"
        status = 1000 if socket else 500
        start = perf_counter()
        error = ""
        with correlation() as request_id:
            async def capture(message):
                nonlocal status
                if message["type"] == "http.response.start":
                    status = message["status"]
                    message.setdefault("headers", []).append((b"x-request-id", request_id.encode()))
                elif message["type"] == "websocket.close":
                    status = message.get("code", 1000)
                await send(message)

            try:
                await self.app(scope, receive, capture)
            except BaseException as exc:
                error = type(exc).__name__
                raise
            finally:
                path = getattr(scope.get("route"), "path", "unmatched")
                method = scope.get("method", "WS")
                if method not in {"WS", "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
                    method = "OTHER"
                kind = "socket" if socket else "api"
                if (socket and status >= 1011) or (not socket and status >= 500):
                    error = error or str(status)
                metrics.event(f"{kind}_{status}")
                metrics.finish(kind, method + " " + path, perf_counter() - start, error, status=str(status))


@router.get("/metrics")
def scrape():
    return PlainTextResponse("\n".join(prometheus(metrics.snapshot())) + "\n",
                             media_type="text/plain; version=0.0.4", headers=headers)


@router.get("/observability/data")
def data(response: Response):
    response.headers.update(headers)
    return {**metrics.snapshot(), "model": settings.GROQ_MODEL_MAIN,
            "langsmith_configured": enabled(), "rates_per_million": pricing(), "fast_rates_per_million": pricing(True),
            "fast_model": settings.GROQ_MODEL_FAST}


def table(labels, records):
    head = "".join(f"<th>{escape(k)}</th>" for k in labels)
    body = "".join("<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in record)
                   + "</tr>" for record in records)
    if not body:
        return "<p>Waiting for activity.</p>"
    return f"<div><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


@router.get("/observability")
def dashboard():
    snapshot = metrics.snapshot()
    events = snapshot["events"]
    rows = sorted(snapshot["rows"], key=lambda r: (r["kind"], r["name"]))
    llm = [r for r in rows if r["kind"] == "llm"]
    tokens = sum(r["input_tokens"] + r["output_tokens"] for r in llm)
    cost = sum(r["total_cost"] for r in llm)
    estimate = f"${cost:.6f}" if any(r["priced"] for r in llm) else "Unavailable"
    if events.get("usage_missing") or events.get("unpriced_calls"):
        estimate += " (partial)" if estimate.startswith("$") else ""
    api = [r for r in rows if r["kind"] == "api"]
    hits = events.get("debate_hit", 0)
    reads = hits + events.get("debate_miss", 0)
    cards = [("HTTP requests", sum(r["calls"] for r in api)),
             ("HTTP server errors", sum(r["errors"] for r in api)),
             ("Groq calls", sum(r["calls"] for r in llm)), ("Reported tokens", f"{tokens:,}"),
             ("Estimated USD", estimate), ("Debate read hits", f"{hits / reads:.0%}" if reads else "No reads")]
    summary = "".join(f"<section>{label}<strong>{value}</strong></section>" for label, value in cards)
    operations = table(["Group", "Operation", "Calls", "Errors", "Mean ms", "P95 ms"],
        ((r["kind"], r["name"], r["calls"], r["errors"],
          round(1000*r["seconds"]/r["calls"], 1), r["p95_ms"]) for r in rows))
    usage = table(["Groq operation", "Input", "Output", "Priced calls", "Est. USD"],
        ((r["name"], r["input_tokens"], r["output_tokens"], r["priced"],
          round(r["total_cost"], 7) if r["priced"] else "-") for r in llm))
    counts = table(["Event", "Count"], sorted(events.items()))
    recent = table(["UTC", "Operation", "Result", "ms", "Correlation ID"],
        ((r["time"][11:19], r["name"], r["outcome"], r["ms"], r["trace"]) for r in snapshot["recent"]))
    template = Path(__file__).with_name("dashboard.html").read_text(encoding="utf8")
    return HTMLResponse(template.format(summary=summary, operations=operations, usage=usage,
        counts=counts, recent=recent, started=snapshot["started"][:19].replace("T", " "),
        model=escape(f"Main {settings.GROQ_MODEL_MAIN} / Fast {settings.GROQ_MODEL_FAST}"),
        tracing="configured" if enabled() else "off"),
        headers=headers)
