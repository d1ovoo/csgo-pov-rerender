# How make_clips works

CS:GO can't play CS2 demos, and CS2's own demo playback only gives you the
spectator HUD. make_clips takes a different route: it **rebuilds** each clip
inside CS:GO. Bots on a local CS:GO server are driven tick by tick from the CS2
demo, the server records that as a SourceTV demo, and the CS:GO client plays
the demo back through HLAE from the player's eyes, with the normal player HUD.

```
CS2 .dem ─► parse ─► plan ─► export ─► replay (srcds + SourceMod) ─► render (CS:GO + HLAE) ─► ffmpeg ─► MP4
```

## 1. Parse (`clipmaker/parser.py`)

[demoparser2](https://github.com/LaihoE/demoparser) reads rounds, kills,
the roster and per-tick player state (position, view angles, velocity,
health, armor, weapon, ammo, duck, scope, shots) plus grenade throws and
detonations. Some details it has to handle:

* **Knife rounds and warmup:** the match starts at the last
  `round_announce_match_start`, so knife-round kills are dropped and round
  numbers match the scoreboard.
* **Coaches** show up as players (`Coach|…`). Only players alive at freeze end
  in at least one round are kept.
* **Older demos** have no `grenade_thrown` event; throws then come from
  `weapon_fire`.

## 2. Plan (`clipmaker/planner.py`)

1. Each selected kill gets a window `[tick − pad, tick + pad]` (pad: 2 s
   `fast`, 10 s `chill`).
2. Windows are clamped to the round's `[freeze end, official end]`. The official
   end is when the next round starts, about 7 s after the round is decided, so
   the last kill of a round keeps its padding (`--end-bound round_end` cuts at
   the moment the round is decided).
3. Windows are grouped by (round, POV player) and merged when they overlap or
   touch. Kills never merge across rounds or players.
4. `highlights` keeps only the (round, player) groups with at least
   `--min-kills` kills (teamkills don't count) and always merges each group into
   one continuous clip, so a 4k plays as one video.

Clip file names look like `r22_donk_5k_1m13s-1m44s.mp4`: round, player, kills,
and the time since freeze end. The printed ticks are demo ticks, so any clip
can be checked in CS2 with `demo_gototick <tick>`.

## 3. Export (`clipmaker/export.py`)

Each clip is written for the plugin as two files:

* `.kv`: players, weapon table, kills, grenade throws, score, round clock,
  skins
* `.bin`: per tick and per player: position, view angles, velocity, health,
  armor, weapon, ammo, duck, scope, and shot/walk/defuse flags

The export starts 20 s before the clip (the lead-in) so earlier deaths, smokes
and the kill feed are already in place when recording starts. View angles get a
light smoothing (5 ticks) except on the ticks where a shot or kill happens.

## 4. Replay (`clipmaker/server.py`, `sourcemod/scripting/csreplay.sp`)

The CLI compiles the SourceMod plugin, installs it on a CS:GO dedicated server
and starts `srcds` with SourceTV at the full tick rate. The plugin:

* adds one bot per player and restarts the round;
* every tick, sets each bot's position, angles, velocity, health, weapon, ammo
  and scope from the export;
* fires on the tick of each original shot (`IN_ATTACK`), so there's muzzle
  flash, tracers and recoil;
* forces each kill at its original tick, with the original weapon and headshot
  flag in the kill feed;
* throws each grenade from the original point with the original velocity, and
  pops smokes at the CS2 detonation point and time;
* records the clip with `tv_record`, then moves on to the next clip in the
  queue.

**Making the bots look like the real players:**

* **Names and avatars:** each player's Steam identity is written into the bot's
  userinfo and the "fake player" flag is cleared, so names show without `BOT`
  and the top bar shows the real Steam avatars.
* **Round and money:** the real round number, score and each player's money.
* **Skins:** each weapon gets the player's paint kit, seed and wear from the
  demo; the POV player also gets their knife and gloves. This needs SourceMod's
  `FollowCSGOServerGuidelines` set to `"no"`, which is fine because the server
  is LAN-only and only used for local rendering.
* **Money award lines** (`+$300: Award for neutralizing an enemy.`) are only
  sent to the player who earned them, so SourceTV never records them. The plugin
  forwards the POV player's to SourceTV.

**Smooth motion.** Moving a player with `TeleportEntity` every tick bumps
`m_ubInterpolationFrame`, which makes every model and the POV camera snap from
tick to tick (the replay looked like the models were vibrating). The plugin
saves and restores that field around each move, so the client interpolates
normally. The server is also started with `+tv_snapshotrate 64`: set later, the
demo stays at 32 snapshots per second.

**Running unattended.** The server runs on a private, invisible Windows desktop
(`clipmaker/hidden_proc.py`): no window, no focus stealing, no crash dialogs. A
watchdog restarts it if it crashes or stops responding, and the remaining
clips continue on a fresh server.

## 5. Render (`clipmaker/render.py`)

CS:GO is started through [HLAE](https://github.com/advancedfx/advancedfx) on
the same invisible desktop, muted in the Windows mixer, and driven over its
remote console (`-netconport`):

* `mirv_pov` turns the SourceTV demo into a POV demo, so you get the **player
  HUD** (money, health and armor, ammo, radar) instead of the spectator HUD;
* `mirv_cmd addAtTick` starts and stops `mirv_streams` recording on the clip's
  first and last tick;
* HLAE pipes the frames into ffmpeg (near lossless) and writes the game sound
  to a WAV.

The final ffmpeg pass draws a `net_graph 1` look-alike (`clipmaker/netgraph.py`,
since HLAE's capture leaves the real one out), stretches 4:3 to 1920×1080 and
muxes the sound.

**The look**

* 1280×960 stretched to 1920×1080, 120 fps (0.5× slow motion still plays at
  60 fps)
* light-blue HUD, radar scale 1, `hud_scaling 0.95`
* the POV player's own crosshair, decoded from the crosshair code stored in the
  CS2 demo (`clipmaker/crosshair.py`)

**Leaving no trace.** CS:GO reloads the saved `config.cfg` after the clip's
config runs, so the HUD settings are also written into it for the render. Every
config file the game touches is snapshotted before and restored afterwards, and
the game is unmuted in the mixer before it quits (Windows remembers per-app
mutes).

**Team-select screen.** When CS:GO plays several demos in one session it
sometimes shows the team-select screen over a whole clip. The renderer checks
the first seconds of each clip for it and renders that clip again in a fresh
session (up to two retries).

## Batches and resuming (`clipmaker/cli.py`)

Clips are processed in batches (12 clips or about 6 minutes of footage each),
so finished MP4s appear as the run goes and a crash only costs one batch.
Clips whose MP4 already exists are skipped, so re-running the same command
finishes an interrupted run. Intermediate files are deleted once a clip is done
(`--keep-files` keeps them).

The replay runs in real time (plus the lead-in) and HLAE records at about real
speed, with about a minute per game start. A 3k highlight takes a few minutes;
every kill of a player over a whole match is closer to an hour.

## Known limitations

* **The bomb isn't replicated.** Clips with a plant print a warning; the
  planted C4 and the bomb timer are missing.
* **Grenades** fly on CS:GO physics, so flashes, HEs and molotovs can land a
  little differently (smokes are forced to the CS2 position).
* **Tracers** follow CS:GO spread, so they don't land exactly where the original
  bullets did; the kill is forced anyway.
* **Map differences.** Where the CS:GO map differs from CS2 (usually floors a
  few units higher) a player can clip into the floor or a wall for a moment.
  These spots are listed after each clip (`--verbose` for all of them).
* **Skins and models** added in CS2 after CS:GO show their default finish (or
  your `default_skins`); agent models and music kits stay default.
* **Windows only:** the hidden desktop, the mixer muting and HLAE are
  Windows-specific.

## Extra: CS2 comparison render

`clipmaker/cs2.py` renders the same ticks straight from the CS2 demo in CS2
(HLAE's AfxHookSource2, hidden and muted, settings restored afterwards), for
side-by-side comparisons:

```powershell
.venv\Scripts\python -m clipmaker.cs2 demos\match.dem <start_tick> <end_tick> <player> output\clip_CS2.mp4
```

CS2 only plays demos from builds it's still compatible with (older demos fail
with `NETWORK_DISCONNECT_REPLAY_INCOMPATIBLE`), and it always uses the
spectator HUD in demo playback.
