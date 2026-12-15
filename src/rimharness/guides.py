"""How to play well, next to knowledge.py, which only says what things are.

Short pieces from three places: guide.md, written for this harness; the tips inside the player's own copy of the game;
and whatever guides the player leaves in data/guides/. The ones that fit the moment go in the prompts, and they answer
the agents' questions, before the wiki.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from rimharness import DATA, control, knowledge, memory, wiki

OWN = Path(__file__).with_name("guide.md")
FOLDER = DATA / "guides"
LONG = 900  # characters of a piece; longer sections are split
PER_TURN = 4  # pages of the wiki, for the whole team: it is somebody else's server
GOOD = 0.6  # of the words of a question that a piece must have to answer it

# The guides are in English and the player may not be: what orders and tasks are usually about.
ENGLISH = {
    "comida": "food", "alimento": "food", "hambre": "hunger food", "cocina": "kitchen cook", "cocinar": "cook meal",
    "cultivo": "crop field", "cultivar": "crop field", "sembrar": "crop field", "siembra": "crop field", "cosecha": "harvest crop",
    "arroz": "rice crop", "papa": "potato crop", "maiz": "corn crop", "congelador": "freezer cold", "heladera": "freezer cold",
    "freezer": "freezer cold", "frio": "cold winter", "invierno": "winter cold", "calor": "heat", "verano": "summer heat",
    "madera": "wood", "arbol": "tree wood", "talar": "tree wood", "piedra": "stone block", "bloque": "stone block",
    "acero": "steel", "componente": "component", "mina": "mining ore", "minar": "mining ore", "mineria": "mining ore",
    "habitacion": "room bedroom", "cuarto": "room", "dormitorio": "bedroom", "cama": "bed bedroom", "pared": "wall", "muro": "wall",
    "puerta": "door", "piso": "floor clean", "luz": "light", "techo": "roof", "deposito": "storage stockpile", "almacen": "storage stockpile",
    "despensa": "storage food", "guardar": "storage", "defensa": "defense raid", "defender": "defense raid", "ataque": "attack raid",
    "enemigo": "enemy raid", "fortaleza": "defense wall", "arma": "weapon", "torreta": "turret defense", "pelear": "fight combat",
    "combate": "fight combat", "herido": "wounded doctor", "herida": "wounded doctor", "sangre": "bleeding", "sangrar": "bleeding",
    "hemorragia": "bleeding wounded", "enfermo": "sick disease", "enfermedad": "disease sick", "infeccion": "infection disease",
    "medicina": "medicine doctor", "medico": "doctor wounded", "hospital": "hospital doctor", "animo": "mood", "humor": "mood",
    "moral": "mood", "recreacion": "recreation joy", "diversion": "recreation joy", "ocio": "recreation joy", "mesa": "table dining",
    "comedor": "dining table", "limpiar": "clean", "limpieza": "clean", "suciedad": "dirt clean", "fuego": "fire", "incendio": "fire",
    "caza": "hunting", "cazar": "hunting", "animal": "animal", "corral": "pen fence animal", "investigar": "research",
    "investigacion": "research", "electricidad": "electricity power", "energia": "power electricity", "bateria": "battery power",
    "trabajo": "work priority", "prioridad": "work priority", "comerciante": "trader", "comercio": "trade", "vender": "sell trade",
    "comprar": "buy trade", "riqueza": "wealth", "carcel": "prison prisoner", "prision": "prison prisoner", "prisionero": "prisoner",
    "reclutar": "recruit prisoner", "ropa": "clothes", "colono": "colonist",
}


@dataclass(frozen=True)
class Piece:
    title: str
    text: str
    source: str
    about: frozenset[str]  # words of the title and the keywords
    body: frozenset[str]


_pieces: list[Piece] = memory.keep([], "guides._pieces")
_seen: list[float] = memory.keep([], "guides._seen")  # when the player's guides changed last
_questions: dict[str, list[str]] = memory.keep({}, "guides._questions")
_answers: dict[str, list[tuple[str, list[str]]]] = memory.keep({}, "guides._answers")
_answered: list[int] = memory.keep([], "guides._answered")  # the game tick of the last answers


def _stems(text: str) -> list[str]:
    """Words cut short, so that deteriorate finds deterioration."""
    return list(dict.fromkeys(w[:6] for w in knowledge.words(text)))


def _piece(title: str, text: str, source: str, keywords: str = "") -> Piece:
    return Piece(title, text, source, frozenset(_stems(f"{title} {keywords}")), frozenset(_stems(text)))


def _split(text: str, name: str, source: str) -> list[Piece]:
    """The sections of a guide. A first line without a full stop holds the words that find the section."""
    out = []
    for part in re.split(r"(?m)^#{2,} +", text if re.search(r"(?m)^## ", text) else f"## {name}\n{text}")[1:]:
        title, _, body = part.partition("\n")
        lines = [x.strip() for x in body.strip().splitlines() if x.strip()]
        keywords = lines.pop(0) if len(lines) > 1 and not re.search(r"[.:!?]", lines[0]) else ""
        chunk = ""
        for line in [*lines, ""]:
            if chunk and (not line or len(chunk) + len(line) > LONG):
                out.append(_piece(title.strip(), chunk.strip(), source, keywords))
                chunk = ""
            chunk += line[:LONG] + " "
    return out


def pieces() -> list[Piece]:
    """Every piece there is, read again when the player changes a guide."""
    files = sorted(p for p in FOLDER.glob("*") if p.suffix.lower() in (".md", ".txt")) if FOLDER.is_dir() else []
    now = [len(files), *(p.stat().st_mtime for p in files)]
    if not _pieces or now != _seen:
        _seen[:] = now
        _pieces[:] = _split(OWN.read_text(encoding="utf-8"), "", "harness")
        for p in files:
            _pieces.extend(_split(p.read_text(encoding="utf-8", errors="replace"), p.stem, p.name))
        _pieces.extend(_piece(title, text, "game") for title, text in knowledge.tips())
    return _pieces


def english(text: str) -> str:
    """A text in the words of the guides; as it is when it has none to change."""
    words = knowledge.words(text)
    told = [ENGLISH.get(w) or next((e for k, e in ENGLISH.items() if w[:max(4, len(k) - 2)] == k[:max(4, len(k) - 2)]), "")
            for w in words]
    return " ".join(e or w for e, w in zip(told, words, strict=True)) if any(told) else text


def search(query: str, limit: int = 2, least: float = 0) -> list[Piece]:
    """The pieces that fit best. `least` is the part of the query's words that a piece must have."""
    asked, all_ = _stems(english(query)), pieces()
    in_how_many = Counter(w for p in all_ for w in p.about | p.body)
    weight = {w: math.log(1 + len(all_) / in_how_many[w]) for w in asked if in_how_many[w]}

    def score(p: Piece) -> float:
        s = sum(v * (3 if w in p.about else 1) for w, v in weight.items() if w in p.about or w in p.body)
        return s * (0.6 if p.source == "game" else 1)  # many of its tips are about the mouse and the windows

    good = [(score(p), p) for p in all_ if len((p.about | p.body) & set(asked)) >= max(1, least * len(asked))]
    out: list[Piece] = []
    for _, p in sorted((x for x in good if x[0] > 0), key=lambda x: -x[0]):
        if p.title not in {o.title for o in out}:
            out.append(p)
        if len(out) == limit:
            break
    return out


