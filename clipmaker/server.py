"""Run exported clips on a local CS:GO dedicated server with the csreplay plugin.

Steps: check the install -> compile/install plugin + cfg -> copy clip data and
queue.txt -> start srcds -> wait for every <clip>.result.txt -> move the
SourceTV demos to the output folder -> summarise geometry reports.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from .export import ExportedClip

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.json"
PLUGIN_SRC = PROJECT_ROOT / "sourcemod" / "scripting" / "csreplay.sp"
CFG_SRC = PROJECT_ROOT / "sourcemod" / "cfg" / "csreplay.cfg"
GEOM_EVERY = 4   # keep in sync with csreplay.sp


class SetupError(SystemExit):
    pass


def load_config() -> dict:
    if not CONFIG_PATH.is_file():
        raise SetupError(
            f"error: {CONFIG_PATH.name} not found. Copy config.example.json to config.json "
            "and set server_dir to your CS:GO dedicated server folder.")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


@dataclass
class ServerPaths:
    root: Path

    @property
    def srcds(self) -> Path: return self.root / "srcds.exe"
    @property
    def game(self) -> Path: return self.root / "csgo"
    @property
    def sm(self) -> Path: return self.game / "addons" / "sourcemod"
    @property
    def data(self) -> Path: return self.sm / "data" / "csreplay"
    @property
    def scripting(self) -> Path: return self.sm / "scripting"
    @property
    def plugins(self) -> Path: return self.sm / "plugins"


def check_install(sp: ServerPaths, map_name: str) -> None:
    problems = []
    if not sp.srcds.is_file():
        problems.append(f"srcds.exe not found in {sp.root} (install app 740 with SteamCMD)")
    if not (sp.game / "addons" / "metamod.vdf").is_file() and not (sp.game / "addons" / "metamod").is_dir():
        problems.append(f"Metamod:Source not found in {sp.game / 'addons'}")
    if not (sp.sm / "bin").is_dir():
        problems.append(f"SourceMod not found in {sp.sm}")
    elif not (sp.scripting / "spcomp.exe").is_file():
        problems.append(f"spcomp.exe not found in {sp.scripting}")
    if sp.srcds.is_file() and not (sp.game / "maps" / f"{map_name}.bsp").is_file():
        problems.append(f"map {map_name}.bsp is not in {sp.game / 'maps'}")
    if problems:
        raise SetupError("error: the CS:GO server isn't ready:\n  - " + "\n  - ".join(problems))


def _allow_skins(sp: ServerPaths, log=print) -> None:
    """Let the plugin set weapon skin props (m_nFallbackPaintKit...).

    SourceMod blocks them by default to keep public servers within Valve's
    server guidelines. This server is LAN-only (+sv_lan 1) and only renders
    demos locally, so the option is turned off in its own core.cfg."""
    core = sp.game / "addons" / "sourcemod" / "configs" / "core.cfg"
    if not core.exists():
        return
    text = core.read_text(encoding="utf-8", errors="replace")
    new = re.sub(r'("FollowCSGOServerGuidelines"\s*)"yes"', r'\1"no"', text)
    if new != text:
        core.write_text(new, encoding="utf-8")
        log("  SourceMod: FollowCSGOServerGuidelines -> no (needed for weapon skins)")


def install_plugin(sp: ServerPaths, log=print) -> None:
    """Compile csreplay.sp with the server's spcomp and install plugin + cfg."""
    dst_sp = sp.scripting / "csreplay.sp"
    smx = sp.plugins / "csreplay.smx"
    shutil.copy2(CFG_SRC, sp.game / "cfg" / "csreplay.cfg")
    _allow_skins(sp, log)
    if smx.is_file() and smx.stat().st_mtime >= PLUGIN_SRC.stat().st_mtime:
        return
    shutil.copy2(PLUGIN_SRC, dst_sp)
    log("compiling csreplay.sp ...")
    res = subprocess.run([str(sp.scripting / "spcomp.exe"), "csreplay.sp", f"-o{smx}"],
                         cwd=sp.scripting, capture_output=True, text=True)
    out = (res.stdout + res.stderr).strip()
    if res.returncode != 0 or not smx.is_file():
        raise SetupError(f"error: spcomp failed:\n{out}")
    warnings = [l for l in out.splitlines() if "warning" in l.lower()]
    for w in warnings:
        log(f"  {w}")
    log(f"  installed {smx}")


@dataclass
class ReplayResult:
    clip_id: str
    status: str
    demo: Path | None
    timing: dict = field(default_factory=dict)
    geometry: list[str] = field(default_factory=list)


