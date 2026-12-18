"""make_clips: CS2 demo -> CS:GO re-rendered clips.

    make_clips match.dem info
    make_clips match.dem highlights [--player NAME] [--min-kills 3] [--pace fast|chill]
    make_clips match.dem player     --player NAME [--pace fast|chill]

Common: --dry-run (print the plan only), --yes (skip confirmation),
        --plan-json PATH, --out DIR
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .parser import parse_match, Match
from . import planner
from .planner import Clip, fmt_round_time, describe_kill
from . import export


def parse_clip_list(s: str) -> list[int]:
    try:
        return sorted({int(x) for x in s.replace(" ", "").split(",") if x})
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected clip numbers like 3 or 3,5,8, got '{s}'")

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def build_argparser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="make_clips",
        description="Re-render kills from a CS2 demo as CS:GO POV clips.",
    )
    ap.add_argument("demo", help="path to the CS2 .dem file")
    sub = ap.add_subparsers(dest="mode", required=True, metavar="MODE")

    def common(p):
        p.add_argument("--pace", choices=sorted(planner.PACE_SECONDS), default="fast",
                       help="fast = 2s padding, chill = 10s padding (default: fast)")
        p.add_argument("--end-bound", choices=["round_end", "official"], default="official",
                       help="latest tick a clip may reach: official (default, ~7s after the "
                            "round is decided, when the next round starts, so the round's last "
                            "kill keeps its padding) or round_end (the moment the round is decided)")
        p.add_argument("--dry-run", action="store_true", help="only print the clip plan")
        p.add_argument("--yes", "-y", action="store_true", help="don't ask for confirmation")
        p.add_argument("--plan-json", type=Path, help="write the plan JSON here")
        p.add_argument("--out", type=Path, help="output folder (default: output/<demo name>)")
        p.add_argument("--clip", type=parse_clip_list, metavar="N[,N...]",
                       help="only process these clip numbers from the plan")
        p.add_argument("--export-only", action="store_true",
                       help="write the replay data files but don't start the CS:GO server")
        p.add_argument("--demos-only", action="store_true",
                       help="stop after the CS:GO replay (SourceTV demos), don't render MP4s")
        p.add_argument("--lead-in", type=float, default=export.LEAD_IN_S,
                       help="seconds replayed (not recorded) before each clip so smokes, deaths and "
                            f"killfeed are in place (default {export.LEAD_IN_S:g})")
        p.add_argument("--smooth", type=int, default=export.SMOOTH_WINDOW,
                       help=f"view-angle smoothing window in ticks, 1 = off (default {export.SMOOTH_WINDOW})")
        p.add_argument("--force", action="store_true",
                       help="render clips again even if their MP4 already exists")
        p.add_argument("--keep-files", action="store_true",
                       help="keep the replay data and SourceTV demos of finished clips")
        p.add_argument("--batch", type=int, default=12, metavar="N",
                       help="clips per game session (default 12, and about 6 min of footage)")
        p.add_argument("--verbose", "-v", action="store_true",
                       help="list every spot where the CS:GO map differs from CS2")

    p = sub.add_parser("info", help="list rounds and players in the demo")

    p = sub.add_parser("highlights", help="multi-kill rounds (3k, 4k, ace), one clip each")
    p.add_argument("--player", help="only this player's rounds")
    p.add_argument("--min-kills", type=int, default=3, metavar="N",
                   help="kills a player needs in a round to make the cut (default 3)")
    common(p)

    p = sub.add_parser("player", help="every kill by one player")
    p.add_argument("--player", required=True)
    common(p)
    return ap


# --------------------------------------------------------------------------- #
def print_info(m: Match) -> None:
    print(f"\n{m.map_name}  |  {len(m.rounds)} rounds  |  {len(m.kills)} kills  |  "
          f"{m.tickrate} tick  |  live from tick {m.match_start_tick}\n")
    print(" Rnd  start   freeze_end  end      winner  reason          kills")
    for r in m.rounds:
        n = sum(1 for k in m.kills if k.round == r.number)
        print(f" {r.number:>3}  {r.start_tick:>7} {r.freeze_end_tick:>9}  {r.end_tick:>7}  "
              f"{(r.winner or '?'):<6}  {(r.reason or '?'):<14}  {n:>3}")
    print("\n Player            steamid             team(r1)  kills  deaths")
    for p in sorted(m.players.values(), key=lambda p: (p.rounds.get(1, 9), p.name.lower())):
        k = sum(1 for d in m.kills if d.attacker_steamid == p.steamid)
        d = sum(1 for d in m.deaths if d.victim_steamid == p.steamid)
        team = {2: "T", 3: "CT"}.get(p.rounds.get(1), "-")
        print(f" {p.name:<17} {p.steamid:<19} {team:<9} {k:>5}  {d:>6}")
    print()


def print_plan(m: Match, clips: list[Clip], header: str, n_selected: int | None) -> None:
    tr = m.tickrate
    print(f"\n{header}")
    print("=" * len(header))
    if not clips:
        print("  (no clips: nothing matched)\n")
        return
    print(f"{'#':>3}  {'Rnd':>3}  {'POV':<14} {'start tick':>10} {'end tick':>9}  "
          f"{'round time':<15} {'dur':>6}  kills")
    for c in clips:
        rnd = m.round(c.round)
        rt = f"{fmt_round_time(m, rnd, c.start_tick)}-{fmt_round_time(m, rnd, c.end_tick)}"
        nk = sum(1 for k in c.kills if k.attacker_steamid == c.pov_steamid)
        print(f"{c.index:>3}  {c.round:>3}  {c.pov_name[:14]:<14} {c.start_tick:>10} {c.end_tick:>9}  "
              f"{rt:<15} {c.duration_ticks / tr:>5.1f}s  {nk}k"
              + (f"   [{c.note}]" if c.note else ""))
        for k in c.kills:
            print(f"{'':>10}tick {k.tick:>7}  {fmt_round_time(m, rnd, k.tick):>7}  -> "
                  f"{describe_kill(k)}")
        print(f"{'':>10}=> {c.output}")
    total = sum(c.duration_ticks for c in clips) / tr
    print("-" * 60)
    sel = f"{n_selected} kills -> " if n_selected is not None else ""
    print(f"{sel}{len(clips)} clip(s), {total / 60:.1f} min of footage in total")
    print()


def _skin_settings(cache_dir: Path):
    """(default skins by weapon def, CS:GO paint-kit check) from config.json.

    Both are None when CS:GO isn't found: skins then pass through as they are."""
    from . import render, server, skins
    cfg = server.load_config()
    try:
        csgo_dir = render.find_csgo_exe(cfg).parent / "csgo"
        index = skins.load_index(csgo_dir, cache_dir)
    except Exception as exc:  # no CS:GO install yet (e.g. --export-only on another PC)
        if cfg.get("default_skins"):
            print(f"default_skins ignored: can't read CS:GO's skin list ({exc})")
        return None, None
    return skins.resolve_defaults(index, cfg.get("default_skins", {})), index.has_paint


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = build_argparser().parse_args(argv)
    demo = Path(args.demo)
    if not demo.is_file():
        print(f"error: demo not found: {demo}", file=sys.stderr)
        return 2

    t0 = time.time()
    print(f"parsing {demo.name} ...", flush=True)
    m = parse_match(demo)
    print(f"  {m.map_name}, {len(m.rounds)} rounds, {len(m.kills)} kills ({time.time() - t0:.1f}s)")

    if args.mode == "info":
        print_info(m)
        return 0

    player = m.find_player(args.player) if getattr(args, "player", None) else None
    sid = player.steamid if player else None
    options = {k: (str(v) if isinstance(v, Path) else v) for k, v in vars(args).items()
               if k not in ("demo", "mode", "dry_run", "yes", "plan_json", "out", "clip",
                            "export_only", "demos_only", "force", "keep_files", "batch", "verbose")}
    highlights = args.mode == "highlights"
    kills = planner.select_kills(m, args.mode, sid, getattr(args, "min_kills", 3))
    clips = planner.plan_kill_clips(m, kills, args.pace, args.end_bound, one_per_round=highlights)
    who = f"  {player.name}" if player else ""
    mk = f"  {args.min_kills}+ kills" if highlights else ""
    header = (f"CLIP PLAN  {args.mode}{who}{mk}  pace={args.pace} "
              f"(+/-{planner.PACE_SECONDS[args.pace]}s, bound={args.end_bound})")

    print_plan(m, clips, header, len(kills))
    plan = planner.plan_to_dict(m, clips, args.mode, options)

    if args.plan_json:
        args.plan_json.parent.mkdir(parents=True, exist_ok=True)
        args.plan_json.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        print(f"plan written to {args.plan_json}")

    if args.dry_run or not clips:
        return 0

    if args.clip:
        missing = [n for n in args.clip if n > len(clips) or n < 1]
        if missing:
            print(f"error: no clip {', '.join(map(str, missing))} in this plan (1..{len(clips)})",
                  file=sys.stderr)
            return 2
        clips = [c for c in clips if c.index in args.clip]
        print(f"selected clip(s): {', '.join(str(c.index) for c in clips)}")

    out_dir = (args.out or PROJECT_ROOT / "output" / demo.stem).resolve()
    clips_dir = out_dir / "clips"
    target = lambda c: clips_dir / c.output

    if args.force:
        todo = list(clips)
    else:
        todo = [c for c in clips if not target(c).is_file()]
        if len(todo) < len(clips):
            print(f"{len(clips) - len(todo)} clip(s) already rendered, skipped (--force to redo them)")
    if not todo:
        print("nothing to do: every clip is already rendered.")
        return 0

    stop_after = "export" if args.export_only else "replay" if args.demos_only else "render"
    batches = make_batches(todo, m.tickrate, args.batch)
    if todo:
        est = estimate_seconds(todo, m.tickrate, args.lead_in, len(batches), stop_after)
        print(f"{len(todo)} clip(s) to make in {len(batches)} batch(es), "
              f"roughly {fmt_duration(est)}. CS:GO runs hidden and muted; nothing to do meanwhile.")

    if not args.yes and todo:
        try:
            ans = input(f"Render these {len(todo)} clip(s)? [y/N] ").strip().lower()
        except EOFError:
            ans = ""
        if ans not in ("y", "yes"):
            print("aborted.")
            return 1

    out_dir.mkdir(parents=True, exist_ok=True)
    plan_path = out_dir / f"plan_{args.mode}.json"
    plan_path.write_text(json.dumps(plan, indent=2), encoding="utf-8")
    print(f"plan written to {plan_path}")

    skin_defaults, has_paint = _skin_settings(out_dir.parent)
    outcomes: dict[int, tuple[str, str]] = {}      # clip index -> (status, file or reason)
    t_run = time.time()
    for bi, batch in enumerate(batches, 1):
        if len(batches) > 1:
            secs = sum(c.duration_ticks for c in batch) / m.tickrate
            print(f"\n=== batch {bi}/{len(batches)}: clip(s) {', '.join(str(c.index) for c in batch)} "
                  f"({secs:.0f}s of footage) ===")
        outcomes.update(run_batch(m, batch, out_dir, target, args, stop_after,
                                  skin_defaults, has_paint))

    print(f"\n{'=' * 60}\ndone in {fmt_duration(time.time() - t_run)}")
    ok = True
    for c in clips:
        status, what = outcomes.get(c.index, ("ok", str(target(c))) if target(c).is_file()
                                    else ("skipped", "not selected"))
        if status != "ok":
            ok = False
        print(f"  {c.index:>3}  r{c.round:02d}  {c.pov_name[:14]:<14} {status:<8} {what}")

    return 0 if ok else 1


