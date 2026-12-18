"""M3: render the SourceTV demos to MP4 with HLAE (CS:GO client) + ffmpeg.

For each clip:
  * the demo is copied to <csgo>\\csgo\\clipmaker\\<clip>.dem
  * cfg files schedule, by demo tick (mirv_cmd addAtTick):
      clip start -> lock the camera on the POV player (first person),
                    fixed 120 fps by default (host_framerate) and mirv_streams record start
      clip end   -> mirv_streams record end, next demo (or quit)
  * HLAE pipes the frames into ffmpeg (x264) and writes the game sound as WAV
  * ffmpeg muxes video + sound into output\\<demo>\\clips\\<final name>.mp4

The game runs on the same invisible desktop as the server (hidden_proc), so no
window shows up unless "show_game_window": true is set in config.json.
"""
from __future__ import annotations

import re
import shutil
import socket
import subprocess
import time
import zlib
from dataclasses import dataclass
from pathlib import Path

from . import crosshair, netgraph
from .export import ExportedClip
from .planner import Clip

STEAM_DIRS = [Path(r"C:\Program Files (x86)\Steam"), Path(r"C:\Program Files\Steam")]
CSGO_APPIDS = ("4465480", "730")     # standalone CS:GO first, then old CS2 csgo_legacy
LOG_NAME = "clipmaker_render.log"
STALL_S = 120


@dataclass
class RenderJob:
    clip: Clip
    exported: ExportedClip
    demo: Path            # SourceTV demo from M2
    out_file: Path        # final mp4
    pov_client: int = 0   # entity index of the POV bot in the demo (from the replay result)
    crosshair: str = ""   # POV player's CS2 crosshair code


def pov_client_from_timing(timing: dict, pov_name: str) -> int:
    for k, v in timing.items():
        if k.startswith("player_") and k.endswith("_name") and str(v) == pov_name:
            return int(timing.get(k[:-5] + "_client", 0) or 0)
    return 0


@dataclass
class RenderResult:
    clip_id: str
    status: str           # ok | failed | missing
    file: Path | None
    note: str = ""


# ----------------------------------------------------------------------------
# install discovery
# ----------------------------------------------------------------------------
def _steam_libraries() -> list[Path]:
    libs = []
    for steam in STEAM_DIRS:
        vdf = steam / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            libs.append(steam / "steamapps")
            for p in re.findall(r'"path"\s+"([^"]+)"', vdf.read_text(encoding="utf-8", errors="replace")):
                libs.append(Path(p.replace("\\\\", "\\")) / "steamapps")
    seen, out = set(), []
    for l in libs:
        k = str(l).lower()
        if k not in seen and l.is_dir():
            seen.add(k)
            out.append(l)
    return out


def find_csgo_exe(cfg: dict) -> Path:
    if cfg.get("csgo_exe"):
        return Path(cfg["csgo_exe"])
    for appid in CSGO_APPIDS:
        for lib in _steam_libraries():
            acf = lib / f"appmanifest_{appid}.acf"
            if not acf.is_file():
                continue
            m = re.search(r'"installdir"\s+"([^"]+)"', acf.read_text(encoding="utf-8", errors="replace"))
            if m:
                exe = lib / "common" / m.group(1) / "csgo.exe"
                if exe.is_file():
                    return exe
    raise SystemExit("error: CS:GO (csgo.exe) not found; set \"csgo_exe\" in config.json")


def find_hlae(cfg: dict) -> Path:
    exe = Path(cfg.get("hlae_dir", r"C:\hlae")) / "HLAE.exe"
    if not exe.is_file():
        raise SystemExit(f"error: HLAE not found at {exe}; set \"hlae_dir\" in config.json")
    if not (exe.parent / "ffmpeg" / "bin" / "ffmpeg.exe").is_file():
        raise SystemExit(f"error: HLAE needs ffmpeg at {exe.parent / 'ffmpeg' / 'bin' / 'ffmpeg.exe'}")
    return exe


def find_ffmpeg(hlae: Path) -> str:
    return shutil.which("ffmpeg") or str(hlae.parent / "ffmpeg" / "bin" / "ffmpeg.exe")


