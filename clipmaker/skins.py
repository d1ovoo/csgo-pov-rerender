"""CS:GO skin catalogue (from the CS:GO install) and default skins by name.

Reads csgo/scripts/items/items_game.txt and resource/csgo_english.txt from the
CS:GO legacy install, so config.json can name skins the way the game shows
them:

    "default_skins": {
        "AK-47": "Redline",
        "AWP": {"skin": "Asiimov", "wear": 0.05, "seed": 1},
        "USP-S": "Kill Confirmed"
    }

A default is used when the player had no skin on that weapon, or had a CS2
skin that doesn't exist in CS:GO.
"""
from __future__ import annotations

import difflib
import json
import re
from pathlib import Path

_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|([{}])|//[^\n]*')


def _parse_vdf(text: str) -> dict:
    """Minimal KeyValues parser. Repeated keys are merged (dict) or the last wins."""
    root: dict = {}
    stack = [root]
    key = None
    for m in _TOKEN.finditer(text):
        s, brace = m.group(1), m.group(2)
        if brace == "{":
            cur = stack[-1]
            node = cur.get(key)
            if not isinstance(node, dict):
                node = {}
                cur[key] = node
            stack.append(node)
            key = None
        elif brace == "}":
            if len(stack) > 1:
                stack.pop()
            key = None
        elif s is not None:
            if key is None:
                key = s
            else:
                stack[-1][key] = s
                key = None
    return root


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


class SkinIndex:
    def __init__(self, data: dict):
        self.paints: dict[int, dict] = {int(k): v for k, v in data["paints"].items()}
        self.weapons: dict[int, dict] = {int(k): v for k, v in data["weapons"].items()}
        self.pairs: set[tuple[str, str]] = {tuple(p) for p in data["pairs"]}

    def has_paint(self, paint: int) -> bool:
        return paint in self.paints

    def weapon_def(self, text: str) -> int | None:
        n = _norm(text)
        for d, w in self.weapons.items():
            if n in (_norm(w["display"]), _norm(w["class"]), _norm(w["class"].replace("weapon_", ""))):
                return d
        return None

    def paint_for(self, weapon_def: int, skin: str) -> int | None:
        """Paint kit id for a skin name on a weapon, e.g. "Gamma Doppler (Emerald)"."""
        m = re.match(r"\s*(.*?)\s*(?:\((.*)\))?\s*$", skin)
        name, phase = m.group(1), _norm(m.group(2) or "")
        n = _norm(name)
        cls = self.weapons[weapon_def]["class"]
        hits = [pid for pid, p in self.paints.items() if _norm(p["tag"]) == n]
        if phase:   # Doppler phases share one name: Ruby, Sapphire, Black Pearl, Emerald, Phase 1-4
            hits = [pid for pid in hits if phase in _norm(self.paints[pid]["name"])]
        on_weapon = [pid for pid in hits if (self.paints[pid]["name"], cls) in self.pairs]
        if not on_weapon:
            # knife/glove finishes are often missing from the loot lists, but
            # their internal name carries the item: cu_butterfly_lore
            token = re.sub(r"^weapon_(knife_)?|_gloves$|_gloves_.*$", "", cls)
            on_weapon = [pid for pid in hits if token and token in self.paints[pid]["name"]]
        if on_weapon:
            return min(on_weapon)
        return hits[0] if len(hits) == 1 else None

    def is_knife(self, d: int) -> bool:
        return 500 <= d < 600

    def is_gloves(self, d: int) -> bool:
        return self.weapons.get(d, {}).get("kind") == "gloves"

    def skins_for(self, weapon_def: int) -> list[str]:
        cls = self.weapons[weapon_def]["class"]
        return sorted({p["tag"] for p in self.paints.values() if (p["name"], cls) in self.pairs})


