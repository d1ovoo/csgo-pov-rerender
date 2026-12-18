"""Clip planning: turn selected kills into the minimum set of clips.

Modes:
  * player      every kill by one player
  * highlights  rounds where a player got at least N kills (3k, 4k, ace),
                one continuous clip per player and round

Rules:
  * each kill gets a window [tick - pad, tick + pad]
  * windows are clamped to the round's [freeze_end, official end]
  * windows are merged (overlapping OR touching) only when they share the same
    POV player and the same round -- standard interval merging; highlights
    always merge a player's round into one clip
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re

from .parser import Death, Match, Round

PACE_SECONDS = {"fast": 2, "chill": 10}


@dataclass
class Clip:
    index: int
    round: int
    pov_steamid: str
    pov_name: str
    start_tick: int
    end_tick: int
    kills: list[Death] = field(default_factory=list)
    output: str = ""              # final file name
    note: str = ""

    @property
    def duration_ticks(self) -> int:
        return self.end_tick - self.start_tick


# --------------------------------------------------------------------------- #
# Kill selection per mode
# --------------------------------------------------------------------------- #
def select_kills(match: Match, mode: str, player_sid: str | None = None,
                 min_kills: int = 3) -> list[Death]:
    """player: every kill by `player_sid`. highlights: the kills of every
    (round, player) with at least `min_kills` kills (teamkills don't count),
    limited to `player_sid` when given. "all" (every kill) is for tests."""
    kills = match.kills
    if mode == "player":
        kills = [k for k in kills if k.attacker_steamid == player_sid]
    elif mode == "highlights":
        groups: dict[tuple[int, str], list[Death]] = {}
        for k in kills:
            if not k.is_teamkill and (player_sid is None or k.attacker_steamid == player_sid):
                groups.setdefault((k.round, k.attacker_steamid), []).append(k)
        kills = [k for ks in groups.values() if len(ks) >= min_kills for k in ks]
    elif mode != "all":
        raise ValueError(mode)
    return sorted(kills, key=lambda k: k.tick)


# --------------------------------------------------------------------------- #
# Interval merging
# --------------------------------------------------------------------------- #
def round_bounds(rnd: Round, end_bound: str) -> tuple[int, int]:
    end = rnd.official_end_tick if end_bound == "official" else rnd.end_tick
    return rnd.freeze_end_tick, end


def plan_kill_clips(match: Match, kills: list[Death], pace: str,
                    end_bound: str = "official", one_per_round: bool = False) -> list[Clip]:
    """Pad, clamp and merge kill windows. `one_per_round` merges each player's
    kills in a round into one clip even when there is a gap between them."""
    pad = PACE_SECONDS[pace] * match.tickrate

    # Group by (round, POV player): never merge across rounds or POVs.
    groups: dict[tuple[int, str], list[Death]] = {}
    for k in kills:
        groups.setdefault((k.round, k.attacker_steamid), []).append(k)

    clips: list[Clip] = []
    for (round_no, sid), ks in groups.items():
        lo, hi = round_bounds(match.round(round_no), end_bound)
        windows = []
        for k in sorted(ks, key=lambda k: k.tick):
            # The kill itself must always be inside the clip, even if it happens
            # outside the bounds (e.g. a post-round frag with end_bound=round_end).
            s = max(k.tick - pad, min(lo, k.tick))
            e = min(k.tick + pad, max(hi, k.tick))
            windows.append([s, e, [k]])
        windows.sort(key=lambda w: w[0])

        merged = [windows[0]]
        for s, e, ks2 in windows[1:]:
            cur = merged[-1]
            if s <= cur[1] or one_per_round:     # overlap or touch
                cur[1] = max(cur[1], e)
                cur[2].extend(ks2)
            else:
                merged.append([s, e, ks2])

        name = match.players[sid].name if sid in match.players else ks[0].attacker_name
        for s, e, ks2 in merged:
            clips.append(Clip(0, round_no, sid, name, s, e, ks2))

    clips.sort(key=lambda c: (c.start_tick, c.pov_name.lower()))
    for i, c in enumerate(clips, 1):
        c.index = i
        c.output = clip_filename(match, c)
    return clips


# --------------------------------------------------------------------------- #
# Formatting
# --------------------------------------------------------------------------- #
def safe(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_")
    return s or "player"


def fmt_round_time(match: Match, rnd: Round, tick: int) -> str:
    """Time since freeze end as m:ss.s (prefixed '-' during freeze time)."""
    sec = match.time_in_round(tick, rnd)
    sign = "-" if sec < 0 else ""
    tenths = int(round(abs(sec) * 10))          # round first so 59.96 -> 1:00.0
    m, rem = divmod(tenths, 600)
    return f"{sign}{m}:{rem // 10:02d}.{rem % 10}"


def _fname_time(match: Match, rnd: Round, tick: int, up: bool = False) -> str:
    """Whole seconds since freeze end; start rounds down, end rounds up."""
    t = match.time_in_round(tick, rnd)
    sec = max(0, math.ceil(t) if up else math.floor(t))
    return f"{sec // 60}m{sec % 60:02d}s"


def clip_filename(match: Match, c: Clip) -> str:
    rnd = match.round(c.round)
    n = sum(1 for k in c.kills if k.attacker_steamid == c.pov_steamid)
    return (f"r{c.round:02d}_{safe(c.pov_name)}_{n}k_"
            f"{_fname_time(match, rnd, c.start_tick)}-{_fname_time(match, rnd, c.end_tick, up=True)}.mp4")


def describe_kill(k: Death) -> str:
    hs = " HS" if k.headshot else ""
    tk = " [TEAMKILL]" if k.is_teamkill else ""
    return f"{k.victim_name} ({k.weapon}{hs}){tk}"


def plan_to_dict(match: Match, clips: list[Clip], mode: str, options: dict) -> dict:
    out = {
        "demo": match.demo_path,
        "map": match.map_name,
        "tickrate": match.tickrate,
        "mode": mode,
        "options": options,
        "clips": [],
    }
    for c in clips:
        rnd = match.round(c.round)
        out["clips"].append({
            "index": c.index,
            "round": c.round,
            "pov_steamid": c.pov_steamid,
            "pov_name": c.pov_name,
            "start_tick": c.start_tick,
            "end_tick": c.end_tick,
            "duration_s": round(c.duration_ticks / match.tickrate, 2),
            "start_round_time": fmt_round_time(match, rnd, c.start_tick),
            "end_round_time": fmt_round_time(match, rnd, c.end_tick),
            "round_bounds": {
                "start_tick": rnd.start_tick,
                "freeze_end_tick": rnd.freeze_end_tick,
                "end_tick": rnd.end_tick,
                "official_end_tick": rnd.official_end_tick,
            },
            "output": c.output,
            "note": c.note,
            "kills": [{
                "tick": k.tick,
                "round_time": fmt_round_time(match, rnd, k.tick),
                "attacker": k.attacker_name,
                "attacker_steamid": k.attacker_steamid,
                "victim": k.victim_name,
                "victim_steamid": k.victim_steamid,
                "weapon": k.weapon,
                "headshot": k.headshot,
                "teamkill": k.is_teamkill,
            } for k in c.kills],
        })
    return out
