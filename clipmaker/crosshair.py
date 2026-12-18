"""CS2 crosshair codes -> CS:GO crosshair cvars.

CS2 demos store each player's crosshair in CCSPlayerController.m_szCrosshairCodes
as "CS" + 44 base-57 characters (the "cs2-v1" layout documented by the
csgo-sharecode project, github.com/akiver/csgo-sharecode, doc/code_layout.md).
Sizes in that code are pixels at the player's screen height, which is also
stored in the code. CS:GO sizes are in 1/480ths of the screen height
(YRES), so the CS:GO cvar is simply px * 480 / screen_height.
"""
from __future__ import annotations

DICTIONARY = "ABCDEFGHJKLMNOPQRSTUVWXYZabcdefhijkmnopqrstuvwxyz23456789"

# CS2 style -> CS:GO cl_crosshairstyle
#  CS2: 0 dynamic cross, 1 dynamic circle, 2 dynamic cross (legacy), 3 static circle,
#       4 static cross, 5 static cross (shot feedback), 6 dot only, 7 dynamic quad,
#       8 static square, 9 static quad
#  CS:GO: 2 classic, 3 classic dynamic, 4 classic static, 5 legacy
_STYLE = {0: 3, 1: 3, 2: 2, 3: 4, 4: 4, 5: 5, 6: 4, 7: 3, 8: 4, 9: 4}

# Used when the POV player has no (readable) code: a small static teal cross.
FALLBACK = {
    "cl_crosshairstyle": 4, "cl_crosshaircolor": 5,
    "cl_crosshaircolor_r": 0, "cl_crosshaircolor_g": 241, "cl_crosshaircolor_b": 150,
    "cl_crosshairusealpha": 1, "cl_crosshairalpha": 255,
    "cl_crosshairsize": 1, "cl_crosshairthickness": 0.9, "cl_crosshairgap": -3,
    "cl_crosshair_drawoutline": 0, "cl_crosshair_outlinethickness": 1,
    "cl_crosshairdot": 0, "cl_crosshair_t": 0,
}


def decode(code: str) -> dict | None:
    """Decode a "CS" + 44 char CS2 crosshair code. None if it isn't one."""
    if not code or not code.startswith("CS") or len(code) != 46:
        return None
    body = code[2:]
    if any(ch not in DICTIONARY for ch in body):
        return None
    n = 0
    for ch in reversed(body):
        n = n * 57 + DICTIONARY.index(ch)
    if n >= 1 << 256:
        return None
    b = n.to_bytes(32, "big")
    if b[0] != sum(b[1:]) % 256 or b[1] != 1:
        return None
    split = int.from_bytes(b[18:22], "little")
    return {
        "screen_height": int.from_bytes(b[2:4], "little") or 1080,
        "style": b[4] & 0x1F,
        "follow_recoil": bool(b[4] & 0x20),
        "center_dot": bool(b[4] & 0x40),
        "t_style": bool(b[4] & 0x80),
        "rgba": (b[5], b[6], b[7], b[8]),
        "outline_rgba": (b[9], b[10], b[11], b[12]),
        "thickness": b[13] & 0x3F,
        "outline_mode": b[13] >> 6,          # 0 none, 1 full, 2 half
        "gap": int.from_bytes(b[14:16], "little", signed=True),
        "length": b[16],
        "split_distance": split & 0x7F,
    }


def csgo_cvars(code: str, render_height: int) -> tuple[dict, bool]:
    """CS:GO crosshair cvars for a CS2 code: (cvars, decoded_ok)."""
    d = decode(code)
    if d is None:
        return dict(FALLBACK), False
    h = d["screen_height"]
    unit = 480.0 / h                          # px at the player's res -> CS:GO units
    r, g, b, a = d["rgba"]
    # CS:GO's static gap is ceil(4 * H / 1200) px plus cl_crosshairgap (unscaled px)
    base_gap = -(-4 * render_height // 1200)
    gap_px = d["gap"] * render_height / h
    cv = {
        "cl_crosshairstyle": _STYLE.get(d["style"], 4),
        "cl_crosshaircolor": 5,
        "cl_crosshaircolor_r": r, "cl_crosshaircolor_g": g, "cl_crosshaircolor_b": b,
        "cl_crosshairusealpha": 1, "cl_crosshairalpha": a,
        "cl_crosshairsize": round(0 if d["style"] == 6 else d["length"] * unit, 2),
        "cl_crosshairthickness": round(max(d["thickness"], 1) * unit, 2),
        # CS:GO truncates the gap to whole pixels (-3.1 would draw no gap at all)
        "cl_crosshairgap": int(round(gap_px)) - base_gap,
        "cl_crosshair_drawoutline": 1 if d["outline_mode"] else 0,
        "cl_crosshair_outlinethickness": 0.5 if d["outline_mode"] == 2 else 1,
        "cl_crosshairdot": 1 if (d["center_dot"] or d["style"] == 6) else 0,
        "cl_crosshair_t": 1 if d["t_style"] else 0,
    }
    return cv, True
