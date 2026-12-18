"""CS2 demo parsing (demoparser2).

Everything the planner needs comes from `parse_match()`, which is a single
events pass plus a cheap roster pass. The per-tick and grenade functions are
used later (M2) to export clip windows for the CS:GO replay server.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import math

import pandas as pd
from demoparser2 import DemoParser

TICKRATE = 64  # CS2 demos (FACEIT / Valve MM / HLTV) are 64 tick


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Round:
    number: int              # 1-based, real match rounds only (knife/warmup excluded)
    start_tick: int          # round_start (start of freeze time)
    freeze_end_tick: int     # round_freeze_end (players can move)
    end_tick: int            # round_end (winner decided)
    official_end_tick: int   # round_officially_ended / next round_start
    winner: str | None
    reason: str | None


@dataclass
class Death:
    tick: int
    round: int
    victim_steamid: str
    victim_name: str
    victim_team: int | None
    attacker_steamid: str | None     # None for world / bomb / fall damage
    attacker_name: str | None
    attacker_team: int | None
    weapon: str
    headshot: bool
    assister_name: str | None = None

    @property
    def is_kill(self) -> bool:
        """A real frag: has an attacker who is not the victim."""
        return bool(self.attacker_steamid) and self.attacker_steamid != self.victim_steamid

    @property
    def is_teamkill(self) -> bool:
        return (self.is_kill and self.attacker_team is not None
                and self.attacker_team == self.victim_team)


@dataclass
class Player:
    steamid: str
    name: str
    # round number -> team_num (2 = T, 3 = CT) for rounds the player was alive at freeze end
    rounds: dict[int, int] = field(default_factory=dict)
    crosshair: str = ""   # CS2 crosshair code ("CS" + 44 chars), see crosshair.py


@dataclass
class Match:
    demo_path: str
    map_name: str
    tickrate: int
    match_start_tick: int
    rounds: list[Round]
    deaths: list[Death]
    players: dict[str, Player]  # steamid -> Player

    @property
    def kills(self) -> list[Death]:
        return [d for d in self.deaths if d.is_kill]

    def round(self, number: int) -> Round:
        for r in self.rounds:
            if r.number == number:
                return r
        raise SystemExit(f"error: round {number} not in demo (rounds 1..{len(self.rounds)})")

    def round_of_tick(self, tick: int) -> Round | None:
        """Round whose [start_tick, official_end_tick) contains tick."""
        for r in self.rounds:
            if r.start_tick <= tick < r.official_end_tick:
                return r
        return None

    def find_player(self, query: str) -> Player:
        """Resolve --player: steamid, exact name (case-insensitive) or unique substring."""
        q = query.strip()
        if q in self.players:
            return self.players[q]
        ql = q.lower()
        exact = [p for p in self.players.values() if p.name.lower() == ql]
        if len(exact) == 1:
            return exact[0]
        partial = [p for p in self.players.values() if ql in p.name.lower()]
        if len(partial) == 1:
            return partial[0]
        names = ", ".join(sorted(p.name for p in self.players.values()))
        if not partial:
            raise SystemExit(f"error: no player matches '{query}'. Players: {names}")
        raise SystemExit(f"error: '{query}' is ambiguous ({', '.join(p.name for p in partial)})")

    def time_in_round(self, tick: int, rnd: Round) -> float:
        """Seconds since freeze end (negative during freeze time)."""
        return (tick - rnd.freeze_end_tick) / self.tickrate


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _sid(v) -> str | None:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    s = str(v).split(".")[0]
    return None if s in ("", "0", "None", "nan") else s


def _str(v) -> str | None:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    return str(v)


def _int(v) -> int | None:
    try:
        if v is None or (isinstance(v, float) and math.isnan(v)):
            return None
        return int(v)
    except (TypeError, ValueError):
        return None


def _ticks(df: pd.DataFrame | None) -> list[int]:
    if df is None or df.empty:
        return []
    return sorted(int(t) for t in df["tick"].tolist())


# --------------------------------------------------------------------------- #
# Match-level parsing
# --------------------------------------------------------------------------- #
def parse_match(demo_path: str | Path) -> Match:
    demo_path = str(demo_path)
    parser = DemoParser(demo_path)
    header = parser.parse_header()

    wanted = ["round_start", "round_freeze_end", "round_end", "round_officially_ended",
              "round_announce_match_start", "begin_new_match", "player_death"]
    # Note: list_game_events() omits round_start/round_end (demoparser2
    # synthesizes them), so don't filter on it; missing events are just absent.
    events = dict(parser.parse_events(wanted, player=["team_num"]))

    rounds = _build_rounds(events)
    match_start = rounds[0].start_tick if rounds else 0
    deaths = _build_deaths(events.get("player_death"), rounds)
    players = _build_roster(parser, rounds)

    # Names can change mid-demo; also pick up anyone only seen in death events.
    for d in deaths:
        for sid, name in ((d.attacker_steamid, d.attacker_name), (d.victim_steamid, d.victim_name)):
            if sid and sid not in players and name:
                players[sid] = Player(sid, name)

    return Match(
        demo_path=demo_path,
        map_name=header.get("map_name", "unknown"),
        tickrate=TICKRATE,
        match_start_tick=match_start,
        rounds=rounds,
        deaths=deaths,
        players=players,
    )


def _build_rounds(events: dict[str, pd.DataFrame]) -> list[Round]:
    """Rounds of the real match.

    The live match starts at the last `round_announce_match_start` (fires at the
    freeze end of round 1 after a knife round / restarts), falling back to the
    last `begin_new_match`. Each round is anchored on a round_freeze_end and
    takes the first round_end after it.
    """
    freeze_ends = _ticks(events.get("round_freeze_end"))
    round_ends = _ticks(events.get("round_end"))
    round_starts = _ticks(events.get("round_start"))
    official = _ticks(events.get("round_officially_ended"))
    announce = _ticks(events.get("round_announce_match_start"))
    begin = _ticks(events.get("begin_new_match"))

    if announce:
        live_from = announce[-1]
    elif begin:
        live_from = begin[-1]
    else:
        live_from = 0

    end_df = events.get("round_end")
    end_info = {}
    if end_df is not None and not end_df.empty:
        for _, row in end_df.iterrows():
            end_info[int(row["tick"])] = (_str(row.get("winner")), _str(row.get("reason")))

    fes = [t for t in freeze_ends if t >= live_from]
    rounds: list[Round] = []
    for i, fe in enumerate(fes):
        next_fe = fes[i + 1] if i + 1 < len(fes) else float("inf")
        ends = [e for e in round_ends if fe < e <= next_fe]
        if not ends:
            continue  # demo cut mid-round, or restart
        end = ends[0]
        prev_end = rounds[-1].end_tick if rounds else -1
        starts = [s for s in round_starts if prev_end < s <= fe]
        start = starts[-1] if starts else fe
        # Official end: next round_start / round_officially_ended after round_end.
        nxt = [t for t in official + round_starts if t > end]
        off = min(nxt) if nxt else end + 7 * TICKRATE
        if off > next_fe:
            off = next_fe
        winner, reason = end_info.get(end, (None, None))
        rounds.append(Round(len(rounds) + 1, start, fe, end, off, winner, reason))
    return rounds


def _build_deaths(df: pd.DataFrame | None, rounds: list[Round]) -> list[Death]:
    if df is None or df.empty:
        return []
    out: list[Death] = []
    for _, row in df.sort_values("tick").iterrows():
        tick = int(row["tick"])
        rnd = next((r for r in rounds if r.start_tick <= tick < r.official_end_tick), None)
        if rnd is None:
            continue  # warmup / knife round / between restarts
        out.append(Death(
            tick=tick,
            round=rnd.number,
            victim_steamid=_sid(row.get("user_steamid")) or "",
            victim_name=_str(row.get("user_name")) or "?",
            victim_team=_int(row.get("user_team_num")),
            attacker_steamid=_sid(row.get("attacker_steamid")),
            attacker_name=_str(row.get("attacker_name")),
            attacker_team=_int(row.get("attacker_team_num")),
            weapon=_str(row.get("weapon")) or "?",
            headshot=bool(row.get("headshot")),
            assister_name=_str(row.get("assister_name")),
        ))
    return out


def _build_roster(parser: DemoParser, rounds: list[Round]) -> dict[str, Player]:
    """Who was alive (i.e. playing, not a coach/spectator) at each freeze end."""
    if not rounds:
        return {}
    sample = {r.freeze_end_tick + 1: r.number for r in rounds}
    df = parser.parse_ticks(["team_num", "is_alive", "crosshair_code"], ticks=list(sample))
    players: dict[str, Player] = {}
    for _, row in df.iterrows():
        sid = _sid(row["steamid"])
        if not sid:
            continue
        p = players.setdefault(sid, Player(sid, str(row["name"])))
        p.name = str(row["name"])
        code = row.get("crosshair_code")
        if isinstance(code, str) and code:
            p.crosshair = code
        if bool(row["is_alive"]) and _int(row["team_num"]) in (2, 3):
            p.rounds[sample[int(row["tick"])]] = int(row["team_num"])
    # Drop coaches / casters that never played a round.
    return {sid: p for sid, p in players.items() if p.rounds}


# --------------------------------------------------------------------------- #
# Per-tick state, shots and grenades (used by the exporter)
# --------------------------------------------------------------------------- #
TICK_PROPS = [
    "X", "Y", "Z", "pitch", "yaw",
    "velocity_X", "velocity_Y", "velocity_Z",
    "is_alive", "health", "armor_value", "has_helmet", "has_defuser",
    "team_num", "duck_amount", "is_scoped", "zoom_lvl", "is_walking",
    "is_defusing", "is_airborne", "item_def_idx", "active_weapon_ammo", "balance",
    "weapon_skin_id", "weapon_paint_seed", "weapon_float",
    "glove_item_idx", "glove_paint_id", "glove_paint_seed", "glove_paint_float",
]


def parse_player_ticks(demo_path: str | Path, ticks: list[int],
                       steamids: list[str] | None = None,
                       props: list[str] | None = None) -> pd.DataFrame:
    """Per-tick player state at the given ticks (one demo pass)."""
    parser = DemoParser(str(demo_path))
    kwargs = {"ticks": sorted(set(int(t) for t in ticks))}
    if steamids:
        kwargs["players"] = [int(s) for s in steamids]
    df = parser.parse_ticks(props or TICK_PROPS, **kwargs)
    df["steamid"] = df["steamid"].astype(str)
    return df.sort_values(["tick", "steamid"]).reset_index(drop=True)


def parse_shots(demo_path: str | Path) -> pd.DataFrame:
    """All weapon_fire events (exact firing ticks): tick, user_steamid, weapon."""
    parser = DemoParser(str(demo_path))
    df = parser.parse_event("weapon_fire")
    df["user_steamid"] = df["user_steamid"].astype(str)
    return df[["tick", "user_steamid", "weapon"]].reset_index(drop=True)


@dataclass
class GrenadeThrow:
    entity_id: int
    kind: str                      # smoke | flash | he | molotov | incendiary | decoy
    thrower_steamid: str
    thrower_name: str
    tick: int                      # first tick the projectile exists
    origin: tuple[float, float, float]
    velocity: tuple[float, float, float]  # units/s, from the first two samples


_PROJECTILE_KIND = {
    "CSmokeGrenadeProjectile": "smoke",
    "CFlashbangProjectile": "flash",
    "CHEGrenadeProjectile": "he",
    "CMolotovProjectile": "molotov",      # incendiary decided from grenade_thrown
    "CDecoyProjectile": "decoy",
}


def parse_grenade_throws(demo_path: str | Path) -> list[GrenadeThrow]:
    """Throw point + initial velocity of every grenade projectile in the demo."""
    parser = DemoParser(str(demo_path))
    df = parser.parse_grenades()
    df = df[df["grenade_type"].isin(list(_PROJECTILE_KIND))].dropna(subset=["x", "y", "z"])

    # some demos (older CS2 builds) have no grenade_thrown event: weapon_fire
    # also fires on a throw, with the weapon as "weapon_incgrenade"
    thrown = parser.parse_event("grenade_thrown")
    if not isinstance(thrown, pd.DataFrame) or thrown.empty:
        thrown = parser.parse_event("weapon_fire")
    if not isinstance(thrown, pd.DataFrame) or thrown.empty:
        thrown = pd.DataFrame(columns=["tick", "user_steamid", "weapon"])
    thrown["user_steamid"] = thrown["user_steamid"].astype(str)
    weapon = thrown["weapon"].astype(str).str.removeprefix("weapon_")
    inc_throws = thrown[weapon == "incgrenade"]

    throws: list[GrenadeThrow] = []
    for ent, g in df.sort_values("tick").groupby("grenade_entity_id", sort=False):
        # entity ids get reused: split into separate throws on tick gaps
        g = g.reset_index(drop=True)
        gaps = (g["tick"].diff().fillna(1) > 1).cumsum()
        for _, seg in g.groupby(gaps):
            if len(seg) < 2:
                continue
            a, b = seg.iloc[0], seg.iloc[1]
            dt = max(int(b["tick"] - a["tick"]), 1) / TICKRATE
            kind = _PROJECTILE_KIND[str(a["grenade_type"])]
            sid = str(a["steamid"])
            if kind == "molotov":
                near = inc_throws[(inc_throws["user_steamid"] == sid)
                                  & ((inc_throws["tick"] - a["tick"]).abs() <= 16)]
                if not near.empty:
                    kind = "incendiary"
            throws.append(GrenadeThrow(
                entity_id=int(ent),
                kind=kind,
                thrower_steamid=sid,
                thrower_name=str(a["name"]),
                tick=int(a["tick"]),
                origin=(float(a["x"]), float(a["y"]), float(a["z"])),
                velocity=(float((b["x"] - a["x"]) / dt), float((b["y"] - a["y"]) / dt),
                          float((b["z"] - a["z"]) / dt)),
            ))
    throws.sort(key=lambda t: t.tick)
    return throws


def parse_bomb_events(demo_path: str | Path) -> pd.DataFrame:
    """bomb_planted / bomb_defused / bomb_exploded ticks (for flagging)."""
    parser = DemoParser(str(demo_path))
    out = []
    for name, df in parser.parse_events(["bomb_planted", "bomb_defused", "bomb_exploded"]):
        if df is not None and not df.empty:
            out.append(df.assign(event=name)[["tick", "event"]])
    return pd.concat(out) if out else pd.DataFrame(columns=["tick", "event"])


_DETONATE_EVENT = {
    "smokegrenade_detonate": "smoke",
    "flashbang_detonate": "flash",
    "hegrenade_detonate": "he",
    "inferno_startburn": "fire",       # molotov + incendiary
    "decoy_started": "decoy",
}


def parse_grenade_detonations(demo_path: str | Path) -> pd.DataFrame:
    """Where and when each grenade went off: kind, tick, user_steamid, x, y, z."""
    parser = DemoParser(str(demo_path))
    out = []
    for name, df in parser.parse_events(list(_DETONATE_EVENT)):
        if df is None or df.empty:
            continue
        df = df.assign(kind=_DETONATE_EVENT[name])
        df["user_steamid"] = df["user_steamid"].astype(str)
        out.append(df[["kind", "tick", "user_steamid", "x", "y", "z"]])
    if not out:
        return pd.DataFrame(columns=["kind", "tick", "user_steamid", "x", "y", "z"])
    return pd.concat(out).sort_values("tick").reset_index(drop=True)