# ----------------------------------------------------------------------------
# cfg generation
# ----------------------------------------------------------------------------
def demo_ticks(path: Path) -> int:
    """Playback ticks from a Source 1 demo header (HL2DEMO)."""
    import struct
    with open(path, "rb") as f:
        head = f.read(1072)
    if not head.startswith(b"HL2DEMO"):
        return 0
    _time, ticks, _frames, _signon = struct.unpack_from("<fiii", head, 8 + 4 + 4 + 260 * 4)
    return ticks


def _q(s: str) -> str:
    """Path for a cfg line inside double quotes (forward slashes, no quotes)."""
    return str(s).replace("\\", "/").replace('"', "")


# 120 fps so slow motion stays smooth (0.5x still plays at 60 fps)
DEFAULT_FPS = 120

HUD_DEFAULTS = {
    # cl_hud_color: 0 default, 1 white, 2 light blue, 3 dark blue, 4 purple,
    # 5 red, 6 orange, 7 yellow, 8 green, 9 aqua, 10 pink
    "cl_hud_color": 2, "cl_hud_background_alpha": 0.5, "cl_hud_healthammo_style": 0,
    "cl_hud_playercount_pos": 0, "cl_hud_playercount_showcount": 0, "cl_hud_bomb_under_radar": 1,
    "hud_scaling": 0.95, "safezonex": 1.0, "safezoney": 1.0, "cl_showloadout": 1,
    "cl_hud_radar_scale": 1.0, "cl_radar_scale": 0.45, "cl_radar_rotate": 1,
    "cl_radar_always_centered": 1, "cl_radar_square_with_scoreboard": 1,
    "viewmodel_presetpos": 1, "cl_righthand": 1,
    # HLAE's capture leaves net_graph out: netgraph.py draws it afterwards
    "net_graph": 0,
}

CAM_SMOOTH_S = 0.0