def _build(csgo_dir: Path) -> dict:
    items = _parse_vdf((csgo_dir / "scripts" / "items" / "items_game.txt")
                       .read_text(encoding="utf-8", errors="replace"))["items_game"]
    raw = (csgo_dir / "resource" / "csgo_english.txt").read_bytes()
    eng = _parse_vdf(raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff")
                     else raw.decode("utf-8", errors="replace"))
    tokens = {k.lower(): v for k, v in eng.get("lang", {}).get("Tokens", {}).items()}

    def loc(tag: str) -> str:
        return tokens.get(tag.lstrip("#").lower(), "")

    paints = {}
    for pid, p in items.get("paint_kits", {}).items():
        if isinstance(p, dict) and pid.isdigit() and int(pid) > 0:
            tag = loc(p.get("description_tag", ""))
            if tag:
                paints[pid] = {"name": p.get("name", ""), "tag": tag}

    prefabs = items.get("prefabs", {})

    def item_name(node: dict) -> str:
        seen = 0
        while node and seen < 10:
            if "item_name" in node:
                return loc(node["item_name"])
            node = prefabs.get(node.get("prefab", "").split(" ")[0], {})
            seen += 1
        return ""

    weapons = {}
    for d, it in items.get("items", {}).items():
        if not (isinstance(it, dict) and d.isdigit()):
            continue
        if it.get("name", "").startswith("weapon_"):
            weapons[d] = {"class": it["name"], "display": item_name(it) or it["name"], "kind": "weapon"}
        elif it.get("prefab") == "hands_paintable":
            weapons[d] = {"class": it["name"], "display": item_name(it) or it["name"], "kind": "gloves"}

    text = (csgo_dir / "scripts" / "items" / "items_game.txt").read_text(encoding="utf-8", errors="replace")
    pairs = sorted({(a, b) for a, b in re.findall(r'"\[(\w+)\](\w+)"', text)})
    return {"paints": paints, "weapons": weapons, "pairs": pairs}


def load_index(csgo_dir: Path, cache_dir: Path) -> SkinIndex:
    src = csgo_dir / "scripts" / "items" / "items_game.txt"
    stamp = f"v2-{src.stat().st_mtime_ns}-{src.stat().st_size}"
    cache = cache_dir / "csgo_skins.json"
    if cache.is_file():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if data.get("stamp") == stamp:
                return SkinIndex(data)
        except (ValueError, KeyError):
            pass
    data = _build(csgo_dir)
    data["stamp"] = stamp
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(data), encoding="utf-8")
    return SkinIndex(data)


def resolve_defaults(index: SkinIndex, spec: dict, log=print) -> dict[int, dict]:
    """config "default_skins" -> {weapon def index: {paint, seed, wear, label}}."""
    out = {}
    names = [w["display"] for w in index.weapons.values()]
    for weapon, val in (spec or {}).items():
        if isinstance(val, str):
            val = {"skin": val}
        if "|" in weapon and not val.get("skin"):   # "Butterfly Knife | Lore": ""
            weapon, val["skin"] = (x.strip() for x in weapon.split("|", 1))
        d = index.weapon_def(weapon)
        if d is None:
            near = [x for x in names if _norm(weapon) and _norm(weapon) in _norm(x)][:3] \
                or difflib.get_close_matches(weapon, names, n=3, cutoff=0.5)
            log(f"  default_skins: unknown weapon '{weapon}'" + (f" (did you mean {', '.join(near)}?)" if near else ""))
            continue
        paint = index.paint_for(d, str(val.get("skin", "")))
        if paint is None:
            near = difflib.get_close_matches(str(val.get("skin", "")), index.skins_for(d), n=4, cutoff=0.4)
            log(f"  default_skins: no CS:GO skin '{val.get('skin')}' for {index.weapons[d]['display']}"
                + (f" (did you mean {', '.join(near)}?)" if near else ""))
            continue
        out[d] = {"paint": paint, "seed": int(val.get("seed", 0)), "wear": float(val.get("wear", 0.01)),
                  "label": f"{index.weapons[d]['display']} | {index.paints[paint]['tag']}"}
    return out
