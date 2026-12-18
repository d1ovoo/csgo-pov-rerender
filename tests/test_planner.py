"""Planner tests on synthetic data (no demo needed).

Run:  .venv\\Scripts\\python -m pytest tests   (or just: python tests\\test_planner.py)
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipmaker.parser import Death, Match, Player, Round  # noqa: E402
from clipmaker import planner  # noqa: E402

TR = 64
A, B, V = "1", "2", "9"


def make_match(kills):
    rounds = [
        Round(1, 0, 1000, 20000, 20500, "CT", "t_killed"),
        Round(2, 20500, 21500, 40000, 40500, "T", "ct_killed"),
    ]
    players = {A: Player(A, "alice", {1: 2, 2: 2}), B: Player(B, "bob", {1: 2, 2: 2}),
               V: Player(V, "vic", {1: 3, 2: 3})}
    deaths = []
    for tick, who in kills:
        rnd = 1 if tick < 20500 else 2
        deaths.append(Death(tick, rnd, V, "vic", 3, who, players[who].name, 2, "ak47", False))
    return Match("x.dem", "de_test", TR, 0, rounds, deaths, players)


def plan(kills, pace="fast", mode="all", player=None, end_bound="official", min_kills=3):
    m = make_match(kills)
    ks = planner.select_kills(m, mode, player, min_kills)
    return planner.plan_kill_clips(m, ks, pace, end_bound, one_per_round=mode == "highlights")


def spans(clips):
    return [(c.pov_steamid, c.start_tick, c.end_tick, len(c.kills)) for c in clips]


def test_single_kill_padding():
    assert spans(plan([(5000, A)])) == [(A, 5000 - 128, 5000 + 128, 1)]
    assert spans(plan([(5000, A)], pace="chill")) == [(A, 5000 - 640, 5000 + 640, 1)]


def test_overlapping_kills_merge():
    assert spans(plan([(5000, A), (5100, A)])) == [(A, 4872, 5228, 2)]


def test_touching_windows_merge():
    # fast: windows [t-128, t+128]; 256 ticks apart -> they touch -> one clip
    assert spans(plan([(5000, A), (5256, A)])) == [(A, 4872, 5384, 2)]


def test_gap_does_not_merge():
    assert len(plan([(5000, A), (5257, A)])) == 2


def test_chain_merge():
    c = plan([(5000, A), (5200, A), (5400, A), (5600, A)])
    assert spans(c) == [(A, 4872, 5728, 4)]


def test_different_pov_never_merge():
    c = plan([(5000, A), (5010, B)])
    assert sorted(x[0] for x in spans(c)) == [A, B]


def test_never_merge_across_rounds_and_clamp():
    # kill at end of round 1 and start of round 2, chill pace would overlap
    # (default bound = official end: round 1 official end is tick 20500)
    c = plan([(19990, A), (21600, A)], pace="chill")
    assert spans(c) == [(A, 19990 - 640, 20500, 1), (A, 21500, 21600 + 640, 1)]


def test_round_final_kill_keeps_padding():
    # the round is decided on the last kill (round_end tick); the default bound
    # keeps the full after-kill padding because official end is 500 ticks later
    assert spans(plan([(20000, A)])) == [(A, 20000 - 128, 20000 + 128, 1)]


def test_round_end_bound_cuts_padding():
    c = plan([(20000, A)], end_bound="round_end")
    assert spans(c) == [(A, 20000 - 128, 20000, 1)]


def test_clamp_to_freeze_end():
    c = plan([(1050, A)], pace="chill")
    assert spans(c) == [(A, 1000, 1050 + 640, 1)]


def test_highlights_keep_multikill_rounds_only():
    # alice: 3 kills in round 1 (far apart), 1 in round 2; bob: 2 in round 1
    kills = [(5000, A), (9000, A), (15000, A), (6000, B), (7000, B), (25000, A)]
    c = plan(kills, mode="highlights")
    # one continuous clip covering the whole 3k, gaps included
    assert spans(c) == [(A, 5000 - 128, 15000 + 128, 3)]
    assert c[0].output.startswith("r01_alice_3k_")


def test_highlights_min_kills_and_player():
    kills = [(5000, A), (9000, A), (15000, A), (6000, B), (7000, B)]
    assert sorted(x[0] for x in spans(plan(kills, mode="highlights", min_kills=2))) == [A, B]
    assert spans(plan(kills, mode="highlights", min_kills=2, player=B)) == [(B, 6000 - 128, 7000 + 128, 2)]


def test_player_mode_filters():
    c = plan([(5000, A), (6000, B), (25000, A)], mode="player", player=A)
    assert [x[0] for x in spans(c)] == [A, A]


def test_filename():
    c = plan([(5000, A), (5100, A), (5200, A)])[0]
    assert c.output == "r01_alice_3k_1m00s-1m08s.mp4"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
