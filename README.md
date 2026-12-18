# csgo-pov-rerender

**Turn CS2 demos into CS:GO-style POV clips.**

Give `make_clips` a CS2 match demo and it finds the highlights, the multi-kill rounds or
every kill of one player, and renders each one as a clip that looks like it
was recorded in CS:GO while playing. You get the player HUD, the player's own
crosshair and skins, money award lines, net_graph, 4:3 stretched, at 120 fps.
One command, and it runs hidden in the background.

![donk's 5k on Mirage, re-rendered in CS:GO](docs/media/demo.gif)

<sub>donk, round 22, Spirit vs HEROIC on Mirage: rebuilt from the CS2 demo and recorded in CS:GO.</sub>

| | |
|---|---|
| ![HUD](docs/media/hud.jpg) | ![Kill](docs/media/kill.jpg) |

## Why this is not just "play the demo"

CS:GO can't open CS2 demos, and CS2's demo playback only gives you the
spectator HUD. So make_clips **rebuilds the clip inside CS:GO**:

```mermaid
flowchart LR
    A[CS2 .dem] --> B[Parse<br/>demoparser2]
    B --> C[Plan clips<br/>merge kill windows]
    C --> D[Export per-tick<br/>player state]
    D --> E[Replay on a CS:GO server<br/>SourceMod bots, SourceTV]
    E --> F[Record the POV<br/>CS:GO + HLAE]
    F --> G[ffmpeg<br/>net_graph, stretch, audio]
    G --> H[MP4]
```

1. **Parse** the CS2 demo: rounds, kills, and every player's position, aim,
   weapon, health, shots and grenades on every tick.
2. **Plan** the fewest clips that cover the kills you asked for, merging kills
   that are close together.
3. **Replay** each clip on a local CS:GO dedicated server. A SourceMod plugin
   (`sourcemod/scripting/csreplay.sp`) puts one bot per player and drives them
   tick by tick from the demo: movement, aim, shots, grenades, kills, money,
   skins, names and Steam avatars. SourceTV records it.
4. **Render** the recording in CS:GO through HLAE from the player's eyes, with
   the normal player HUD, and finish it with ffmpeg.

The game and the server run on an invisible Windows desktop and are muted.
Nothing appears on screen, nothing plays on your speakers, and your game
settings are restored afterwards. The details, including a few problems
solved along the way, are in **[docs/how-it-works.md](docs/how-it-works.md)**.

## Usage

```powershell
make_clips demos\match.dem info                          # rounds, players, kill counts
make_clips demos\match.dem highlights                    # every 3k, 4k and ace in the match
make_clips demos\match.dem highlights --player donk      # only donk's
make_clips demos\match.dem player --player donk          # every kill by donk
```

It prints the plan and asks before rendering:

```
CLIP PLAN  highlights  donk  3+ kills  pace=fast (+/-2s, bound=official)
  #  Rnd  POV            start tick  end tick  round time         dur  kills
  ...
  3   22  donk               168078    169216  1:21.2-1:39.0    17.8s  5k
          tick  168206   1:23.2  -> sjuush (ak47 HS)
          tick  168562   1:28.8  -> NertZ (ak47 HS)
          tick  168695   1:30.8  -> degster (ak47 HS)
          tick  169056   1:36.5  -> kyxsan (ak47)
          tick  169088   1:37.0  -> TeSeS (ak47)
          => r22_donk_5k_1m21s-1m39s.mp4
------------------------------------------------------------
12 kills -> 3 clip(s), 1.2 min of footage in total
```

Clips land in `output\<demo name>\clips\`.

| Option | |
|---|---|
| `--player NAME` | name (case-insensitive), a unique part of it, or a SteamID64 |
| `--min-kills N` | highlights: kills needed in a round (default 3) |
| `--pace fast\|chill` | padding before the first and after the last kill: 2 s or 10 s (default `fast`) |
| `--dry-run` | print the plan only |
| `--yes` / `-y` | don't ask for confirmation |
| `--clip 1,3` | only render these clips from the plan |
| `--out DIR` | output folder (default `output\<demo name>\`) |
| `--force` | render again even if the MP4 exists (otherwise finished clips are skipped, so re-running resumes) |

`make_clips <demo> highlights --help` lists the rest.

## Setup

Windows only. Install:

1. **Python 3.10+**, then in the project folder:

   ```powershell
   py -m venv .venv
   ```

   ```powershell
   .venv\Scripts\python -m pip install -r requirements.txt
   ```

2. **CS:GO** (the legacy *Counter-Strike: Global Offensive* app on Steam, which
   installs next to CS2 in `steamapps\common\csgo legacy\`). Steam must be
   running and signed in when you render.
3. **A CS:GO dedicated server** (app 740) through
   [SteamCMD](https://developer.valvesoftware.com/wiki/SteamCMD):

   ```powershell
   C:\steamcmd\steamcmd.exe +force_install_dir C:\csgo-ds +login anonymous +app_update 740 validate +quit
   ```

4. **[Metamod:Source](https://www.metamodsource.net/) and
   [SourceMod](https://www.sourcemod.net/)** (stable builds with CS:GO support),
   extracted into `C:\csgo-ds\csgo\`. The CLI compiles and installs the plugin
   itself.
5. **[HLAE](https://github.com/advancedfx/advancedfx/releases)** unzipped to
   `C:\hlae\`, with **ffmpeg** at `C:\hlae\ffmpeg\bin\ffmpeg.exe`.
6. Copy `config.example.json` to `config.json` and set the paths.

### Config

| Key | Default | |
|---|---|---|
| `server_dir` | | CS:GO dedicated server folder, e.g. `C:/csgo-ds` |
| `hlae_dir` | `C:/hlae` | HLAE folder (with `ffmpeg\bin\ffmpeg.exe`) |
| `csgo_exe` | found through Steam | path to the CS:GO legacy `csgo.exe` |
| `default_skins` | none | skins for weapons with none, or with a CS2-only skin: `{"AK-47": "Wild Lotus", "AWP": {"skin": "Dragon Lore", "wear": 0.01}}` |
| `render_fps` | 120 | frame rate |
| `render_width` / `render_height` | 1280 / 960 | resolution CS:GO renders at (4:3) |
| `output_width` / `output_height` | 1920 / 1080 | final size (stretched) |
| `net_graph` | true | draw the net_graph overlay |
| `hud_cvars` | light-blue HUD | any HUD cvars, e.g. `{"cl_hud_color": 0}` |
| `crosshair` | the player's own | fixed crosshair cvars for every clip |

## Limitations

* The bomb isn't replicated yet (no planted C4 or bomb timer).
* Grenades fly on CS:GO physics, so a molotov or flash can land slightly
  differently. Smokes are placed exactly.
* Where CS:GO's version of a map differs from CS2's, a player can clip into the
  floor for a moment.
* Rendering runs in real time: a highlight takes a few minutes, a full player
  run on a whole match can take an hour or more.

## Project layout

```
make_clips.cmd / make_clips.py   entry point
clipmaker/parser.py              CS2 demo parsing (demoparser2)
clipmaker/planner.py             kill selection and clip planning
clipmaker/cli.py                 command line, batches, resume
clipmaker/export.py              per-tick export for the replay plugin
clipmaker/server.py              plugin install, CS:GO server runs, SourceTV demos
clipmaker/render.py              CS:GO + HLAE recording, ffmpeg finishing
clipmaker/netgraph.py            net_graph overlay
clipmaker/crosshair.py           CS2 crosshair code -> CS:GO cvars
clipmaker/skins.py               CS:GO skin catalogue, default skins
clipmaker/hidden_proc.py         processes on an invisible Windows desktop
clipmaker/mute_app.ps1           per-app mute while rendering
sourcemod/scripting/csreplay.sp  SourceMod replay plugin
tests/test_planner.py            planner tests
```

```powershell
.venv\Scripts\python tests\test_planner.py
```

## Credits

[demoparser2](https://github.com/LaihoE/demoparser) for parsing CS2 demos,
[HLAE](https://github.com/advancedfx/advancedfx) for recording,
[SourceMod](https://www.sourcemod.net/) and Metamod:Source for the replay
plugin, and the csgo-sharecode project for the crosshair code layout.

Not affiliated with or endorsed by Valve. Counter-Strike is a trademark of
Valve Corporation.

## License

GPL-3.0, see [LICENSE](LICENSE).
