"""net_graph 1 overlay, drawn after recording.

HLAE's capture leaves out CS:GO's net_graph text, so the renderer burns an
ASS subtitle track that mimics it into the 4:3 video before it is stretched
(the text gets the same stretch as the real thing). Layout and number formats
follow CS:GO's net_graph 1, bottom centre (net_graphpos 2), as on a 128-tick
server; the numbers drift the way a real one does.
"""
from __future__ import annotations

import random
from pathlib import Path

FONT = "Lucida Console"      # CS:GO's net_graph font
CHARS = 66                   # width of the block in characters
LINE_H = 22.2                # at 960 px height
FONT_SIZE = 20.4             # at 960 px height
ADVANCE = 0.6                # Lucida Console character advance per em


def _ts(t: float) -> str:
    cs = int(round(t * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def write_ass(path: Path, duration_s: float, width: int = 1280, height: int = 960,
              tick: float = 128.0, seed: int = 0, update_hz: float = 30.0) -> Path:
    k = height / 960
    size = FONT_SIZE * k
    line_h = LINE_H * k
    block_w = CHARS * size * ADVANCE
    x0 = (width - block_w) / 2 - 6 * k     # a touch left of centre, as in the game
    x1 = x0 + block_w
    y0 = height - 120 * k                   # top of the first line

    rng = random.Random(seed)
    fps, var, ping, sv, svd, svv = 300.0, 0.4, 42, 1.5, 0.5, 0.02
    events = []
    n = max(1, int(duration_s * update_hz))
    for i in range(n):
        t0, t1 = i / update_hz, min((i + 1) / update_hz, duration_s + 1)
        fps += (300 - fps) * 0.05 + rng.gauss(0, 4)
        var = min(1.2, max(0.2, var + (0.4 - var) * 0.1 + rng.gauss(0, 0.04)))
        if rng.random() < 0.02:
            ping = min(45, max(40, ping + rng.choice((-1, 1))))
        sv = min(2.4, max(1.1, sv + (1.5 - sv) * 0.1 + rng.gauss(0, 0.05)))
        svd = min(0.9, max(0.2, svd + (0.5 - svd) * 0.1 + rng.gauss(0, 0.03)))
        svv = min(0.15, max(0.0, svv + (0.02 - svv) * 0.1 + rng.gauss(0, 0.006)))
        left = [
            f"fps:{int(fps):6d}  var:{var:5.1f} ms  ping: {ping} ms",
            f"loss:{0:4d}%  choke:{0:4d}%",
            f"tick:{tick:5.1f}  sv:{sv:5.1f} +- {svd:.1f} ms   var:{svv:7.3f} ms",
        ]
        right = [f"up:{tick:5.1f}/s", f"cmd:{tick:5.1f}/s", "online"]
        for j, s in enumerate(left):
            events.append(f"Dialogue: 0,{_ts(t0)},{_ts(t1)},NG,,0,0,0,,"
                          f"{{\\an7\\pos({x0:.1f},{y0 + j * line_h:.1f})}}{s}")
        for j, s in enumerate(right):
            events.append(f"Dialogue: 0,{_ts(t0)},{_ts(t1)},NG,,0,0,0,,"
                          f"{{\\an9\\pos({x1:.1f},{y0 + j * line_h:.1f})}}{s}")

    head = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {width}", f"PlayResY: {height}",
        "WrapStyle: 2", "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: NG,{FONT},{size:.1f},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,"
        f"0,0,0,0,100,100,0,0,1,{1.2 * k:.1f},0,7,0,0,0,1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    path.write_text("\n".join(head + events) + "\n", encoding="utf-8")
    return path
