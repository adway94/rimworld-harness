"""Searchable game knowledge built from RimWorld's own data files (base game + DLC).

Reads the XML under <RimWorld>/Data, resolves ParentName inheritance and stores every object in
SQLite FTS5 with its English and Spanish names, so queries work in either language. Fully offline.

  python -m rimharness.knowledge build
  python -m rimharness.knowledge search "bed"
"""

from __future__ import annotations

import copy
import os
import re
import sqlite3
import sys
import tarfile
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path

from rimharness import DATA

DB = DATA / "knowledge.db"
VERSION = 12  # of what is stored for each object; an older index is built again

DEF_TYPES = {
    "ThingDef", "TerrainDef", "RecipeDef", "ResearchProjectDef", "HediffDef", "TraitDef",
    "IncidentDef", "GameConditionDef", "WorkTypeDef", "RoomRoleDef", "BiomeDef", "ThoughtDef",
    "MentalStateDef", "JoyKindDef", "StatDef", "StuffCategoryDef", "RoomStatDef",
}
STATS = {
    "MaxHitPoints": "hp", "WorkToBuild": "work_to_build", "WorkToMake": "work_to_make",
    "Beauty": "beauty", "Comfort": "comfort", "BedRestEffectiveness": "rest", "Nutrition": "nutrition",
    "MarketValue": "value", "DeteriorationRate": "deterioration", "MedicalPotency": "medical_potency",
    "Cleanliness": "cleanliness", "ResearchSpeedFactor": "research_speed", "ArmorRating_Sharp": "armor_sharp", "Flammability": "flammability",
}
MATERIAL = ("MaxHitPoints", "WorkToBuild", "Flammability", "Beauty", "MarketValue")  # what a material changes in what is made of it
# Players write in English or Spanish, so both sets of filler words are dropped.
STOPWORDS = set(
    "the an and are as at be build by can do does for from how i in is it make need of on or should that "
    "this to want we what which with priority first "
    "a al algo con cual de del el en es esta este hacer hay la las lo los mas me mi para pero poner por "
    "primero puede que se ser si sin su todo todos tu un una unas uno unos y ya construi construir "
    "construye quiero haceme hagan".split()
)


def data_dir() -> Path:
    """RimWorld's Data folder: RIMWORLD_DATA, or the usual Steam locations."""
    if os.environ.get("RIMWORLD_DATA"):
        return Path(os.environ["RIMWORLD_DATA"])
    for drive in "CDEFG":
        for library in ("SteamLibrary", "Program Files (x86)/Steam", "Steam"):
            p = Path(f"{drive}:/{library}/steamapps/common/RimWorld/Data")
            if p.is_dir():
                return p
    raise FileNotFoundError("RimWorld not found: set RIMWORLD_DATA to its Data folder")


def plain(s: str) -> str:
    s = unicodedata.normalize("NFD", s or "")
    return "".join(c for c in s if unicodedata.category(c) != "Mn").lower()


def words(s: str) -> list[str]:
    out: list[str] = []
    for w in re.findall(r"[a-z0-9]+", plain(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s))):
        if len(w) < 3 or w in STOPWORDS:
            continue
        # crude singular: beds -> bed, camas -> cama, paredes -> pared
        if len(w) > 5 and w.endswith("es") and w[-3] not in "aeiou":
            w = w[:-2]
        elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if w not in out:
            out.append(w)
    return out


# ---------------------------------------------------------------- reading the XML

def _merge(base: ET.Element, child: ET.Element) -> None:
    for c in child:
        if not isinstance(c.tag, str):
            continue
        if c.tag == "li":
            base.append(copy.deepcopy(c))
            continue
        previous = base.find(c.tag)
        if previous is None:
            base.append(copy.deepcopy(c))
        elif c.get("Inherit", "").lower() == "false" or len(c) == 0:
            base.remove(previous)
            base.append(copy.deepcopy(c))
        else:
            _merge(previous, c)


