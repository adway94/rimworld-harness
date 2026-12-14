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

from rimharness import DATA, engine, knowledge

URL = "https://rimworldwiki.com"
FILE = DATA / "wiki.json"
MOST = 700  # characters of an excerpt
DAYS = 30  # that an excerpt is kept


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


def look_up(question: str) -> str:
    """"Page: excerpt (address)", or nothing. Never raises: the game goes on without the wiki."""
    asked = knowledge.words(question)
    key = " ".join(asked)
    if not asked or not engine.load_config()["wiki"]:
        return ""
    kept = _kept()
    if (old := kept.get(key)) and time.time() - float(old["at"]) < DAYS * 86400:  # type: ignore[arg-type]
        return str(old["text"])
    try:
        hits = _api(action="query", list="search", srsearch=question, srlimit=1)["query"]["search"]
        text = ""
        if hits:
            title = hits[0]["title"]
            told = _paragraphs(_api(action="parse", page=title, prop="text", redirects=1)["parse"]["text"]["*"])
            best = sorted(range(len(told)), key=lambda i: (-len(set(asked) & set(knowledge.words(told[i]))), i))[:3]
            excerpt = " ".join(told[i] for i in sorted(best))[:MOST].rsplit(" ", 1)[0]
            text = f"{title}: {excerpt} ({URL}/wiki/{title.replace(' ', '_')})" if excerpt else ""
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return ""
    engine.write_json(FILE, {**kept, key: {"text": text, "at": time.time()}})
    return text