def _read_result(path: Path) -> dict:
    out = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "\t" in line:
            k, v = line.split("\t", 1)
            try:
                out[k] = int(v)
            except ValueError:
                try:
                    out[k] = float(v)
                except ValueError:
                    out[k] = v
    return out


def summarise_geometry(path: Path, tickrate: int) -> list[str]:
    """Group per-frame reports into spans per player and problem."""
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[1:]:
        f = line.split("\t")
        if len(f) >= 7:
            lift = int(f[7]) if len(f) >= 8 and f[7].isdigit() else 0
            rows.append((f[2], f[3], int(f[0]), int(f[1]), f[4], f[5], f[6], lift))
    rows.sort()
    spans, cur = [], None
    for name, prob, frame, tick, x, y, z, lift in rows:
        if cur and cur[0] == name and cur[1] == prob and frame - cur[3] <= 2 * GEOM_EVERY:
            cur[3], cur[5] = frame, tick
            cur[7] = max(cur[7], lift)
        else:
            if cur:
                spans.append(cur)
            cur = [name, prob, frame, frame, tick, tick, (x, y, z), lift]
    if cur:
        spans.append(cur)
    out = []
    for name, prob, f0, f1, t0, t1, (x, y, z), lift in sorted(spans, key=lambda s: s[4]):
        dur = (t1 - t0 + GEOM_EVERY) / tickrate
        extra = f", CS:GO floor up to {lift}u higher" if prob == "below_floor" else ""
        out.append(f"{name:<14} {prob:<12} ticks {t0}-{t1} ({dur:.1f}s{extra}) near ({x}, {y}, {z})")
    return out


def _move_when_free(src: Path, dst: Path, log, tries: int = 20) -> Path | None:
    """Move a demo, waiting for a dying srcds to release it."""
    for _ in range(tries):
        try:
            shutil.move(str(src), dst)
            return dst
        except PermissionError:
            time.sleep(0.5)
    log(f"warning: {src} is still locked, left it where it is")
    return None


STALL_S = 60          # no console/plugin output for this long -> server is hung
LOAD_GRACE_S = 120    # time allowed for the map to load before the first clip


def _kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _kill_leftover(sp: "ServerPaths") -> None:
    """Kill a srcds this tool started earlier and that is still running."""
    pid_file = sp.data / "srcds.pid"
    if not pid_file.is_file():
        return
    try:
        pid = int(pid_file.read_text().strip())
    except ValueError:
        return
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    if "srcds" in out.lower():
        _kill_tree(pid)
    pid_file.unlink(missing_ok=True)


def _quiet_error_mode() -> None:
    """No 'srcds has stopped working' dialogs for child processes."""
    try:
        import ctypes
        # SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)
    except Exception:
        pass


