"""Looks one thing up in the RimWorld wiki when neither the game's data nor the guides know it.

Only the words of the question leave the computer. It takes a short excerpt of one page, with its address, and keeps
it, so the same question is not asked twice. The wiki is CC BY-SA 3.0; nothing of it belongs in this repository.
"""

from __future__ import annotations

import html
import json
import re
import time

import httpx

from rimharness import DATA, engine, knowledge, memory

URL = "https://rimworldwiki.com"
FILE = DATA / "wiki.json"
MOST = 700  # characters of an excerpt
DAYS = 30  # that an excerpt is kept
BUSY_S = 900  # without asking after the wiki says it gets too many requests

_quiet_until = memory.keep([0.0], "wiki._quiet_until")


def _kept() -> dict[str, dict[str, object]]:
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _api(**params: str | int) -> dict:
    r = httpx.get(f"{URL}/api.php", params={"format": "json", **params}, timeout=10, headers={"User-Agent": "rimworld-harness"})
    r.raise_for_status()
    return r.json()


def _paragraphs(page: str) -> list[str]:
    """The prose of a page, without tables, notes nor markup."""
    page = re.sub(r"(?s)<(table|style|script|sup)\b.*?</\1>", " ", page)
    found = re.findall(r"(?s)<(?:p|li)\b[^>]*>(.*?)</(?:p|li)>", page)
    plain = (" ".join(html.unescape(re.sub(r"<[^>]+>", "", x)).split()) for x in found)
    return [x for x in plain if len(x) > 60]


def titles(question: str) -> list[str]:
    """Page names that the question may hold, the longest first. The wiki's search only looks at names, and an agent
    asks whole sentences."""
    words = re.findall(r"[a-z0-9'-]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", question).lower())
    runs = [words[i:i + n] for n in (3, 2, 1) for i in range(len(words) - n + 1)]
    single = [[*r[:-1], r[-1][:-1]] for r in runs if r[-1].endswith("s") and len(r[-1]) > 3]
    known = [r for r in [*runs, *single] if len(r) > 1 or knowledge.words(r[0])]
    return list(dict.fromkeys(" ".join(r).capitalize() for r in sorted(known, key=len, reverse=True)))[:50]


def _page(question: str) -> tuple[str, str]:
    """(page, the name in the question that led to it), in one request."""
    wanted = titles(question)
    found = _api(action="query", titles="|".join(wanted), redirects=1)["query"]
    there = {p["title"] for p in found["pages"].values() if "missing" not in p and "invalid" not in p}
    leads = {x["from"]: x["to"] for x in [*found.get("normalized", []), *found.get("redirects", [])]}
    return next(((leads.get(t, t), t) for t in wanted if leads.get(t, t) in there), ("", ""))


def kept(question: str) -> bool:
    """Whether it was looked up already, so that it costs the wiki nothing."""
    return " ".join(knowledge.words(question)) in _kept()


def look_up(question: str) -> str:
    """"Page: excerpt (address)", or nothing. Never raises: the game goes on without the wiki."""
    asked = knowledge.words(question)
    key = " ".join(asked)
    if not asked or not engine.load_config()["wiki"]:
        return ""
    saved = _kept()
    if (old := saved.get(key)) and time.time() - float(old["at"]) < DAYS * 86400:  # type: ignore[arg-type]
        return str(old["text"])
    if time.time() < _quiet_until[0]:
        return ""
    try:
        text = ""
        title, name = _page(question)
        if title:
            told = _paragraphs(_api(action="parse", page=title, prop="text", redirects=1)["parse"]["text"]["*"])

            def fit(i: int) -> int:  # words cut short, so that heal finds healing; the thing itself counts the most
                return sum(w[:6] in told[i].lower() for w in asked) + 3 * (name.lower() in told[i].lower())

            best = sorted(range(len(told)), key=lambda i: (-fit(i), i))[:2]
            excerpt = " ".join(told[i] for i in sorted(best))[:MOST].rsplit(" ", 1)[0]
            text = f"{title}: {excerpt} ({URL}/wiki/{title.replace(' ', '_')})" if excerpt else ""
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 429:
            _quiet_until[0] = time.time() + BUSY_S
        return ""
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return ""
    engine.write_json(FILE, {**saved, key: {"text": text, "at": time.time()}})
    return text