def load_defs(data: Path) -> list[tuple[str, str, ET.Element]]:
    raw: list[tuple[str, ET.Element]] = []
    parents: dict[tuple[str, str], ET.Element] = {}
    for pack in sorted(p for p in data.iterdir() if (p / "Defs").is_dir()):
        for f in (pack / "Defs").rglob("*.xml"):
            try:
                root = ET.parse(f).getroot()
            except ET.ParseError:
                continue
            for n in root:
                if not isinstance(n.tag, str):
                    continue
                if n.get("Name"):
                    parents[(n.tag, n.get("Name", ""))] = n
                raw.append((pack.name, n))

    memo: dict[int, ET.Element] = {}

    def resolve(n: ET.Element, depth: int = 0) -> ET.Element:
        if id(n) in memo:
            return memo[id(n)]
        p = parents.get((n.tag, n.get("ParentName", "")))
        if p is None or p is n or depth > 20:
            r = n
        else:
            r = copy.deepcopy(resolve(p, depth + 1))
            d = r.find("defName")
            if d is not None:
                r.remove(d)
            _merge(r, n)
        memo[id(n)] = r
        return r

    return [
        (pack, n.tag, resolve(n)) for pack, n in raw
        if n.tag in DEF_TYPES and n.get("Abstract", "").lower() != "true" and n.findtext("defName")
    ]


def load_spanish(data: Path) -> dict[tuple[str, str, str], str]:
    out: dict[tuple[str, str, str], str] = {}
    for pack in sorted(p for p in data.iterdir() if (p / "Languages").is_dir()):
        for t in sorted((pack / "Languages").glob("Spanish*.tar")):  # Latin American wins over Castilian
            with tarfile.open(t) as tf:
                for m in tf.getmembers():
                    hit = re.search(r"DefInjected/([^/]+)/.+\.xml$", m.name)
                    if not hit or not m.isfile():
                        continue
                    f = tf.extractfile(m)
                    try:
                        root = ET.fromstring(f.read()) if f else None
                    except ET.ParseError:
                        continue
                    for e in root if root is not None else ():
                        if isinstance(e.tag, str) and e.text and e.tag.count(".") == 1:
                            d, field = e.tag.split(".")
                            if field in ("label", "description"):
                                out[(hit.group(1), d, field)] = e.text.strip()
    return out


# ---------------------------------------------------------------- one line of facts per object

def _items(n: ET.Element, tag: str) -> list[str]:
    e = n.find(tag)
    return [] if e is None else [(c.text or "").strip() for c in e if (c.text or "").strip()]


def _pairs(n: ET.Element, tag: str) -> str:
    e = n.find(tag)
    return "" if e is None else ", ".join(f"{c.tag} {(c.text or '').strip()}" for c in e if c.tag != "li")


def _kind(def_type: str, n: ET.Element) -> str:
    if def_type != "ThingDef":
        return def_type.removesuffix("Def")
    if n.find("plant") is not None:
        return "Plant"
    if n.find("race") is not None:
        return "Creature"
    if n.findtext("category") == "Building" or n.find("building") is not None:
        return "Building" if n.find("designationCategory") is not None else "Structure"
    if n.find("apparel") is not None:
        return "Apparel"
    if n.find("tools") is not None or n.find("verbs") is not None:
        return "Weapon"
    return "Item"


def _creature(n: ET.Element) -> list[str]:
    """What tells whether an animal is worth taming."""
    p = [f"wildness {float(n.findtext('statBases/Wildness', '0') or 0):.1%}"] if n.findtext("race/body") else []
    for c in n.findall("comps/li"):
        for what, often in (("woolDef", "shearIntervalDays"), ("milkDef", "milkIntervalDays"), ("eggFertilizedDef", "eggLayIntervalDays")):
            if c.findtext(what):
                p.append(f"gives {c.findtext(what)}" + (f" every {c.findtext(often)} days" if c.findtext(often) else ""))
    if n.findtext("race/roamMtbDays"):
        p.append("needs a pen")
    if n.findtext("race/packAnimal", "").lower() == "true":
        p.append("carries loads in caravans")
    if n.findtext("race/predator", "").lower() == "true":
        p.append("hunts other animals")
    if (hurt := _num(n, "race/manhunterOnDamageChance")) > 0:  # the game's chance; the animal then hunts whoever is near
        p.append(f"turns on people when hurt {hurt:.0%} of the time, hunting included")
    if (failed := _num(n, "race/manhunterOnTameFailChance")) > 0:
        p.append(f"turns on people {failed:.0%} of the times taming fails")
    return p