def _write_cfgs(jobs: list[RenderJob], game: Path, takes: Path, fps: int, preroll_ticks: int,
                mute_losefocus: int, hud_cvars: dict, render_height: int,
                out_size: tuple[int, int] | None, crosshair_override: dict | None,
                cam_smooth_s: float = 0.0, log=print) -> None:
    cfg_dir = game / "cfg" / "clipmaker"
    if cfg_dir.exists():
        shutil.rmtree(cfg_dir)
    cfg_dir.mkdir(parents=True)
    demo_dir = game / "clipmaker"
    demo_dir.mkdir(exist_ok=True)

    main = [
        "echo CLIPMAKER_SETUP",
        # keep rendering without focus, no overlays, no music
        "engine_no_focus_sleep 0", f"snd_mute_losefocus {mute_losefocus}", "fps_max 0", "fps_max_menu 0",
        "snd_menumusic_volume 0", "snd_musicvolume 0",
        "cl_showfps 0", "voice_enable 1",
        "cl_draw_only_deathnotices 0", "cl_drawhud 1", "spec_show_xray 0",
        "cl_spec_show_bindings 0", "cl_showhelp 0", "spec_autodirector 0",
        # player HUD look (CS:GO defaults except a bigger, zoomed-out radar);
        # override or add any cvar with "hud_cvars" in config.json
        *[f"{k} {v}" for k, v in hud_cvars.items()],
        # optional camera smoothing ("camera_smooth_s" in config.json)
        *([
            "mirv_calcs handle add value invalid -1",
            "mirv_calcs cam add current game",
            "mirv_calcs cam add smooth smooth game invalid",
            f"mirv_calcs cam edit smooth halfTime {cam_smooth_s}",
            "mirv_calcs vecAng add cam smooth smooth",
            "mirv_calcs fov add cam smooth smooth",
            "mirv_cam source calcVecAng smooth",
            "mirv_cam fov calc smooth",
        ] if cam_smooth_s > 0 else []),
        "mirv_streams remove all",
        # near-lossless 4:3 intermediate; _finish() stretches it, burns in the
        # net_graph and does the final encode
        "mirv_streams settings add ffmpeg clipmaker "
        "\"-c:v libx264 -preset veryfast -crf 10 -pix_fmt yuv420p "
        "{QUOTE}{AFX_STREAM_PATH}\\video.mp4{QUOTE}\"",
        "mirv_streams add normal video",
        "mirv_streams edit video settings clipmaker",
        "mirv_streams record startMovieWav 1",
        f"mirv_streams record fps {fps}",
    ]
    (cfg_dir / "main.cfg").write_text("\n".join(main) + "\n", encoding="utf-8")

    for i, j in enumerate(jobs):
        cid = j.exported.clip_id
        shutil.copy2(j.demo, demo_dir / f"{cid}.dem")
        start = max(0, j.exported.clip_start_frame - j.exported.record_frame)
        # the demo stops on its last tick (and the server stops recording a
        # few ticks early), so end a little before the demo's real last tick
        end = j.exported.clip_end_frame - j.exported.record_frame
        last = demo_ticks(j.demo)
        if last:
            end = min(end, last - 4)
        start = max(start, 1)
        take_dir = takes / cid
        (cfg_dir / f"clip_{i}.cfg").write_text("\n".join([
            "mirv_cmd clear",
            # camera on the POV player right away: the HUD needs a moment to appear
            f"mirv_cmd addAtTick 2 \"exec clipmaker/clip_{i}_cam\"",
            f"mirv_cmd addAtTick {start} \"exec clipmaker/clip_{i}_start\"",
            f"mirv_cmd addAtTick {end} \"exec clipmaker/clip_{i}_end\"",
            f"mirv_pov {j.pov_client}",
            f"echo CLIPMAKER_LOAD {cid}",
            f"playdemo clipmaker/{cid}",
        ]) + "\n", encoding="utf-8")
        # GOTV's auto director would pick its own camera target: turn it off
        if j.pov_client:
            # mirv_pov turns the GOTV demo into a fake POV demo: player HUD
            # (avatar bar, round radar, money, health/ammo) instead of spectator HUD
            cam = []
        else:
            cam = ["spec_autodirector 0", f"spec_player_by_name \"{j.clip.pov_name}\"", "spec_mode 4"]
        # the POV player's own crosshair (decoded from the CS2 demo)
        if crosshair_override:
            xh = crosshair_override
        else:
            xh, ok = crosshair.csgo_cvars(j.crosshair, render_height)
            if not ok:
                log(f"  {cid}: no crosshair code for {j.clip.pov_name}, using the default one")
        cam += [f"{k} {v}" for k, v in xh.items()]
        cam += [f"{k} {v}" for k, v in hud_cvars.items()]
        (cfg_dir / f"clip_{i}_cam.cfg").write_text("\n".join(cam) + "\n", encoding="utf-8")
        (cfg_dir / f"clip_{i}_start.cfg").write_text("\n".join(cam + [
            f"mirv_streams record name \"{_q(take_dir)}\"",
            f"host_framerate {fps}",
            "mirv_streams record start",
            f"echo CLIPMAKER_START {cid}",
        ]) + "\n", encoding="utf-8")
        (cfg_dir / f"clip_{i}_end.cfg").write_text("\n".join([
            "mirv_streams record end",
            "host_framerate 0",
            f"echo CLIPMAKER_DONE {cid}",
            "disconnect",
        ]) + "\n", encoding="utf-8")


# ----------------------------------------------------------------------------
# run
# ----------------------------------------------------------------------------
def _csgo_pids() -> set[int]:
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq csgo.exe", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True).stdout
    return {int(m) for m in re.findall(r'"csgo\.exe","(\d+)"', out)}


def _kill(pid: int) -> None:
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _free_name(out_file: Path, log) -> Path:
    """out_file, or out_file_2.mp4, _3... if the old one is open in a player."""
    if not out_file.exists():
        return out_file
    try:
        out_file.unlink()
        return out_file
    except PermissionError:
        pass
    k = 2
    while True:
        alt = out_file.with_name(f"{out_file.stem}_{k}{out_file.suffix}")
        if not alt.exists():
            log(f"  {out_file.name} is open in another program, saving as {alt.name}")
            return alt
        k += 1


