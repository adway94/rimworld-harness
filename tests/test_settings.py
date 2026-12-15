"""Model settings, the examples that ship, and the guard against publishing private things."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import httpx
import pytest

from rimharness import HOME, agents, engine, games, models

sys.path.insert(0, str(HOME / "scripts"))
import check_private  # noqa: E402

BOX = '[servers.box]\nurl = "http://box:1/v1/"\n'


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(models, "FILE", tmp_path / "models.toml")
    monkeypatch.setattr(agents, "FOLDER", tmp_path / "agents")
    monkeypatch.setattr(games, "SAVES", tmp_path)


def test_a_model_overrides_the_defaults() -> None:
    m, problems = models.parse(BOX + """
[defaults]
max_tokens = 5000
[defaults.request]
top_p = 0.9
[models."qwen3:8b"]
parallel = 2
[models."qwen3:8b".request]
temperature = 0.6
""")
    assert not problems and m.server("box").url == "http://box:1/v1"
    assert m.settings("other") == {**models.SETTINGS, "max_tokens": 5000, "request": {"top_p": 0.9}}
    own = m.settings("qwen3:8b")
    assert (own["parallel"], own["max_tokens"], own["request"]) == (2, 5000, {"top_p": 0.9, "temperature": 0.6})
    with pytest.raises(engine.Problem, match="no server named 'nope'"):
        m.server("nope")


@pytest.mark.parametrize(("text", "expected"), [
    ("[servers", "not valid TOML"), ("", "at least one server"), ('[servers.a]\nurl = "box"', "needs a url"),
    ('[servers.a]\nurl = "http://a"\nkey = "x"', "unknown setting key"), (BOX + "[modles]", "unknown section"),
    (BOX + "[defaults]\nmax_tokens = 0", "above 0"), (BOX + '[defaults]\nparallel = "2"', "0 = automatic"),
    (BOX + "[defaults]\nno_think = 1", "true or false"), (BOX + "[defaults]\nmax_token = 5", "unknown setting max_token"),
    (BOX + 'connect = "ssh box"', "must be a list"), (BOX + 'api_key_env = "sk-or-v1-123"', "Never write the key"),
    ("servers = 3", "must be a section")])
def test_mistakes_are_explained(text: str, expected: str) -> None:
    problems = models.parse(text)[1]
    assert expected in "; ".join(problems), problems
    models.FILE.write_text(text, encoding="utf-8")
    with pytest.raises(engine.Problem, match="/config"):
        models.load()


def test_servers_of_an_older_config_are_kept() -> None:
    engine.write_json(engine.CONFIG, {
        "server": "my box", "model": "m", "max_tokens": 8000, "mode": "steer", "servers": {
            "my box": {"url": "http://127.0.0.1:9/v1", "connect": ["ssh", "-L", 'C:\\x "y"']},
            "llama.cpp": {"url": "http://127.0.0.1:8080/v1"}}})
    cfg = engine.load_config()
    assert (cfg["server"], cfg["model"], cfg["mode"]) == ("my box", "m", "steer") and "servers" not in cfg
    m = models.load()
    assert m.server("my box").connect == ("ssh", "-L", 'C:\\x "y"') and m.settings("m")["max_tokens"] == 8000
    assert set(m.servers) == {"my box", "llama.cpp"}


def test_a_new_install_starts_from_the_example() -> None:
    cfg = engine.load_config()
    assert models.load().server(cfg["server"]).url == "http://127.0.0.1:8080/v1"
    assert models.load().settings("any") == models.SETTINGS


def test_the_example_is_valid_with_everything_uncommented() -> None:
    text = models.EXAMPLE.read_text(encoding="utf-8")
    full = "\n".join(x.removeprefix("# ") if x.startswith(("# [", "# url", "# connect", "# api_", "# max", "# par",
                                                           "# temp", "# top")) else x for x in text.splitlines())
    m, problems = models.parse(full)
    assert not problems and "openrouter" in m.servers and m.settings("qwen3:8b")["request"]["top_p"] == 0.95
    for f in (HOME / "examples/agents").glob("*.md"):
        a, problems = agents.parse(f.read_text(encoding="utf-8"))
        assert not problems and a.name == f.stem


def test_a_missing_key_is_explained_and_a_present_one_travels(monkeypatch: pytest.MonkeyPatch) -> None:
    s = models.parse(BOX + 'api_key_env = "BOX_KEY"')[0].server("box")
    monkeypatch.delenv("BOX_KEY", raising=False)
    with pytest.raises(engine.Problem, match="BOX_KEY"):
        s.headers()
    monkeypatch.setenv("BOX_KEY", "abc")
    assert s.headers() == {"Authorization": "Bearer abc"}
    assert models.parse(BOX)[0].server("box").headers() == {}


def test_a_snapshot_continues_in_its_own_save(tmp_path: Path) -> None:
    """The rotation deletes old snapshots: progress made from one must live somewhere else."""
    assert games._copy_name("Home (AI) t7") == "Home (AI) (from turn 7)"
    (tmp_path / "Home (AI) (from turn 7).rws").touch()
    again = games._copy_name("Home (AI) t7")
    assert again == "Home (AI) (from turn 7, 2)" and not games.TURN_SAVE.fullmatch(again)


# the samples are put together here so that this file does not trip the guard itself
@pytest.mark.parametrize(("path", "text"), [
    ("data/models.toml", ""), ("runs/1/rle.log", ""), ("Home.rws", ""), ("x/config.json", ""), (".env", ""),
    ("a.py", "key = 'sk-" + "or-v1-0123456789abcdef'"), ("a.py", "ghp" + "_" + "a" * 36), ("a.md", "me" + "@mail.com"),
    ("a.md", "C:" + "\\Users\\somebody\\x"), ("a.md", "http://192" + ".168.1.20:8080"), ("a.md", "box.tail1" + ".ts.net"),
    ("a.md", "100" + ".101.5.6"), ("a.md", "made by Player" + "One")])
def test_the_guard_sees_private_things(path: str, text: str) -> None:
    assert check_private.look(path, text, "PlayerOne")


def test_the_guard_lets_normal_things_pass() -> None:
    for text in ("http://127.0.0.1:8080/v1", "1.7.5028", "Co-Authored-By: X <noreply@anthropic.com>", "0.10.2",
                 "1+x@users.noreply.github.com", '"user@my-server"'):
        assert check_private.look("README.md", text, "PlayerOne") == []


@pytest.mark.skipif(not (HOME / ".git").exists() or not shutil.which("git"), reason="not a git checkout")
def test_the_repository_has_nothing_private() -> None:
    assert check_private.check() == []

def test_a_tunnel_gets_time_to_come_up(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def get(url: str, **kw: object) -> httpx.Response:
        calls.append(url)
        if len(calls) < 3:
            raise httpx.ConnectError("not yet")
        return httpx.Response(200, json={"data": [{"id": "m"}]}, request=httpx.Request("GET", url))

    opened: list[tuple[str, ...]] = []
    monkeypatch.setattr(engine.httpx, "get", get)
    monkeypatch.setattr(engine, "_connect", opened.append)
    box = models.parse(BOX + 'connect = ["open", "it"]')[0].servers
    assert engine.list_models(box) == {"box": [("m", "")]} and opened == [("open", "it")]


def test_installing_again_swaps_the_old_patch_for_the_new_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    sys.path.insert(0, str(HOME))
    import install

    rle = tmp_path / "RLE"
    rle.mkdir()
    (rle / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(rle)], check=True)
    patches = {n: tmp_path / f"{n}.patch" for n in ("two", "three")}
    for n, p in patches.items():
        p.write_text(f"--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-one\n+{n}\n", encoding="utf-8")
    monkeypatch.setattr(install, "RLE", rle)
    monkeypatch.setattr(install, "APPLIED", rle / ".rimharness.patch")

    def run(patch: Path) -> str:
        monkeypatch.setattr(install, "PATCH", patch)
        install.patched()
        return (rle / "a.txt").read_text(encoding="utf-8")

    assert run(patches["two"]) == "two\n" and run(patches["two"]) == "two\n"  # a second time changes nothing
    assert run(patches["three"]) == "three\n"  # an update of the harness
    (rle / "a.txt").write_text("changed by hand\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        run(patches["two"])
    assert (rle / "a.txt").read_text(encoding="utf-8") == "changed by hand\n"  # left as it was