def _num(n: ET.Element, tag: str, default: float = 0.0) -> float:
    try:
        return float(n.findtext(tag) or default)
    except ValueError:
        return default


def _weapon(n: ET.Element, shots: dict[str, float]) -> list[str]:
    """How hard a weapon hits, worked out from the game data as its own info card does."""
    gun = next((v for v in n.findall("verbs/li") if v.findtext("defaultProjectile")), None)
    if gun is not None:
        burst, damage = max(1, int(_num(gun, "burstShotCount", 1))), shots.get(gun.findtext("defaultProjectile", ""), 0.0)
        aim = _num(gun, "warmupTime") + _num(n, "statBases/RangedWeapon_Cooldown") + (burst - 1) * _num(gun, "ticksBetweenBurstShots") / 60
        rate = f", about {burst * damage / aim:.1f} damage per second" if damage and aim else ""
        return [f"ranged: range {_num(gun, 'range'):g}, damage {damage:g}" + (f" x{burst}" if burst > 1 else "") + rate]
    hits = [(_num(t, "power"), _num(t, "cooldownTime", 1) or 1) for t in n.findall("tools/li")]
    return [f"melee: about {max(p / c for p, c in hits):.1f} damage per second"] if hits else []


MAKES = 40  # products listed for one workbench


def _makes(defs: list[tuple[str, str, ET.Element]]) -> dict[str, list[str]]:
    """What each workbench makes, by def name: from its recipes, the recipes that name it and the things made at it."""
    products: dict[str, list[str]] = {}
    for _, def_type, e in defs:
        if def_type == "RecipeDef":
            products[e.findtext("defName", "")] = [li.tag for li in e.findall("products/*")] or [e.findtext("defName", "")]
    found: dict[str, list[str]] = {}
    for _, def_type, e in defs:
        d = e.findtext("defName", "")
        if def_type == "ThingDef" and _items(e, "recipes"):
            found.setdefault(d, []).extend(p for r in _items(e, "recipes") for p in products.get(r, []))
        if def_type == "RecipeDef":
            for bench in _items(e, "recipeUsers"):
                found.setdefault(bench, []).extend(products.get(d, []))
        if def_type == "ThingDef":
            for bench in _items(e, "recipeMaker/recipeUsers"):
                found.setdefault(bench, []).append(d)
    return {b: list(dict.fromkeys(ps)) for b, ps in found.items()}


def benches() -> list[tuple[str, str]]:
    """(def, facts) of every workbench of the game, with what it makes."""
    if not ready():
        return []
    con = _connect()
    try:
        return con.execute("SELECT def, facts FROM entry WHERE kind = 'Building' AND facts LIKE '%; makes %'").fetchall()
    finally:
        con.close()


def kinds(defs: list[str]) -> dict[str, tuple[str, str]]:
    """(kind, facts) of these objects, by def name."""
    if not defs or not ready():
        return {}
    con = _connect()
    try:
        return {d: (k, f) for d, k, f in con.execute(
            f"SELECT def, kind, facts FROM entry WHERE type = 'ThingDef' AND def IN ({','.join('?' * len(defs))})", defs)}
    finally:
        con.close()


def materials(categories: list[str]) -> list[tuple[str, str]]:
    """(def, facts) of every material of those stuff categories."""
    if not ready():
        return []
    con = _connect()
    try:
        found = con.execute("SELECT def, facts FROM entry WHERE type = 'ThingDef' AND facts LIKE '%; material %'").fetchall()
    finally:
        con.close()
    return [(d, f) for d, f in found
            if set(f.split("; material ", 1)[1].split(":", 1)[0].split(";", 1)[0].split("/")) & set(categories)]