def _duration(ffmpeg: str, video: Path) -> float | None:
    r = subprocess.run([ffmpeg, "-hide_banner", "-i", str(video)], capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else None


def _mux(ffmpeg: str, take: Path, out_file: Path, log, out_size: tuple[int, int] | None = None,
         size: tuple[int, int] = (1280, 960), net_graph: bool = True, seed: int = 0) -> Path | None:
    videos = sorted(take.rglob("video.mp4"))
    if not videos:
        log(f"  no video in {take}")
        return False
    wavs = sorted(take.rglob("*.wav"))
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file = _free_name(out_file, log)
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(videos[0])]
    if wavs:
        cmd += ["-i", str(wavs[0]), "-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "192k", "-shortest"]
    vf = []
    if net_graph:
        dur = _duration(ffmpeg, videos[0]) or 600.0
        netgraph.write_ass(take / "netgraph.ass", dur, size[0], size[1], seed=seed)
        vf.append("subtitles=netgraph.ass")      # relative: no drive colon to escape
    if out_size:
        vf.append(f"scale={out_size[0]}:{out_size[1]}:flags=lanczos,setsar=1")
    if vf:
        cmd += ["-vf", ",".join(vf), "-c:v", "libx264", "-preset", "medium", "-crf", "17",
                "-pix_fmt", "yuv420p"]
    else:
        cmd += ["-c:v", "copy"]
    cmd += ["-movflags", "+faststart", str(out_file)]
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=take)
    if r.returncode != 0:
        log(f"  ffmpeg failed: {r.stderr.strip()[:300]}")
        return None
    return out_file


class NetCon:
    """CS:GO remote console (-netconport): plain text commands over TCP."""

    def __init__(self, port: int, wait_s: float = 120):
        t0 = time.time()
        while True:
            try:
                self.sock = socket.create_connection(("127.0.0.1", port), timeout=3)
                return
            except OSError:
                if time.time() - t0 > wait_s:
                    raise
                time.sleep(1)

    def send(self, line: str) -> None:
        self.sock.sendall((line + "\n").encode("utf-8"))

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_muter(pid: int, log_file: Path) -> subprocess.Popen | None:
    """Silence the game in the Windows mixer (its WAV recording is unaffected)."""
    script = Path(__file__).with_name("mute_app.ps1")
    try:
        return subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script),
             "-ProcessId", str(pid), "-LogFile", str(log_file)],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None


def _unmute(pid: int, log_file: Path) -> None:
    script = Path(__file__).with_name("mute_app.ps1")
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                    str(script), "-ProcessId", str(pid), "-Unmute", "-LogFile", str(log_file)],
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)


def _config_dirs() -> list[Path]:
    """CS:GO's per-user cfg folders (csgo.exe started directly writes under 730)."""
    out = []
    for steam in STEAM_DIRS:
        for appid in ("730", "4465480"):
            out += [d for d in (steam / "userdata").glob(f"*/{appid}/local/cfg") if d.is_dir()]
    return out


def _snapshot_configs() -> dict[Path, bytes | None]:
    snap: dict[Path, bytes | None] = {}
    for d in _config_dirs():
        for f in d.iterdir():
            if f.is_file() and f.suffix in (".cfg", ".txt"):
                snap[f] = f.read_bytes()
    return snap


def _preset_configs(snap: dict[Path, bytes | None], cvars: dict) -> None:
    for f in snap:
        if f.name != "config.cfg":
            continue
        try:
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            todo = dict(cvars)
            for i, line in enumerate(lines):
                key = line.split(" ", 1)[0]
                if key in todo:
                    lines[i] = f'{key} "{todo.pop(key)}"'
            lines += [f'{k} "{v}"' for k, v in todo.items()]
            f.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except OSError:
            pass


def _restore_configs(snap: dict[Path, bytes | None], log) -> None:
    """Undo whatever the render session wrote into the user's CS:GO settings."""
    changed = 0
    for f, data in snap.items():
        try:
            if not f.is_file() or f.read_bytes() != data:
                f.write_bytes(data)
                changed += 1
        except OSError as e:
            log(f"  ! could not restore {f}: {e}")
    if changed:
        log(f"  restored {changed} CS:GO settings file(s) to how they were before rendering")


