from datetime import date
from urllib.parse import urlsplit
from ..validation import validate

import httpx

from ..state import DebateState
from ...config import settings

NEWSAPI_URL = "https://newsapi.org/v2/top-headlines"
GNEWS_URL = "https://gnews.io/api/v4/top-headlines"


def _fetch_newsapi():
    if not settings.NEWSAPI_KEY:
        return None
    resp = httpx.get(
        NEWSAPI_URL,
        params={
            "apiKey": settings.NEWSAPI_KEY,
            "category": "general",
            "language": "en",
            "pageSize": 5,
        },
        timeout=10,
    )
    resp.raise_for_status()
    articles = resp.json().get("articles", [])
    return articles


def _fetch_gnews():
    if not settings.GNEWS_API_KEY:
        return None
    resp = httpx.get(
        GNEWS_URL,
        params={"apikey": settings.GNEWS_API_KEY, "lang": "en", "max": 5},
        timeout=10,
    )
    resp.raise_for_status()
    articles = resp.json().get("articles", [])
    return articles


def fetch_news_node(state: DebateState) -> DebateState:
    sources, excerpts, keywords, hosts = [], [], set(), set()
    for fetch in (_fetch_newsapi, _fetch_gnews):
        try:
            articles = fetch() or []
        except (httpx.HTTPError, ValueError):
            continue
        for article in articles:
            url = article.get("url") or ""
            parsed = urlsplit(url)
            title = article.get("title") or ""
            words = {w.strip(".,:?!") for w in title.lower().split() if len(w) >= 5}
            if not title or parsed.scheme not in ("http", "https") or not parsed.hostname:
                continue
            if parsed.hostname in hosts or (sources and len(words & keywords) < 2):
                continue
            text = "\n".join(article.get(k) or "" for k in ("title", "description", "content"))
            excerpt = check_article(text[:2000])
            if not sources:
                keywords = words
            hosts.add(parsed.hostname)
            sources.append({"url": url, "publisher": parsed.hostname})
            excerpts.append(f"[{len(sources)}] {excerpt}")
            if len(sources) == 3:
                break
        if len(sources) == 3:
            break
    if not sources:
        raise RuntimeError("No usable news available")
    return {"news_context": "\n\n".join(excerpts), "sources": sources,
            "date": state.get("date") or date.today().isoformat(),
            "guardrail_input_pass": True, "status": "fetching", "round": 1}


def check_article(text):
    from ..guardrails.input_guard import input_guard
    return validate(input_guard, text, "input")