def _run_server_once(sp: "ServerPaths", cfg: dict, clips: list[ExportedClip], map_name: str,
                     tickrate: int, log) -> tuple[set[str], list[str]]:
    """Start srcds for `clips`, wait until it finishes, crashes or hangs, and kill it.

    Returns (clips with a result, clips the server started playing)."""
    _kill_leftover(sp)
    (sp.data / "queue.txt").write_text("\n".join(e.clip_id for e in clips) + "\n", encoding="utf-8")
    console = sp.game / "console.log"
    console.unlink(missing_ok=True)
    for e in clips:
        (sp.data / f"{e.clip_id}.debug.txt").unlink(missing_ok=True)

    args = [str(sp.srcds), "-game", "csgo", "-console", "-usercon", "-insecure", "-condebug",
            "-tickrate", str(tickrate), "-maxplayers_override", "16",
            "+game_type", "0", "+game_mode", "1", "+sv_lan", "1",
            "+tv_enable", "1", "+tv_delay", "0",
            # GOTV snapshot every tick: must be set before SourceTV starts, or
            # the demo keeps the default 32/s and the POV camera steps
            "+tv_snapshotrate", str(tickrate), "+tv_maxrate", "0", "+sv_hibernate_when_empty", "0",
            "+sm_csreplay_autoplay", "1", "+sm_csreplay_quit", "1",
            "+map", map_name]
    args += cfg.get("extra_server_args", [])
    frames = sum(e.num_frames for e in clips)
    timeout = cfg.get("timeout_s", LOAD_GRACE_S + 2 * frames / tickrate + 15 * len(clips))

    _quiet_error_mode()
    if cfg.get("show_server_window"):
        proc = subprocess.Popen(args, cwd=sp.root, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    else:
        # on an invisible desktop: no window, no focus stealing, no dialogs
        from .hidden_proc import HiddenProcess
        proc = HiddenProcess(args, sp.root)
    (sp.data / "srcds.pid").write_text(str(proc.pid))
    dumps_before = set(sp.root.glob("*.mdmp"))

    def activity() -> float:
        times = [console.stat().st_mtime] if console.is_file() else []
        times += [f.stat().st_mtime for f in sp.data.glob("*.debug.txt")]
        return max(times, default=0.0)

    t0 = time.time()
    last_seen, last_change = activity(), time.time()
    done: set[str] = set()
    reason = None
    try:
        while True:
            for e in clips:
                if e.clip_id not in done and (sp.data / f"{e.clip_id}.result.txt").is_file():
                    done.add(e.clip_id)
                    log(f"  {e.clip_id}: done")
            if len(done) == len(clips):
                break
            if proc.poll() is not None:
                reason = "server exited"
                break
            if set(sp.root.glob("*.mdmp")) - dumps_before:
                reason = "server crashed (minidump written)"
                break
            a = activity()
            if a != last_seen:
                last_seen, last_change = a, time.time()
            started_any = any((sp.data / f"{e.clip_id}.debug.txt").is_file() for e in clips)
            if started_any and time.time() - last_change > STALL_S:
                reason = f"no progress for {STALL_S}s"
                break
            if time.time() - t0 > timeout:
                reason = "timed out"
                break
            time.sleep(1)
    finally:
        if proc.poll() is None:
            if reason is None:
                try:
                    proc.wait(timeout=20)   # plugin quits the server when the queue is done
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                _kill_tree(proc.pid)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
        (sp.data / "srcds.pid").unlink(missing_ok=True)
    if reason:
        log(f"  server stopped: {reason}")
    started = [e.clip_id for e in clips if (sp.data / f"{e.clip_id}.debug.txt").is_file()]
    return done, started


def remove_clip_data(cfg: dict, clip_id: str) -> None:
    """Delete a finished clip's files from the server's data folder."""
    data = ServerPaths(Path(cfg["server_dir"])).data
    for f in data.glob(f"{clip_id}.*"):
        f.unlink(missing_ok=True)


def run_replays(exported: list[ExportedClip], map_name: str, demos_out: Path,
                tickrate: int = 64, log=print) -> list[ReplayResult]:
    cfg = load_config()
    sp = ServerPaths(Path(cfg["server_dir"]))
    check_install(sp, map_name)
    install_plugin(sp, log)

    sp.data.mkdir(parents=True, exist_ok=True)
    for e in exported:
        shutil.copy2(e.kv_path, sp.data / e.kv_path.name)
        shutil.copy2(e.bin_path, sp.data / e.bin_path.name)
        for suffix in (".result.txt", ".geom.txt"):
            (sp.data / f"{e.clip_id}{suffix}").unlink(missing_ok=True)
        (sp.game / f"{e.clip_id}.dem").unlink(missing_ok=True)
    total_frames = sum(e.num_frames for e in exported)
    log(f"starting CS:GO server ({len(exported)} clip(s), ~{total_frames / tickrate:.0f}s of playback, "
        "window hidden) ...")
    crashed: list[str] = []
    pending = [e for e in exported]
    attempts = 0
    while pending and attempts <= len(exported):
        attempts += 1
        done, started = _run_server_once(sp, cfg, pending, map_name, tickrate, log)
        if not started:
            log("warning: the server stopped before playing any clip; giving up "
                f"(see {sp.game / 'console.log'})")
            break
        for cid in started:
            if cid not in done:
                crashed.append(cid)
                log(f"  {cid}: server crashed or hung during this clip, skipped")
        pending = [e for e in pending if e.clip_id not in done and e.clip_id not in started]
        if pending:
            log(f"restarting the server for the remaining {len(pending)} clip(s) ...")
    if pending:
        log(f"warning: no result for {', '.join(e.clip_id for e in pending)}")

    demos_out.mkdir(parents=True, exist_ok=True)
    results = []
    for e in exported:
        res_path = sp.data / f"{e.clip_id}.result.txt"
        timing = _read_result(res_path) if res_path.is_file() else {}
        demo_src = sp.game / f"{e.clip_id}.dem"
        demo = None
        if demo_src.is_file():
            demo = _move_when_free(demo_src, demos_out / demo_src.name, log)
        geometry = summarise_geometry(sp.data / f"{e.clip_id}.geom.txt", tickrate)
        if timing:
            (demos_out / f"{e.clip_id}.timing.json").write_text(json.dumps(timing, indent=2), encoding="utf-8")
        results.append(ReplayResult(e.clip_id, str(timing.get("status", "crashed" if e.clip_id in crashed else "missing")), demo, timing, geometry))
    return results