def _shows_team_menu(ffmpeg: str, video: Path) -> bool:
    """True if the clip shows CS:GO's team-select screen instead of the game.

    That screen is ~58% dark navy; gameplay (even a sniper scope or a death
    cam) stays under ~3%. Two of three sampled frames must look like it."""
    hits = 0
    for t in (0.5, 1.5, 2.5):
        raw = subprocess.run([ffmpeg, "-v", "error", "-ss", str(t), "-i", str(video), "-frames:v", "1",
                              "-vf", "scale=64:36", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                             capture_output=True).stdout
        if not raw:
            continue
        px = range(0, len(raw) - 2, 3)
        navy = sum(1 for i in px if raw[i] < 60 and raw[i + 1] < 80 and raw[i + 2] < 110
                   and raw[i + 2] > raw[i] + 8)
        if navy / max(len(px), 1) > 0.35:
            hits += 1
    return hits >= 2


def render(jobs: list[RenderJob], cfg: dict, work_dir: Path, log=print) -> list[RenderResult]:
    """Render all jobs; clips that came out covered by the team-select screen
    (it sometimes opens when demos are played back to back) or weren't
    recorded are rendered again in a fresh game session, up to 2 more times."""
    if not jobs:
        return []
    ffmpeg = find_ffmpeg(find_hlae(cfg))
    results: dict[str, RenderResult] = {}
    todo = list(jobs)
    for attempt in range(3):
        if not todo:
            break
        if attempt:
            log(f"  rendering {len(todo)} clip(s) again in a fresh game session ...")
        retry = []
        for j, r in zip(todo, _render_once(todo, cfg, work_dir, log)):
            if r.status == "ok" and r.file and _shows_team_menu(ffmpeg, r.file):
                log(f"  {r.clip_id}: the team-select screen covered the clip")
                r.file.unlink(missing_ok=True)
                r = RenderResult(r.clip_id, "failed", None, "team-select screen covered the clip")
                retry.append(j)
            elif r.status == "missing":
                retry.append(j)
            results[r.clip_id] = r
        todo = retry
    return [results[j.exported.clip_id] for j in jobs]


def _render_once(jobs: list[RenderJob], cfg: dict, work_dir: Path, log=print) -> list[RenderResult]:
    hlae = find_hlae(cfg)
    csgo = find_csgo_exe(cfg)
    game = csgo.parent / "csgo"
    # 4:3 like most CS players use, stretched to 16:9 in the encoder
    width, height = int(cfg.get("render_width", 1280)), int(cfg.get("render_height", 960))
    out_w, out_h = int(cfg.get("output_width", 1920)), int(cfg.get("output_height", 1080))
    out_size = None if (out_w, out_h) == (width, height) else (out_w, out_h)
    fps = int(cfg.get("render_fps", DEFAULT_FPS))
    tickrate = 64
    takes = work_dir / "takes"
    for j in jobs:
        shutil.rmtree(takes / j.exported.clip_id, ignore_errors=True)
    takes.mkdir(parents=True, exist_ok=True)
    mute_log = work_dir / "mute.log"
    mute_log.unlink(missing_ok=True)

    _write_cfgs(jobs, game, takes, fps, preroll_ticks=tickrate // 2,
                mute_losefocus=int(cfg.get("snd_mute_losefocus", 1)),
                hud_cvars={**HUD_DEFAULTS, **cfg.get("hud_cvars", {})},
                render_height=height, out_size=out_size,
                crosshair_override=cfg.get("crosshair"),
                cam_smooth_s=float(cfg.get("camera_smooth_s", CAM_SMOOTH_S)), log=log)
    log_path = game / "clipmaker" / LOG_NAME
    log_path.unlink(missing_ok=True)
    port = _free_port()

    launch = (f"-novid -nojoy -insecure -language {cfg.get('game_language', 'english')} "
              f"-windowed -noborder -w {width} -h {height} -netconport {port} "
              f"+con_logfile clipmaker/{LOG_NAME} +snd_menumusic_volume 0 +snd_musicvolume 0 "
              "+snd_mute_losefocus 1")
    args = [str(hlae), "-csgoLauncher", "-noGui", "-autoStart", "-csgoExe", str(csgo),
            "-mmcfgEnabled", "false", "-gfxEnabled", "true",
            "-gfxWidth", str(width), "-gfxHeight", str(height), "-gfxFull", "false",
            "-customLaunchOptions", launch]

    # a game we just stopped may take a few seconds to go away
    for _ in range(30):
        if not _csgo_pids():
            break
        time.sleep(1)
    if _csgo_pids():
        raise SystemExit("error: CS:GO is already running; close it before rendering")
    config_snapshot = _snapshot_configs()
    # CS:GO loads the saved config.cfg again after our cfg runs: put the HUD
    # look there too (the files are put back as they were afterwards)
    _preset_configs(config_snapshot, {**HUD_DEFAULTS, **cfg.get("hud_cvars", {})})
    total_s = sum((j.exported.clip_end_frame - j.exported.clip_start_frame) / tickrate for j in jobs)
    log(f"rendering {len(jobs)} clip(s) with HLAE ({width}x{height}"
        f"{f' stretched to {out_w}x{out_h}' if out_size else ''} @ {fps} fps, "
        f"~{total_s:.0f}s of footage{'' if cfg.get('show_game_window') else ', game hidden'}, muted) ...")

    if cfg.get("show_game_window"):
        launcher = subprocess.Popen(args, cwd=hlae.parent)
    else:
        from .hidden_proc import HiddenProcess
        launcher = HiddenProcess(args, str(hlae.parent))

    # HLAE exits once csgo.exe is started; wait for the game process
    t0 = time.time()
    pid = None
    while time.time() - t0 < 90:
        new = _csgo_pids()
        if new:
            pid = min(new)
            break
        if launcher.poll() not in (None, 0):
            break
        time.sleep(0.25)
    if pid is None:
        log(f"error: CS:GO did not start (HLAE exit code {launcher.poll()})")
        return [RenderResult(j.exported.clip_id, "failed", None, "game did not start") for j in jobs]
    muter = _start_muter(pid, mute_log)

    def game_log() -> str:
        return log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""

    done: set[str] = set()
    reason = None
    con = None
    try:
        con = NetCon(port)
        con.send("exec clipmaker/main")
        for i, j in enumerate(jobs):
            cid = j.exported.clip_id
            # playdemo is deferred (and dropped) while the menu is still loading: retry
            started = False
            for attempt in range(12):
                mark = len(game_log())
                con.send(f"exec clipmaker/clip_{i}")
                for _ in range(20):
                    time.sleep(0.5)
                    if f"Playing demo from clipmaker/{cid}" in game_log()[mark:]:
                        started = True
                        break
                if started:
                    break
                time.sleep(5)
            if not started:
                reason = f"{cid}: demo did not start"
                break
            t_clip, last_len = time.time(), -1
            last_change = time.time()
            clip_s = (j.exported.clip_end_frame - j.exported.record_frame) / tickrate
            while f"CLIPMAKER_DONE {cid}" not in game_log():
                if pid not in _csgo_pids():
                    reason = "game exited"
                    break
                size = len(game_log()) + sum(f.stat().st_size for f in (takes / cid).rglob("*") if f.is_file()) \
                    if (takes / cid).exists() else len(game_log())
                if size != last_len:
                    last_len, last_change = size, time.time()
                if time.time() - last_change > STALL_S or time.time() - t_clip > 120 + 10 * clip_s * max(1, fps / 60):
                    reason = f"{cid}: no progress"
                    break
                time.sleep(1)
            if reason:
                break
            done.add(cid)
            log(f"  {cid}: recorded")
            time.sleep(2)   # let HLAE close the ffmpeg pipe and the WAV
        if muter and muter.poll() is None:
            muter.kill()            # stop re-muting first
        _unmute(pid, mute_log)     # the game itself stays silent: it never has focus
        con.send("quit")
        for _ in range(30):
            if pid not in _csgo_pids():
                break
            time.sleep(1)
    except OSError as e:
        reason = f"remote console: {e}"
    finally:
        if con:
            con.close()
        if pid in _csgo_pids():
            _kill(pid)
            for _ in range(20):
                if pid not in _csgo_pids():
                    break
                time.sleep(0.5)
        if muter and muter.poll() is None:
            muter.kill()
        _restore_configs(config_snapshot, log)
    if reason:
        log(f"  game stopped: {reason} (log: {log_path})")

    ffmpeg = find_ffmpeg(hlae)
    results = []
    for j in jobs:
        cid = j.exported.clip_id
        if cid not in done:
            results.append(RenderResult(cid, "missing", None, "not recorded"))
            continue
        written = _mux(ffmpeg, takes / cid, j.out_file, log, out_size, (width, height),
                       net_graph=cfg.get("net_graph", True), seed=zlib.crc32(cid.encode()))
        if written:
            results.append(RenderResult(cid, "ok", written))
            if not cfg.get("keep_takes"):
                shutil.rmtree(takes / cid, ignore_errors=True)
        else:
            results.append(RenderResult(cid, "failed", None, "mux failed"))
    for j in jobs:
        (game / "clipmaker" / f"{j.exported.clip_id}.dem").unlink(missing_ok=True)
    return results
