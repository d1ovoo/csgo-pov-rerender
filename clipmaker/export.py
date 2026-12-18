"""Export clip windows for the CS:GO replay plugin (csreplay.sp).

For every clip two files are written:

  <clip_id>.kv   KeyValues text: players, weapon table, kills, grenades, score,
                 round clock, frame range.  Read with KeyValues.ImportFromFile.
  <clip_id>.bin  little-endian int32/float32 cells, streamed one frame per tick:
                   header   : HEADER_CELLS cells (see below)
                   frames   : num_frames * num_players * CELLS cells

The played window starts LEAD_IN seconds before the clip (but never before the
round's freeze end) so smokes that are already up, earlier deaths and the
killfeed are in the right state; SourceTV recording only starts PREROLL seconds
before the clip.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import json

import numpy as np
import pandas as pd

from .parser import (Match, Round, TICK_PROPS, parse_player_ticks, parse_shots,
                     parse_grenade_throws, parse_grenade_detonations, parse_bomb_events)
from .planner import Clip, safe

MAGIC = 0x50525343          # "CSRP"
VERSION = 1
HEADER_CELLS = 8            # magic, version, num_frames, num_players, cells, first_tick, tickrate, record_frame
CELLS = 16                  # per player per frame

# per-player cell layout (keep in sync with csreplay.sp)
C_FLAGS, C_X, C_Y, C_Z, C_PITCH, C_YAW, C_VX, C_VY, C_VZ, C_HEALTH, C_ARMOR, \
    C_WEAPON, C_AMMO, C_DUCK, C_ZOOM, C_MONEY = range(CELLS)

F_ALIVE, F_FIRE, F_SCOPED, F_AIRBORNE, F_WALKING, F_DEFUSING, F_HELMET, F_DEFUSER, F_DUCKING = \
    (1 << i for i in range(9))

LEAD_IN_S = 20.0
MIN_LEAD_IN_S = 8          # see export_clips: CS:GO's own restart must happen before recording
PREROLL_S = 4               # recorded before the clip: the CS:GO HUD needs ~3 s to appear in demo playback
SMOOTH_WINDOW = 5           # ticks, odd; 1 disables smoothing
ROUND_TIME_S = 115          # CS2 competitive round time (1:55)

# CS2 item definition index -> CS:GO classname (the indices are shared)
WEAPON_BY_DEF = {
    1: "weapon_deagle", 2: "weapon_elite", 3: "weapon_fiveseven", 4: "weapon_glock",
    7: "weapon_ak47", 8: "weapon_aug", 9: "weapon_awp", 10: "weapon_famas",
    11: "weapon_g3sg1", 13: "weapon_galilar", 14: "weapon_m249", 16: "weapon_m4a1",
    17: "weapon_mac10", 19: "weapon_p90", 23: "weapon_mp5sd", 24: "weapon_ump45",
    25: "weapon_xm1014", 26: "weapon_bizon", 27: "weapon_mag7", 28: "weapon_negev",
    29: "weapon_sawedoff", 30: "weapon_tec9", 31: "weapon_taser", 32: "weapon_hkp2000",
    33: "weapon_mp7", 34: "weapon_mp9", 35: "weapon_nova", 36: "weapon_p250",
    38: "weapon_scar20", 39: "weapon_sg556", 40: "weapon_ssg08",
    43: "weapon_flashbang", 44: "weapon_hegrenade", 45: "weapon_smokegrenade",
    46: "weapon_molotov", 47: "weapon_decoy", 48: "weapon_incgrenade", 49: "weapon_c4",
    60: "weapon_m4a1_silencer", 61: "weapon_usp_silencer", 63: "weapon_cz75a",
    64: "weapon_revolver",
}
KNIFE_DEFS = {41, 42, 59} | set(range(500, 600))

# CS:GO knife item definitions (the bot gets the player's real knife model)
KNIFE_CLASS = {
    500: "weapon_bayonet", 503: "weapon_knife_css", 505: "weapon_knife_flip",
    506: "weapon_knife_gut", 507: "weapon_knife_karambit", 508: "weapon_knife_m9_bayonet",
    509: "weapon_knife_tactical", 512: "weapon_knife_falchion", 514: "weapon_knife_survival_bowie",
    515: "weapon_knife_butterfly", 516: "weapon_knife_push", 517: "weapon_knife_cord",
    518: "weapon_knife_canis", 519: "weapon_knife_ursus", 520: "weapon_knife_gypsy_jackknife",
    521: "weapon_knife_outdoor", 522: "weapon_knife_stiletto", 523: "weapon_knife_widowmaker",
    525: "weapon_knife_skeleton",
}

NADE_CLASS = {
    "smoke": "smokegrenade_projectile",
    "flash": "flashbang_projectile",
    "he": "hegrenade_projectile",
    "molotov": "molotov_projectile",
    "incendiary": "molotov_projectile",   # + m_bIsIncGrenade
    "decoy": "decoy_projectile",
}


def weapon_for(def_idx, team: int, knife: tuple[str, int] | None = None) -> tuple[str, int] | None:
    """(CS:GO classname to give, CS:GO item definition index) or None.
    Any knife becomes `knife` (the player's real or default knife, see
    _knife_choice) or else the default team knife."""
    if def_idx is None or (isinstance(def_idx, float) and np.isnan(def_idx)):
        return None
    d = int(def_idx)
    if d in KNIFE_DEFS:
        if knife:
            return knife
        return ("weapon_knife_t", 59) if team == 2 else ("weapon_knife", 42)
    name = WEAPON_BY_DEF.get(d)
    return (name, d) if name else None


@dataclass
class ExportedClip:
    clip_id: str
    kv_path: Path
    bin_path: Path
    first_tick: int
    num_frames: int
    record_frame: int
    clip_start_frame: int
    clip_end_frame: int
    warnings: list[str]
    default_skins: list[str] = field(default_factory=list)   # labels of defaults used


def _skins_of(pdf: pd.DataFrame, defaults: dict | None = None, has_paint=None,
              used: list | None = None) -> dict:
    """Weapon skins a player used in the window: {def index: {paint, seed, wear}}.

    CS2 and CS:GO share paint kit ids for skins that existed in CS:GO. A weapon
    with no skin, or with a CS2-only skin (has_paint false), gets the user's
    default skin for that weapon when config.json has one (see skins.py)."""
    out = {}
    if pdf.empty:
        return out
    if "weapon_skin_id" in pdf:
        sk = pdf[["item_def_idx", "weapon_skin_id", "weapon_paint_seed", "weapon_float"]].dropna()
        sk = sk[sk["weapon_skin_id"] > 0]
        for d, g in sk.groupby("item_def_idx"):
            row = g.iloc[len(g) // 2]
            paint = int(row["weapon_skin_id"])
            if has_paint is not None and not has_paint(paint):
                continue
            out[str(int(d))] = {"paint": paint, "seed": int(row["weapon_paint_seed"]),
                                "wear": round(float(row["weapon_float"]), 6)}
    for d in pdf["item_def_idx"].dropna().unique():
        d = int(d)
        if str(d) not in out and defaults and d in defaults and d not in KNIFE_DEFS:
            dflt = defaults[d]
            out[str(d)] = {"paint": dflt["paint"], "seed": dflt["seed"], "wear": dflt["wear"]}
            if used is not None:
                used.append(dflt["label"])
    return out


def _knife_choice(praw: pd.DataFrame, skins: dict, defaults: dict | None,
                  used: list | None) -> tuple[str, int] | None:
    """Knife the bot carries: the player's real knife when CS:GO can show it
    (vanilla or a CS:GO skin), else the default knife from config, else None
    (the team's default knife). Adds the default's skin to `skins`."""
    defs = {int(d) for d in praw["item_def_idx"].dropna().unique() if int(d) in KNIFE_DEFS}
    if not defs:
        return None
    real = sorted(d for d in defs if d in KNIFE_CLASS)
    if real:
        d = real[0]
        had_skin = "weapon_skin_id" in praw and bool(
            (praw.loc[praw["item_def_idx"] == d, "weapon_skin_id"].fillna(0) > 0).any())
        if str(d) in skins or not had_skin:
            return KNIFE_CLASS[d], d
    kd = next((d for d in (defaults or {}) if d in KNIFE_CLASS), None)
    if kd is not None:
        dflt = defaults[kd]
        skins[str(kd)] = {"paint": dflt["paint"], "seed": dflt["seed"], "wear": dflt["wear"]}
        if used is not None:
            used.append(dflt["label"])
        return KNIFE_CLASS[kd], kd
    return (KNIFE_CLASS[real[0]], real[0]) if real else None


def _gloves_of(praw: pd.DataFrame, defaults: dict | None, has_paint,
               used: list | None) -> dict | None:
    """{def, paint, seed, wear} for the player's gloves, or the default gloves
    from config when the player had none (or CS2-only ones), else None."""
    if "glove_item_idx" in praw:
        g = praw[praw["glove_item_idx"].fillna(0) > 0]
        if not g.empty:
            row = g.iloc[len(g) // 2]
            paint = int(row["glove_paint_id"] or 0)
            if paint > 0 and (has_paint is None or has_paint(paint)):
                return {"def": int(row["glove_item_idx"]), "paint": paint,
                        "seed": int(row["glove_paint_seed"] or 0),
                        "wear": round(float(row["glove_paint_float"] or 0.01), 6)}
    gd = next((d for d in (defaults or {}) if d >= 4000), None)
    if gd is None:
        return None
    if used is not None:
        used.append(defaults[gd]["label"])
    return {"def": gd, "paint": defaults[gd]["paint"], "seed": defaults[gd]["seed"],
            "wear": defaults[gd]["wear"]}


def _account_id(steamid: str) -> int:
    """32-bit Steam account id from a SteamID64 (0 if it isn't one)."""
    try:
        acc = int(steamid) - 76561197960265728
    except (TypeError, ValueError):
        return 0
    return acc if 0 < acc < 2 ** 31 else 0


def clip_id_for(c: Clip) -> str:
    return f"c{c.index:03d}_r{c.round:02d}_{safe(c.pov_name)}"


# --------------------------------------------------------------------------- #
def smooth_angles(pitch: np.ndarray, yaw: np.ndarray, keep: np.ndarray,
                  window: int) -> tuple[np.ndarray, np.ndarray]:
    """Triangular moving average on unwrapped angles; ticks in `keep` (around
    shots and kills) stay raw so the crosshair is exactly where it was."""
    if window <= 1 or len(yaw) < window:
        return pitch, yaw
    yaw_u = np.rad2deg(np.unwrap(np.deg2rad(yaw)))
    half = window // 2
    k = np.array([half + 1 - abs(i) for i in range(-half, half + 1)], dtype=float)
    k /= k.sum()

    def filt(a):
        padded = np.pad(a, half, mode="edge")
        return np.convolve(padded, k, mode="valid")

    ps, ys = filt(pitch), filt(yaw_u)
    ps = np.where(keep, pitch, ps)
    ys = np.where(keep, yaw_u, ys)
    ys = (ys + 180.0) % 360.0 - 180.0
    return ps, ys


def _team_scores(match: Match, rnd: Round) -> tuple[int, int]:
    """(score of the team on T this round, score of the team on CT)."""
    t_side = {sid for sid, p in match.players.items() if p.rounds.get(rnd.number) == 2}
    t_score = ct_score = 0
    for r in match.rounds:
        if r.number >= rnd.number or r.winner not in ("T", "CT"):
            continue
        side = 2 if r.winner == "T" else 3
        winners = {sid for sid, p in match.players.items() if p.rounds.get(r.number) == side}
        if len(winners & t_side) * 2 >= max(len(winners), 1):
            t_score += 1
        else:
            ct_score += 1
    return t_score, ct_score


def _kv_str(s: str) -> str:
    return str(s).replace('"', "'").replace("\\", "/")


def _write_kv(path: Path, root: str, data: dict) -> None:
    lines = [f'"{root}"', "{"]

    def emit(d: dict, depth: int):
        pad = "\t" * depth
        for k, v in d.items():
            if isinstance(v, dict):
                lines.append(f'{pad}"{_kv_str(k)}"')
                lines.append(f"{pad}{{")
                emit(v, depth + 1)
                lines.append(f"{pad}}}")
            else:
                if isinstance(v, bool):
                    v = int(v)
                if isinstance(v, float):
                    v = f"{v:.4f}"
                lines.append(f'{pad}"{_kv_str(k)}"\t"{_kv_str(v)}"')

    emit(data, 1)
    lines.append("}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- #
def export_clips(match: Match, clips: list[Clip], out_dir: Path,
                 lead_in_s: float = LEAD_IN_S, preroll_s: float = PREROLL_S,
                 smooth_window: int = SMOOTH_WINDOW, log=print,
                 skin_defaults: dict | None = None, has_paint=None) -> list[ExportedClip]:
    out_dir.mkdir(parents=True, exist_ok=True)
    tr = match.tickrate

    # Frame ranges first, so the demo is read once for all clips.
    ranges = {}
    for c in clips:
        rnd = match.round(c.round)
        first = max(rnd.freeze_end_tick, c.start_tick - int(lead_in_s * tr))
        # CS:GO restarts the round once ("game commencing") a few seconds after
        # the bots join; the plugin replays from frame 0 after it, but only if
        # recording hasn't started yet. Always keep MIN_LEAD_IN_S before the
        # clip, using freeze-time ticks if the clip starts near freeze end.
        if c.start_tick - first < MIN_LEAD_IN_S * tr:
            first = max(rnd.start_tick, c.start_tick - MIN_LEAD_IN_S * tr)
        ranges[c.index] = (first, c.end_tick)
    all_ticks = sorted({t for a, b in ranges.values() for t in range(a, b + 1)})
    round_players = {c.round for c in clips}
    sids = sorted({sid for sid, p in match.players.items()
                   if any(r in p.rounds for r in round_players)})

    log(f"reading per-tick state for {len(all_ticks)} ticks x {len(sids)} players ...")
    ticks_df = parse_player_ticks(match.demo_path, all_ticks, sids, TICK_PROPS)
    shots = parse_shots(match.demo_path)
    throws = parse_grenade_throws(match.demo_path)
    dets = match_detonations(throws, parse_grenade_detonations(match.demo_path), tr)
    bombs = parse_bomb_events(match.demo_path)

    exported = []
    for c in clips:
        exported.append(_export_one(match, c, ranges[c.index], ticks_df, shots, throws, dets, bombs,
                                    out_dir, preroll_s, smooth_window, skin_defaults, has_paint))
    manifest = {e.clip_id: {
        "kv": e.kv_path.name, "bin": e.bin_path.name, "first_tick": e.first_tick,
        "num_frames": e.num_frames, "record_frame": e.record_frame,
        "clip_start_frame": e.clip_start_frame, "clip_end_frame": e.clip_end_frame,
        "warnings": e.warnings,
    } for e in exported}
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return exported


def match_detonations(throws, dets: pd.DataFrame, tickrate: int) -> dict[int, tuple]:
    """throw list index -> (tick, x, y, z) of its CS2 detonation: the first
    unused detonation of the same kind by the same thrower within 20 s."""
    want = {"smoke": "smoke", "flash": "flash", "he": "he", "molotov": "fire",
            "incendiary": "fire", "decoy": "decoy"}
    used: set[int] = set()
    out = {}
    for i, g in enumerate(throws):
        cand = dets[(dets["kind"] == want[g.kind]) & (dets["user_steamid"] == g.thrower_steamid)
                    & (dets["tick"] >= g.tick) & (dets["tick"] <= g.tick + 20 * tickrate)]
        for j, row in cand.iterrows():
            if j not in used:
                used.add(j)
                out[i] = (int(row["tick"]), float(row["x"]), float(row["y"]), float(row["z"]))
                break
    return out


def _export_one(match: Match, c: Clip, rng: tuple[int, int], ticks_df: pd.DataFrame,
                shots: pd.DataFrame, throws, dets: dict, bombs: pd.DataFrame, out_dir: Path,
                preroll_s: float, smooth_window: int,
                skin_defaults: dict | None = None, has_paint=None) -> ExportedClip:
    tr = match.tickrate
    rnd = match.round(c.round)
    first, last = rng
    n = last - first + 1
    ticks = np.arange(first, last + 1)
    used_defaults: list[str] = []
    cosmetics: dict[str, tuple[dict, dict | None]] = {}   # steamid -> (skins, gloves)
    warnings: list[str] = []

    # Players of this round: T first, then CT, alphabetical.
    players = sorted(
        [p for p in match.players.values() if c.round in p.rounds],
        key=lambda p: (p.rounds[c.round], p.name.lower()))
    idx_of = {p.steamid: i for i, p in enumerate(players)}

    df = ticks_df[(ticks_df["tick"] >= first) & (ticks_df["tick"] <= last)
                  & (ticks_df["steamid"].isin(list(idx_of)))]

    weapons: list[tuple[str, int]] = []
    widx: dict[tuple[str, int], int] = {}
    frames = np.zeros((n, len(players), CELLS), dtype="<i4")
    fview = frames.view("<f4")

    window_kills = [d for d in match.deaths if first <= d.tick <= last]
    kill_ticks = {d.tick for d in window_kills}

    for p in players:
        i = idx_of[p.steamid]
        team = p.rounds[c.round]
        pdf = (df[df["steamid"] == p.steamid].set_index("tick")
               .reindex(ticks).ffill().bfill())
        if pdf["X"].isna().all():
            warnings.append(f"{p.name}: no tick data in window")
            continue

        fire = np.zeros(n, dtype=bool)
        st = shots[(shots["user_steamid"] == p.steamid) & (shots["tick"] >= first)
                   & (shots["tick"] <= last)]["tick"].to_numpy()
        fire[st - first] = True
        keep = np.zeros(n, dtype=bool)
        for t in list(st) + [d.tick for d in window_kills if d.attacker_steamid == p.steamid]:
            lo, hi = max(0, t - first - 2), min(n, t - first + 3)
            keep[lo:hi] = True

        pitch = pdf["pitch"].to_numpy(dtype=float)
        yaw = pdf["yaw"].to_numpy(dtype=float)
        pitch, yaw = smooth_angles(pitch, yaw, keep, smooth_window)

        def col(name, default=0.0):
            return pdf[name].fillna(default).to_numpy() if name in pdf else np.full(n, default)

        alive = col("is_alive", False).astype(bool)
        duck = col("duck_amount", 0.0).astype(float)
        flags = (alive * F_ALIVE | fire * F_FIRE
                 | col("is_scoped", False).astype(bool) * F_SCOPED
                 | col("is_airborne", False).astype(bool) * F_AIRBORNE
                 | col("is_walking", False).astype(bool) * F_WALKING
                 | col("is_defusing", False).astype(bool) * F_DEFUSING
                 | col("has_helmet", False).astype(bool) * F_HELMET
                 | col("has_defuser", False).astype(bool) * F_DEFUSER
                 | (duck > 0.5) * F_DUCKING)

        praw = df[df["steamid"] == p.steamid]
        is_pov = p.steamid == c.pov_steamid
        used = used_defaults if is_pov else None
        pskins = _skins_of(praw, skin_defaults, has_paint, used)
        knife = _knife_choice(praw, pskins, skin_defaults, used)
        gloves = _gloves_of(praw, skin_defaults, has_paint, used)
        if not is_pov:
            # CS:GO builds only so many custom skin materials per scene: with
            # ten painted knives and gloves around, the POV player's own knife
            # and gloves come out unpainted. Others keep gun skins and the
            # knife model, but a plain knife and their team's default gloves.
            pskins = {d: s for d, s in pskins.items() if int(d) not in KNIFE_DEFS}
            gloves = None
        cosmetics[p.steamid] = (pskins, gloves)

        wcol = np.full(n, -1, dtype=np.int32)
        for j, d in enumerate(col("item_def_idx", np.nan)):
            w = weapon_for(d, team, knife)
            if w is None:
                continue
            if w not in widx:
                widx[w] = len(weapons)
                weapons.append(w)
            wcol[j] = widx[w]

        frames[:, i, C_FLAGS] = flags
        fview[:, i, C_X] = col("X")
        fview[:, i, C_Y] = col("Y")
        fview[:, i, C_Z] = col("Z")
        fview[:, i, C_PITCH] = pitch
        fview[:, i, C_YAW] = yaw
        fview[:, i, C_VX] = col("velocity_X")
        fview[:, i, C_VY] = col("velocity_Y")
        fview[:, i, C_VZ] = col("velocity_Z")
        frames[:, i, C_HEALTH] = col("health").astype(int)
        frames[:, i, C_ARMOR] = col("armor_value").astype(int)
        frames[:, i, C_WEAPON] = wcol
        frames[:, i, C_AMMO] = col("active_weapon_ammo", -1).astype(int)
        fview[:, i, C_DUCK] = duck
        frames[:, i, C_ZOOM] = col("zoom_lvl").astype(int)
        frames[:, i, C_MONEY] = col("balance", 0).astype(int)

    record_frame = max(0, c.start_tick - int(preroll_s * tr) - first)
    clip_id = clip_id_for(c)
    t_score, ct_score = _team_scores(match, rnd)

    kills = {}
    for d in window_kills:
        if d.victim_steamid not in idx_of:
            continue
        att = idx_of.get(d.attacker_steamid, -1) if d.attacker_steamid else -1
        kills[str(len(kills))] = {
            "frame": d.tick - first, "tick": d.tick,
            "attacker": att, "victim": idx_of[d.victim_steamid],
            "weapon": d.weapon, "headshot": d.headshot,
        }

    nades = {}
    for gi, g in enumerate(throws):
        if not (first <= g.tick <= last):
            continue
        det = dets.get(gi)
        nades[str(len(nades))] = {
            # CS2 detonation (frame -1 = none recorded); smokes are forced there
            "det_frame": det[0] - first if det else -1,
            "dx": det[1] if det else 0.0, "dy": det[2] if det else 0.0, "dz": det[3] if det else 0.0,
            "frame": g.tick - first, "tick": g.tick, "kind": g.kind,
            "class": NADE_CLASS[g.kind], "incendiary": g.kind == "incendiary",
            "thrower": idx_of.get(g.thrower_steamid, -1),
            "ox": g.origin[0], "oy": g.origin[1], "oz": g.origin[2],
            "vx": g.velocity[0], "vy": g.velocity[1], "vz": g.velocity[2],
        }

    for _, b in bombs[(bombs["tick"] >= first) & (bombs["tick"] <= last)].iterrows():
        warnings.append(f"{b['event']} at tick {int(b['tick'])} is not replicated (bomb not simulated)")

    meta = {
        "version": VERSION,
        "clip_id": clip_id,
        "map": match.map_name,
        "tickrate": tr,
        "round": c.round,
        "pov": idx_of.get(c.pov_steamid, -1),
        "pov_name": c.pov_name,
        "first_tick": first,
        "num_frames": n,
        "record_frame": record_frame,
        "clip_start_frame": c.start_tick - first,
        "clip_end_frame": c.end_tick - first,
        "round_elapsed_at_first": (first - rnd.freeze_end_tick) / tr,
        "round_time": ROUND_TIME_S,
        "score_t": t_score,
        "max_rounds": max(24, len(match.rounds)),
        "score_ct": ct_score,
        "players": {str(i): {"name": p.name, "steamid": p.steamid, "team": p.rounds[c.round],
                             "account_id": _account_id(p.steamid),
                             "skins": cosmetics.get(p.steamid, ({}, None))[0],
                             **({"gloves": cosmetics[p.steamid][1]}
                                if cosmetics.get(p.steamid, ({}, None))[1] else {})}
                    for i, p in enumerate(players)},
        "weapons": {str(i): {"class": w[0], "def": w[1]} for i, w in enumerate(weapons)},
        "kills": kills,
        "grenades": nades,
    }
    kv_path = out_dir / f"{clip_id}.kv"
    bin_path = out_dir / f"{clip_id}.bin"
    _write_kv(kv_path, "csreplay", meta)

    header = np.array([MAGIC, VERSION, n, len(players), CELLS, first, tr, record_frame], dtype="<i4")
    with open(bin_path, "wb") as fh:
        fh.write(header.tobytes())
        fh.write(frames.tobytes())

    return ExportedClip(clip_id, kv_path, bin_path, first, n, record_frame,
                        c.start_tick - first, c.end_tick - first, warnings,
                        sorted(set(used_defaults)))