def describe(def_type: str, n: ET.Element, shots: dict[str, float] | None = None) -> tuple[str, str]:
    """(kind, facts line) for one object. shots: damage of each projectile, by def name, for the guns."""
    kind = _kind(def_type, n)
    p = [f"{n.findtext('defName', '')} [{kind}]"]
    if kind == "Weapon":
        p += _weapon(n, shots or {})
    if kind == "Building":
        s = re.findall(r"\d+", n.findtext("size", "(1,1)"))
        p.append(f"size {s[0]}x{s[1]}" if len(s) == 2 else "size 1x1")
        p.append(f"menu {n.findtext('designationCategory')}")
        cost = []
        if int(float(n.findtext("costStuffCount", "0") or 0)) > 0:
            cost.append(f"{n.findtext('costStuffCount')} of stuff ({'/'.join(_items(n, 'stuffCategories')) or 'any'})")
        if _pairs(n, "costList"):
            cost.append(_pairs(n, "costList"))
        p.append("cost " + (" + ".join(cost) or "free"))
        if n.findtext("passability") in ("PassThroughOnly", "Impassable"):  # nobody can stand on it, nor use another thing from it
            p.append("impassable" if n.findtext("passability") == "Impassable" else "walked through, not stood on")
        if n.findtext("hasInteractionCell", "").lower() == "true":  # the game refuses it where that cell is blocked
            dx, _, dz = (int(v) for v in re.findall(r"-?\d+", n.findtext("interactionCellOffset", "(0,0,0)"))[:3])
            p.append(f"used from the cell at offset (x {dx}, z {dz})")
        if n.findtext("constructionSkillPrerequisite"):
            p.append(f"needs Construction {n.findtext('constructionSkillPrerequisite')}")
        for c in n.findall("comps/li"):
            w = c.findtext("basePowerConsumption")
            if w and float(w) != 0:
                p.append(f"power {'produces' if float(w) < 0 else 'uses'} {abs(float(w)):g}W")
            fuel = _items(c, "fuelFilter/thingDefs")
            if fuel:
                p.append("fuel " + "/".join(fuel))
    elif def_type == "TerrainDef" and _pairs(n, "costList"):
        p.append("cost " + _pairs(n, "costList"))
    elif def_type == "ThingDef" and _pairs(n, "costList"):
        p.append("made from " + _pairs(n, "costList"))
    if def_type == "ThingDef" and n.find("recipeMaker/recipeUsers") is not None:
        p.append("made at " + "/".join(_items(n, "recipeMaker/recipeUsers")[:4]))
    if kind == "Creature":
        p += _creature(n)
    if def_type == "RoomStatDef" and n.find("scoreStages") is not None:
        p.append("stages " + ", ".join(f"{li.findtext('label', '')} from {li.findtext('minScore', '0')}"
                                       for li in n.findall("scoreStages/li")))
    plant = n.find("plant") if kind == "Plant" else None
    if plant is not None:
        for tag, name in (("growDays", "grow_days"), ("harvestYield", "yield"), ("harvestedThingDef", "gives"),
                          ("sowMinSkill", "needs Plants skill"), ("fertilityMin", "min_fertility")):
            if plant.findtext(tag):
                p.append(f"{name} {plant.findtext(tag)}")
    if def_type == "RecipeDef":
        ingredients = []
        for li in n.findall("ingredients/li"):
            what = _items(li, "filter/thingDefs") or _items(li, "filter/categories")
            ingredients.append(f"{li.findtext('count', '1')} {'/'.join(what[:4])}")
        if ingredients:
            p.append("ingredients " + " + ".join(ingredients))
        if _pairs(n, "products"):
            p.append("produces " + _pairs(n, "products"))
        if _items(n, "recipeUsers"):
            p.append("made at " + "/".join(_items(n, "recipeUsers")[:4]))
        if _pairs(n, "skillRequirements"):
            p.append("needs skill " + _pairs(n, "skillRequirements"))
    if def_type == "ResearchProjectDef":
        p.append(f"cost {n.findtext('baseCost', '?')}, tech {n.findtext('techLevel', '?')}")
        if _items(n, "prerequisites"):
            p.append("after " + ", ".join(_items(n, "prerequisites")))
        if n.findtext("requiredResearchBuilding"):
            p.append(f"needs bench {n.findtext('requiredResearchBuilding')}")
    stuff = n.find("stuffProps")
    if def_type == "ThingDef" and stuff is not None and _items(stuff, "categories"):
        changes = []
        for stat in MATERIAL:
            f, o = stuff.findtext(f"statFactors/{stat}"), stuff.findtext(f"statOffsets/{stat}")
            if f or o:
                changes.append(f"{STATS[stat]} " + " ".join(x for x in (f"+{o}" if o else "", f"x{f}" if f else "") if x))
        p.append(f"material {'/'.join(_items(stuff, 'categories'))}" + (": " + ", ".join(changes) if changes else ""))
    research = _items(n, "researchPrerequisites") + [
        x for x in (n.findtext("researchPrerequisite"), n.findtext("recipeMaker/researchPrerequisite")) if x
    ]
    if research:
        p.append("requires research " + ", ".join(dict.fromkeys(research)))
    stats = n.find("statBases")
    if stats is not None:
        v = [f"{STATS[c.tag]} {(c.text or '').strip()}" for c in stats if c.tag in STATS]
        if v:
            p.append(", ".join(v))
    return kind, "; ".join(p)