# --------------------------------------------------------------------------- #
# batches
# --------------------------------------------------------------------------- #
BATCH_FOOTAGE_S = 360         # about 6 minutes of footage per game session
SERVER_START_S = 25           # srcds start + map load, per batch
GAME_START_S = 60           # CS:GO start + menu, per batch
RENDER_SPEED = 0.8            # seconds of footage HLAE records per real second


def make_batches(clips: list[Clip], tickrate: int, max_clips: int) -> list[list[Clip]]:
    """Split the work so files come out as it goes (and a crash only costs one
    batch): at most `max_clips` clips and about BATCH_FOOTAGE_S of footage."""
    batches, cur, secs = [], [], 0.0
    for c in clips:
        d = c.duration_ticks / tickrate
        if cur and (len(cur) >= max_clips or secs + d > BATCH_FOOTAGE_S):
            batches.append(cur)
            cur, secs = [], 0.0
        cur.append(c)
        secs += d
    if cur:
        batches.append(cur)
    return batches


def estimate_seconds(clips: list[Clip], tickrate: int, lead_in: float, n_batches: int,
                     stop_after: str) -> float:
    footage = sum(c.duration_ticks for c in clips) / tickrate
    if stop_after == "export":
        return 5 + 0.5 * len(clips)
    t = n_batches * SERVER_START_S + footage + len(clips) * (lead_in + 4)   # replay runs in real time
    if stop_after == "render":
        t += n_batches * GAME_START_S + footage / RENDER_SPEED + len(clips) * 15
    return t


