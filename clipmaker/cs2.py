"""Render a clip straight from the CS2 demo in CS2 (for comparison).

    python -m clipmaker.cs2 <demo> <start_tick> <end_tick> <player> <out.mp4>

Same rules as the CS:GO renderer: CS2 runs through HLAE's AfxHookSource2 on
an invisible desktop, muted in the Windows mixer, driven over -netconport,
and the user's CS2 settings files are put back afterwards.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import render
from .render import NetCon, _free_port, _kill, _start_muter, _unmute, find_ffmpeg, find_hlae

FPS = 120
WIDTH, HEIGHT = 1280, 960
# HUD panels only exist once the demo is loaded: hidden from a scheduled command
HIDE = "; ".join(f"mirv_panorama panelStyle {p} opacity=0" for p in (
    "panelId=trueview_row", "panelId=HudDemoController", "panelId=HudDemoPlayback",
    "panelClassName=CSGOHudDemoController", "panelClassName=HudDemoController",
    "panelClassName=CSGOHudDemoPlayback"))

HUD = {
    "cl_hud_color": 2, "hud_scaling": 0.95, "cl_hud_radar_scale": 1, "cl_radar_scale": 0.45,
    "cl_radar_rotate": 1, "cl_radar_always_centered": 1, "cl_hud_healthammo_style": 0,
    "safezonex": 1, "safezoney": 1, "viewmodel_presetpos": 1, "cl_righthand": 1,
}


def find_cs2() -> Path:
    for lib in render._steam_libraries():
        exe = lib / "common" / "Counter-Strike Global Offensive" / "game" / "bin" / "win64" / "cs2.exe"
        if exe.is_file():
            return exe
    raise SystemExit("error: cs2.exe not found")


def cs2_pids() -> set[int]:
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq cs2.exe", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True).stdout
    return {int(m) for m in re.findall(r'"cs2\.exe","(\d+)"', out)}


def snapshot_settings() -> dict[Path, bytes]:
    snap = {}
    for steam in render.STEAM_DIRS:
        for d in (steam / "userdata").glob("*/730/local/cfg"):
            for f in d.iterdir():
                if f.is_file():
                    snap[f] = f.read_bytes()
    return snap


def restore_settings(snap: dict[Path, bytes], log=print) -> None:
    n = 0
    for f, data in snap.items():
        try:
            if not f.is_file() or f.read_bytes() != data:
                f.write_bytes(data)
                n += 1
        except OSError as e:
            log(f"  ! could not restore {f}: {e}")
    if n:
        log(f"  restored {n} CS2 settings file(s)")


class Session:
    def __init__(self, work: Path, log=print):
        self.log = log
        self.work = work
        self.hlae = find_hlae({})
        self.cs2 = find_cs2()
        self.game = self.cs2.parents[2] / "csgo"
        self.console = self.game / "console.log"
        self.port = _free_port()
        self.pid = None
        self.muter = None
        self.con = None
        self.snap = {}

    def start(self) -> None:
        if cs2_pids():
            raise SystemExit("error: CS2 is already running; close it first")
        self.snap = snapshot_settings()
        self.console.unlink(missing_ok=True)
        cmdline = (f"-steam -insecure +sv_lan 1 -sw -w {WIDTH} -h {HEIGHT} -novid -condebug "
                   f"-netconport {self.port} -language english -afxDisableSteamStorage")
        args = [str(self.hlae), "-customLoader", "-noGui", "-autoStart",
                "-hookDllPath", str(self.hlae.parent / "x64" / "AfxHookSource2.dll"),
                "-programPath", str(self.cs2), "-cmdLine", cmdline]
        from .hidden_proc import HiddenProcess
        HiddenProcess(args, str(self.hlae.parent))
        t0 = time.time()
        while time.time() - t0 < 120 and not self.pid:
            p = cs2_pids()
            if p:
                self.pid = min(p)
            time.sleep(0.5)
        if not self.pid:
            raise SystemExit("error: CS2 did not start")
        self.muter = _start_muter(self.pid, self.work / "mute.log")
        self.con = NetCon(self.port, wait_s=180)

    def log_text(self) -> str:
        return self.console.read_text(encoding="utf-8", errors="replace") if self.console.is_file() else ""

    def send(self, *cmds: str) -> None:
        for c in cmds:
            self.con.send(c)
            time.sleep(0.05)

    def wait_for(self, text: str, timeout: float, start: int = 0) -> bool:
        t0 = time.time()
        while time.time() - t0 < timeout:
            if text in self.log_text()[start:]:
                return True
            if self.pid not in cs2_pids():
                return False
            time.sleep(0.5)
        return False

    def stop(self) -> None:
        try:
            if self.muter and self.muter.poll() is None:
                self.muter.kill()
            if self.pid and self.pid in cs2_pids():
                _unmute(self.pid, self.work / "mute.log")
                try:
                    self.con.send("quit")
                except Exception:
                    pass
                for _ in range(20):
                    if self.pid not in cs2_pids():
                        break
                    time.sleep(0.5)
                if self.pid in cs2_pids():
                    _kill(self.pid)
                    for _ in range(20):
                        if self.pid not in cs2_pids():
                            break
                        time.sleep(0.5)
        finally:
            if self.con:
                self.con.close()
            restore_settings(self.snap, self.log)


def probe(work: Path) -> None:
    """Start CS2, try a few commands, print what the console said."""
    work.mkdir(parents=True, exist_ok=True)
    s = Session(work)
    try:
        s.start()
        print("netcon up, pid", s.pid)
        time.sleep(15)
        mark = len(s.log_text())
        s.send("echo PROBE_START", "mirv_cmd", "mirv_streams record fps", "spec_mode",
               "demo_gototick", "host_framerate", "cl_hud_color", "echo PROBE_END")
        s.wait_for("PROBE_END", 20, mark)
        time.sleep(1)
        print(s.log_text()[mark:][-6000:])
    finally:
        s.stop()


def render_clip(demo: Path, start: int, end: int, player: str, out_file: Path, work: Path,
                preroll_s: float = 5.0, log=print) -> Path | None:
    work.mkdir(parents=True, exist_ok=True)
    take = work / "take"
    shutil.rmtree(take, ignore_errors=True)
    s = Session(work, log)
    link_dir = s.game / "clipmaker"
    link_dir.mkdir(exist_ok=True)
    link = link_dir / "cs2_clip.dem"
    link.unlink(missing_ok=True)
    try:
        os.link(demo, link)           # same drive: no 500 MB copy
    except OSError:
        shutil.copy2(demo, link)
    first = max(0, start - int(preroll_s * 64))
    log(f"rendering in CS2 ({WIDTH}x{HEIGHT} @ {FPS} fps, ticks {start}-{end}, hidden, muted) ...")
    try:
        s.start()
        time.sleep(15)                 # main menu
        s.send(*[f"{k} {v}" for k, v in HUD.items()],
               "engine_no_focus_sleep 0", "fps_max 0", "snd_mute_losefocus 1", "cl_showfps 0",
               # demo-only overlays off: x-ray, name tags, telemetry, playback bar
               "mirv_cvar_unhide_all", "spec_show_xray 0", "spec_autodirector 0",
               "cl_teamid_overhead_mode 0", "cl_hud_telemetry_frametime_show 0",
               "cl_hud_telemetry_ping_show 0", "cl_hud_telemetry_net_misdelivery_show 0",
               "cl_hud_telemetry_serverrecvmargin_graph_show 0",
               "mirv_streams settings add ffmpeg clipmaker \"-c:v libx264 -preset veryfast -crf 10 "
               "-pix_fmt yuv420p {QUOTE}{AFX_STREAM_PATH}\\video.mp4{QUOTE}\"",
               "mirv_streams add normal video",
               "mirv_streams edit video settings clipmaker",
               f"mirv_streams record name \"{str(take).replace(chr(92), '/')}\"",
               f"mirv_streams record fps {FPS}",
               "mirv_streams record startMovieWav 1",
               "mirv_cmd clear",
               f"mirv_cmd addAtTick {first + 64} \"spec_player {player}; spec_mode 2; {HIDE}\"",
               f"mirv_cmd addAtTick {first + 128} \"{HIDE}\"",
               f"mirv_cmd addAtTick {start} \"spec_player {player}; mirv_streams record start\"",
               f"mirv_cmd addAtTick {end} \"mirv_streams record end\"",
               f"playdemo \"{str(link).replace(chr(92), '/')}\" start={first}")
        # follow the recording: done once the video exists and stops growing
        t0, seen, last, last_change = time.time(), False, -1, time.time()
        while time.time() - t0 < 900:
            if s.pid not in cs2_pids():
                log("  CS2 exited")
                break
            vids = list(take.rglob("video.mp4")) if take.exists() else []
            size = sum(v.stat().st_size for v in vids)
            if vids:
                seen = True
            if size != last:
                last, last_change = size, time.time()
            if seen and time.time() - last_change > 15:
                break
            if not seen and time.time() - t0 > 300:
                log("  recording never started")
                break
            time.sleep(1)
        time.sleep(2)
    finally:
        s.stop()
        link.unlink(missing_ok=True)
    if not list(take.rglob("video.mp4")):
        return None
    ffmpeg = find_ffmpeg(s.hlae)
    return render._mux(ffmpeg, take, out_file, log, (1920, 1080), (WIDTH, HEIGHT), net_graph=False)


if __name__ == "__main__":
    if sys.argv[1:2] == ["probe"]:
        probe(Path(sys.argv[2]))
    else:
        demo, start, end, player, out = sys.argv[1:6]
        out = Path(out).resolve()     # CS2 runs from its own folder: no relative paths
        r = render_clip(Path(demo).resolve(), int(start), int(end), player, out,
                        out.parent / "cs2_work")
        print(f"-> {r}" if r else "failed")