def text(query: str, limit: int) -> str:
    """What the guides say about the moment, for a prompt."""
    found = search(query, limit)
    return ("ADVICE for a moment like this (from guides on playing well; adapt it, the colony and the player come first):\n"
            + "\n".join(f"- {p.title}: {p.text}" for p in found)) if found else ""


# ---------------------------------------------------------------- questions

def ask(role: str, questions: object) -> None:
    """Keep what an agent asks, to answer it on its next prompt."""
    _questions[role] = [str(x).strip()[:120] for x in (questions if isinstance(questions, list) else []) if str(x).strip()][:3]


def look_up(tick: int) -> None:
    """Answer what was asked last turn: the tools, the game's own data, the guides and, if none says, the wiki."""
    if _answered == [tick]:  # the same turn thought again
        return
    _answered[:] = [tick]
    _answers.clear()
    left = [PER_TURN]
    for nth in range(3):  # everybody's first question before anybody's second
        for role, asked in _questions.items():
            if nth < len(asked):
                _answers.setdefault(role, []).append((asked[nth], _answer(role, asked[nth], left)))
    if _answers:
        control.report("questions", asked=[{"role": role, "question": q, "found": _source(found)}
                                           for role, told in _answers.items() for q, found in told])
    _questions.clear()


def _source(found: list[str]) -> str:
    """Where an answer came from, for the player: the most exact source wins."""
    if not found:
        return ""
    return "tools" if found[0].startswith("NOW: ") else "wiki" if found[-1].startswith("RimWorld wiki") else "game data and guides"


def _answer(role: str, question: str, left: list[int]) -> list[str]:
    from rimharness import tools  # it reads the guides too

    to_wiki = question.lower().startswith("wiki")
    q = re.sub(r"(?i)^wiki\W*", "", question)
    out = [f"NOW: {x}" for x in ([] if to_wiki else tools.numbers(q))]
    out += knowledge.search(q, 2 if to_wiki else 4)
    told = search(q, 2, GOOD)
    out += [f"{p.title}: {p.text}" for p in told]
    if (not told or to_wiki and len(q.split()) <= 3) and (left[0] > 0 or wiki.kept(english(q))):
        if not q.isascii():  # not in English: the wiki would open any page with a word like it
            return out
        left[0] -= not wiki.kept(english(q))
        if found := wiki.look_up(english(q)):
            control.report("wiki", agent=role, question=q, found=found[:200])
            out.append(f"RimWorld wiki, {found}")
    return out


def answers(role: str) -> str:
    """The questions of an agent with what was found, for its prompt."""
    if not (told := _answers.get(role)):
        return ""
    return "ANSWERS TO YOUR QUESTIONS FROM LAST TURN (game data, guides and wiki):\n" + "".join(
        f"Q: {q}\n" + ("".join(f"- {x}\n" for x in found) or "- nothing found\n") for q, found in told)