def ready() -> bool:
    """Whether the index is there and up to date."""
    if not DB.exists():
        return False
    con = _connect()
    try:
        return con.execute("PRAGMA user_version").fetchone()[0] == VERSION
    finally:
        con.close()


def _read_tips(data: Path) -> list[tuple[str, str]]:
    """What the game itself teaches, without the parts about its windows, the mouse or the keyboard."""
    out = []
    for f in (f for pack in sorted(data.iterdir()) for f in (pack / "Defs").rglob("*.xml")):
        raw = f.read_bytes()
        if b"<ConceptDef" not in raw and b"<TipSetDef" not in raw:
            continue
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            continue
        out += [(n.findtext("label") or "", n.findtext("helpText") or "") for n in root.iter("ConceptDef")]
        out += [("Tip", x) for n in root.iter("TipSetDef") for x in _items(n, "tips")]
    clean = ((title.strip().capitalize(), re.sub(r"\\n|\s+", " ", text).strip()) for title, text in out)
    return [(title, text) for title, text in clean
            if text and not re.search(r"(?i)\{|click|mouse|button|camera|\btab\b|hotkey|controller", f"{title} {text}")]


def tips() -> list[tuple[str, str]]:
    """(title, text) of the game's own advice."""
    if not ready():
        return []
    con = _connect()
    try:
        return con.execute("SELECT title, text FROM tip").fetchall()
    finally:
        con.close()


def build() -> int:
    data = data_dir()
    spanish = load_spanish(data)
    DB.parent.mkdir(parents=True, exist_ok=True)
    tmp = DB.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    con.execute(f"PRAGMA user_version = {VERSION}")
    con.execute("CREATE TABLE tip(title TEXT, text TEXT)")
    con.executemany("INSERT INTO tip VALUES(?,?)", _read_tips(data))
    con.execute("CREATE TABLE entry(id INTEGER PRIMARY KEY, def TEXT, type TEXT, kind TEXT, pack TEXT, "
                "label TEXT, label_es TEXT, facts TEXT, description TEXT)")
    con.execute("CREATE VIRTUAL TABLE idx USING fts5(name, body, tokenize='unicode61 remove_diacritics 2')")
    seen: set[tuple[str, str]] = set()
    count = 0
    defs = load_defs(data)
    shots = {e.findtext("defName", ""): _num(e, "projectile/damageAmountBase") for _, t, e in defs if e.find("projectile") is not None}
    makes = _makes(defs)
    for pack, def_type, e in defs:
        d = e.findtext("defName", "")
        if (def_type, d) in seen:
            continue
        seen.add((def_type, d))
        label = (e.findtext("label") or "").strip()
        text = re.sub(r"\s+", " ", (e.findtext("description") or "").replace("\\n", " ")).strip()
        label_es = spanish.get((def_type, d, "label"), "")
        text_es = spanish.get((def_type, d, "description"), "")
        if not (label or text):
            continue
        kind, facts = describe(def_type, e, shots)
        if kind == "Building" and makes.get(d):
            facts += "; makes " + ", ".join(makes[d][:MAKES])
        count += 1
        con.execute("INSERT INTO entry VALUES(?,?,?,?,?,?,?,?,?)",
                    (count, d, def_type, kind, pack, label, label_es, facts, text))
        con.execute("INSERT INTO idx(rowid, name, body) VALUES(?,?,?)", (
            count, " ".join(words(f"{d} {label} {label_es}")), " ".join(words(f"{facts} {text} {text_es}"))))
    con.commit()
    con.close()
    os.replace(tmp, DB)
    return count


