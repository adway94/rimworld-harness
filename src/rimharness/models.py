"""Where the models run and how to call each one: data/models.toml.

The file is private (git ignores data/) and never holds a key, only the name of the environment variable
that does. examples/models.toml documents every setting and is what a new install starts from.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass
from typing import Any

from rimharness import DATA, HOME

FILE = DATA / "models.toml"
EXAMPLE = HOME / "examples" / "models.toml"
SETTINGS: dict[str, Any] = {
    "parallel": 0,  # agents thinking at once; 0 = as many as the server has free
    "agent_timeout": 300,  # seconds
    "max_tokens": 10000,  # per answer, thinking included; must fit the model's context
    "no_think": False,
    "request": {},  # sent as is in every request: temperature, top_p, chat_template_kwargs...
}


class Problem(Exception):
    """Something the player has to know about, already worded for them."""


@dataclass(frozen=True)
class Server:
    name: str
    url: str  # OpenAI-compatible base URL, without a trailing slash
    connect: tuple[str, ...] = ()  # optional command that makes it reachable, e.g. an SSH tunnel
    api_key_env: str = ""

    def key(self) -> str:
        if not self.api_key_env:
            return ""
        if not (key := os.environ.get(self.api_key_env, "")):
            raise Problem(f"{self.name} needs its API key in the environment variable {self.api_key_env}. Set it and "
                          "open the app again.")
        return key

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {key}"} if (key := self.key()) else {}


@dataclass(frozen=True)
class Models:
    servers: dict[str, Server]
    defaults: dict[str, Any]
    models: dict[str, dict[str, Any]]

    def server(self, name: str) -> Server:
        if name not in self.servers:
            raise Problem(f"There is no server named '{name}'. Pick a model with /model or add the server with /config.")
        return self.servers[name]

    def settings(self, model: str) -> dict[str, Any]:
        """Built-in values, then [defaults], then the model's own."""
        own = self.models.get(model, {})
        return {**SETTINGS, **self.defaults, **own,
                "request": {**self.defaults.get("request", {}), **own.get("request", {})}}


def parse(text: str) -> tuple[Models, list[str]]:
    """(models, problems). Only a file without problems may be used."""
    empty = Models({}, {}, {})
    try:
        d = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return empty, [f"not valid TOML: {exc}"]
    problems = [f"unknown section [{k}]. Valid: servers, defaults, models" for k in d
                if k not in ("servers", "defaults", "models")]

    def table(v: Any, where: str) -> dict[str, Any]:
        if isinstance(v, dict):
            return v
        problems.append(f"{where} must be a section, like [{where}]")
        return {}

    def settings(v: Any, where: str) -> dict[str, Any]:
        out = {}
        for k, x in table(v, where).items():
            if k not in SETTINGS:
                problems.append(f"[{where}] unknown setting {k}. Valid: {', '.join(SETTINGS)}")
            elif type(x) is not type(SETTINGS[k]) or (type(x) is int and x < (k != "parallel")):
                kind = {bool: "true or false", int: "a whole number above 0", dict: "a section"}[type(SETTINGS[k])]
                problems.append(f"[{where}] {k} must be {kind}" + (" (0 = automatic)" if k == "parallel" else ""))
            else:
                out[k] = x
        return out

    servers = {}
    for name, s in table(d.get("servers", {}), "servers").items():
        where = f"servers.{name}"
        s = table(s, where)
        url, connect, env = s.get("url"), s.get("connect", []), s.get("api_key_env", "")
        if bad := [k for k in s if k not in ("url", "connect", "api_key_env")]:
            problems.append(f"[{where}] unknown setting {', '.join(bad)}. Valid: url, connect, api_key_env")
        if not isinstance(url, str) or not re.match(r"https?://[^/\s]+", url):
            problems.append(f'[{where}] needs a url, like "http://127.0.0.1:8080/v1"')
        elif not isinstance(connect, list) or not all(isinstance(x, str) for x in connect):
            problems.append(f'[{where}] connect must be a list, like ["ssh", "-fN", "my-tunnel"]')
        elif not isinstance(env, str) or (env and not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,60}", env)):
            problems.append(f"[{where}] api_key_env is the NAME of an environment variable, like OPENROUTER_API_KEY. "
                            "Never write the key itself here")
        else:
            servers[name] = Server(name, url.rstrip("/"), tuple(connect), env)
    if not servers and not problems:
        problems.append("it needs at least one server, like [servers.llama-cpp]")
    own = {m: settings(v, f"models.{m}") for m, v in table(d.get("models", {}), "models").items()}
    return Models(servers, settings(d.get("defaults", {}), "defaults"), own), problems


def load() -> Models:
    create()
    try:
        found, problems = parse(FILE.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError) as exc:
        raise Problem(f"Can't read {FILE}: {exc}") from exc
    if problems:
        raise Problem(f"models.toml has a problem, fix it with /config: {'; '.join(problems)}")
    return found


def create(old: dict[str, Any] | None = None) -> None:
    """Make the file if it does not exist, keeping the servers an older config.json had."""
    if FILE.exists():
        return
    FILE.parent.mkdir(parents=True, exist_ok=True)
    text = EXAMPLE.read_text(encoding="utf-8")
    if old and isinstance(old.get("servers"), dict):
        q = lambda v: json.dumps(v, ensure_ascii=False)  # noqa: E731 - a JSON string or list is valid TOML
        text = "# Model servers and how to call each model. examples/models.toml explains every setting.\n"
        for name, s in old["servers"].items():
            text += f"\n[servers.{q(name)}]\nurl = {q(s['url'])}\n"
            text += f"connect = {q(s['connect'])}\n" if s.get("connect") else ""
        kept = {k: old[k] for k in ("parallel", "agent_timeout", "max_tokens") if old.get(k, SETTINGS[k]) != SETTINGS[k]}
        if kept:
            text += "\n[defaults]\n" + "".join(f"{k} = {q(v)}\n" for k, v in kept.items())
    FILE.write_text(text, encoding="utf-8")