def fmt_duration(s: float) -> str:
    s = int(round(s))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def run_batch(m: Match, batch: list[Clip], out_dir: Path, target, args, stop_after: str,
              skin_defaults, has_paint) -> dict[int, tuple[str, str]]:
    """export -> CS:GO replay -> HLAE render for one batch of clips."""
    out: dict[int, tuple[str, str]] = {}
    replay_dir = out_dir / "replay"
    exported = export.export_clips(m, batch, replay_dir, lead_in_s=args.lead_in,
                                   smooth_window=args.smooth,
                                   skin_defaults=skin_defaults, has_paint=has_paint)
    by_id = {export.clip_id_for(c): c for c in batch}
    for e in exported:
        print(f"  exported {e.clip_id}: {e.num_frames / m.tickrate:.1f}s of replay")
        for w in e.warnings:
            print(f"    ! {w}")
        if e.default_skins:
            print(f"    default skins: {', '.join(e.default_skins)}")
    if stop_after == "export":
        return {by_id[e.clip_id].index: ("ok", str(e.kv_path)) for e in exported}

    from . import server
    results = server.run_replays(exported, m.map_name, out_dir / "demos", m.tickrate)
    good = []
    for r in results:
        c = by_id[r.clip_id]
        t = r.timing
        line = f"  {r.clip_id}: replay {r.status}"
        if t:
            line += (f", kills {t.get('kills_forced')}/{t.get('kills_expected')}, "
                     f"shots {t.get('shots_fired')}/{t.get('shots_expected')}, "
                     f"grenades {t.get('grenades_detonated')}/{t.get('grenades_spawned')}")
        print(line)
        if t.get("round_restarts_during_play"):
            print(f"    ! the round restarted {t['round_restarts_during_play']} time(s) during the clip")
        if t.get("unexpected_deaths"):
            print(f"    ! {t['unexpected_deaths']} death(s) without a matching kill event")
        if r.geometry and args.verbose:
            print(f"    geometry: {len(r.geometry)} span(s) where CS:GO's map differs from CS2:")
            for g in r.geometry:
                print(f"      {g}")
        elif r.geometry:
            print(f"    {len(r.geometry)} spot(s) where CS:GO's map differs (--verbose to list)")
        if r.status == "ok" and r.demo is not None:
            good.append(r)
            out[c.index] = ("ok", str(r.demo))
        else:
            out[c.index] = ("failed", f"replay {r.status}")
    if stop_after == "replay" or not good:
        return out

    from . import render
    exp_by_id = {e.clip_id: e for e in exported}
    jobs = []
    for r in good:
        c = by_id[r.clip_id]
        pov = m.players.get(c.pov_steamid)
        target(c).parent.mkdir(parents=True, exist_ok=True)
        jobs.append(render.RenderJob(c, exp_by_id[r.clip_id], r.demo, target(c),
                                     render.pov_client_from_timing(r.timing, c.pov_name),
                                     pov.crosshair if pov else ""))
    cfg = server.load_config()
    for rr in render.render(jobs, cfg, out_dir / "render"):
        c = by_id[rr.clip_id]
        if rr.status == "ok":
            out[c.index] = ("ok", str(rr.file))
            print(f"  -> {rr.file}")
            if not args.keep_files:
                e = exp_by_id[rr.clip_id]
                for f in (e.kv_path, e.bin_path, out_dir / "demos" / f"{rr.clip_id}.dem",
                          out_dir / "demos" / f"{rr.clip_id}.timing.json"):
                    f.unlink(missing_ok=True)
                server.remove_clip_data(cfg, rr.clip_id)
        else:
            out[c.index] = ("failed", rr.note or rr.status)
    return out


if __name__ == "__main__":
    raise SystemExit(main())