# ---------------------------------------------------------------- search

_WEIGHT = {"Building": 3.0, "Plant": 1.5, "ResearchProject": 1.3, "Item": 1.2, "Recipe": 0.9, "Terrain": 0.9,
           "Structure": 0.5, "Stat": 0.5, "Thought": 0.4, "RoomRole": 0.3, "WorkType": 0.3}


def _connect() -> sqlite3.Connection:
    return sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)


def search(query: str, limit: int = 6) -> list[str]:
    """Entries closest to the query (English, Spanish or a def name)."""
    terms = words(query)[:24]
    if not terms or not DB.exists():
        return []
    con = _connect()
    try:
        rows = con.execute(
            "SELECT e.facts, e.label, e.label_es, e.description, e.kind, e.def, bm25(idx, 8.0, 1.0) "
            "FROM idx JOIN entry e ON e.id = idx.rowid WHERE idx MATCH ? ORDER BY 7 LIMIT 80",
            (" OR ".join(f'"{w}"' for w in terms),),
        ).fetchall()
    finally:
        con.close()
    asked = set(terms)

    def score(r: tuple) -> float:
        s = -r[6] * _WEIGHT.get(r[4], 0.8)
        # the full name appears in the query
        return s * 2 if any(set(words(x or "")) <= asked for x in (r[5], r[1], r[2]) if words(x or "")) else s

    rows.sort(key=score, reverse=True)
    out: dict[str, str] = {}
    for facts, label, label_es, text, _kind_, d, _ in rows:
        name = label + (f" / {label_es}" if label_es and label_es != label else "")
        out.setdefault(d, f"{facts} | {name}: {text[:180]}")
        if len(out) == limit:
            break
    return list(out.values())


def menu(name: str) -> list[tuple[str, str]]:
    """(def, facts) of the buildings in a menu of the game's build menu."""
    if not DB.exists():
        return []
    con = _connect()
    try:
        return con.execute("SELECT def, facts FROM entry WHERE kind = 'Building' AND lower(facts) LIKE ? ORDER BY def",
                           (f"%; menu {name.strip().lower()};%",)).fetchall()
    finally:
        con.close()


def menus() -> list[str]:
    """The menus of the game's build menu."""
    if not DB.exists():
        return []
    con = _connect()
    try:
        found = (f.split("; menu ", 1)[1].split(";", 1)[0] for (f,) in con.execute(
            "SELECT facts FROM entry WHERE kind = 'Building' AND facts LIKE '%; menu %'"))
        return sorted(set(found) - {"", "None"})
    finally:
        con.close()


def weapons() -> list[tuple[str, str]]:
    """(def name, facts line) of every weapon of the game."""
    if not ready():
        return []
    con = _connect()
    try:
        return [(d, f) for d, f in con.execute("SELECT def, facts FROM entry WHERE kind = 'Weapon'")]
    finally:
        con.close()


def facts(defs: list[str]) -> list[str]:
    """Facts lines for specific objects, without description."""
    if not DB.exists():
        return []
    con = _connect()
    try:
        found = dict(con.execute(
            f"SELECT def, facts FROM entry WHERE type IN ('ThingDef', 'TerrainDef') AND def IN ({','.join('?' * len(defs))})", defs))
    finally:
        con.close()
    return [found[d] for d in defs if d in found]


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    if sys.argv[1:2] == ["build"]:
        print(f"{build()} entries in {DB} ({DB.stat().st_size / 1e6:.1f} MB)")
    elif sys.argv[1:2] == ["search"]:
        print("\n".join("- " + x for x in search(" ".join(sys.argv[2:]))) or "no results")
    else:
        print(__doc__)


def room_stat(name: str) -> str:
    """A room stat of the game with its stages, as its data has them."""
    if not ready():
        return ""
    con = _connect()
    try:
        row = con.execute("SELECT facts FROM entry WHERE kind = 'RoomStat' AND def = ?", (name,)).fetchone()
        return row[0] if row else ""
    finally:
        con.close()
