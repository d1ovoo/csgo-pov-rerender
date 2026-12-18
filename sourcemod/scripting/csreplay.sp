/**
 * csreplay - replays CS2 demo data on a CS:GO server with bots, for SourceTV.
 *
 * Data comes from clipmaker/export.py:
 *   addons/sourcemod/data/csreplay/<clip>.kv   meta (players, weapons, kills, grenades, ...)
 *   addons/sourcemod/data/csreplay/<clip>.bin  per-tick frames (see export.py for layout)
 *   addons/sourcemod/data/csreplay/queue.txt   clip ids to play, one per line
 *
 * State is SET every tick (origin, angles, velocity, health, weapon, scope,
 * duck) instead of simulating movement input, so CS2 subtick vs CS:GO tick
 * physics can't drift. Kills are forced at their original ticks; all other
 * damage is blocked. The only usercmd fields we write are view angles and the
 * attack/duck/walk buttons (for shot animations, tracers and crouch poses).
 *
 * Output per clip:
 *   <game dir>/<clip>.dem                       SourceTV recording
 *   data/csreplay/<clip>.result.txt             timing (for HLAE) + status
 *   data/csreplay/<clip>.geom.txt               inside-wall / in-air reports
 */
#include <sourcemod>
#include <sdktools>
#include <sdkhooks>
#include <cstrike>

#pragma semicolon 1
#pragma newdecls required

#define PLUGIN_VERSION "0.1.0"

#define MAGIC        0x50525343
#define HEADER_CELLS 8
#define CELLS        16
#define MAX_RP       16          // replay players per clip
#define MAX_WEAPONS  64
#define MAX_EVENTS   256

// cell layout (keep in sync with export.py)
#define C_FLAGS   0
#define C_X       1
#define C_Y       2
#define C_Z       3
#define C_PITCH   4
#define C_YAW     5
#define C_VX      6
#define C_VY      7
#define C_VZ      8
#define C_HEALTH  9
#define C_ARMOR   10
#define C_WEAPON  11
#define C_AMMO    12
#define C_DUCK    13
#define C_ZOOM    14
#define C_MONEY   15

#define F_ALIVE    (1<<0)
#define F_FIRE     (1<<1)
#define F_SCOPED   (1<<2)
#define F_AIRBORNE (1<<3)
#define F_WALKING  (1<<4)
#define F_DEFUSING (1<<5)
#define F_HELMET   (1<<6)
#define F_DEFUSER  (1<<7)
#define F_DUCKING  (1<<8)

#define GEOM_EVERY 4             // geometry check every N frames

public Plugin myinfo =
{
	name = "csreplay",
	author = "make_clips",
	description = "Replays exported CS2 demo data with bots and records it with SourceTV",
	version = PLUGIN_VERSION,
	url = ""
};

ConVar g_cvAutoplay;
ConVar g_cvQuit;
ConVar g_cvSetupDelay;
ConVar g_cvSkipNades;

Handle g_hWeaponSwitch = null;

// ---- queue
ArrayList g_queue;

// ---- current clip
char  g_clipId[96];
bool  g_loaded;
bool  g_playing;
bool  g_waitingBots;
File  g_bin;
int   g_numFrames, g_numPlayers, g_firstTick, g_recordFrame;
int   g_frame;
int   g_frameServerTick0;          // GetGameTickCount() at frame 0
int   g_recordServerTick = -1;
int   g_scoreT, g_scoreCT, g_roundTime;
float g_roundElapsed;
char  g_map[64];

char  g_pName[MAX_RP][MAX_NAME_LENGTH];
int   g_pAccount[MAX_RP];      // Steam account id of the real player (0 = unknown)
#define MAX_SKINS 24
int   g_skCount[MAX_RP];
int   g_skDef[MAX_RP][MAX_SKINS];
int   g_skPaint[MAX_RP][MAX_SKINS];
int   g_skSeed[MAX_RP][MAX_SKINS];
float g_skWear[MAX_RP][MAX_SKINS];
int   g_glDef[MAX_RP];          // gloves (0 = none): item def, paint kit, seed, wear
int   g_glPaint[MAX_RP];
int   g_glSeed[MAX_RP];
float g_glWear[MAX_RP];
bool  g_giveFailLogged[64];
int   g_knifeDefFixed;          // knives whose def index we had to set ourselves
int   g_glovesGiven;
int   g_pTeam[MAX_RP];
int   g_pClient[MAX_RP];
int   g_clientIdx[MAXPLAYERS + 1];

char  g_wClass[MAX_WEAPONS][48];
int   g_wDef[MAX_WEAPONS];
int   g_numWeapons;

// kills
int   g_kFrame[MAX_EVENTS], g_kAtt[MAX_EVENTS], g_kVic[MAX_EVENTS];
bool  g_kHS[MAX_EVENTS];
char  g_kWeapon[MAX_EVENTS][32];
int   g_numKills;

// grenades
int   g_gFrame[MAX_EVENTS], g_gThrower[MAX_EVENTS];
char  g_gClass[MAX_EVENTS][40];
bool  g_gInc[MAX_EVENTS];
float g_gOrigin[MAX_EVENTS][3], g_gVel[MAX_EVENTS][3];
int   g_gDetFrame[MAX_EVENTS];       // CS2 detonation frame (-1 = unknown)
float g_gDet[MAX_EVENTS][3];         // CS2 detonation position
int   g_gEntRef[MAX_EVENTS];         // spawned projectile
int   g_numNades;
int   g_roundGen;                    // bumps on every round_start
float g_restartAt = -1.0;            // game time our mp_restartgame takes effect

int   g_cur[MAX_RP * CELLS];

// forced-kill state
bool  g_forcing;
char  g_forceWeapon[32];
bool  g_forceHS;

// geometry log
File  g_geom;
int   g_geomCount;
int   g_lastGeomFrame[MAX_RP][2];   // [inside wall, in air]

int   g_unexpectedDeaths;

// self-check counters (written to <clip>.result.txt)
int   g_killsForced, g_killsExpected;
int   g_pov = -1;                 // replay index of the POV player (the one being filmed)
int   g_awardsForwarded;
int   g_interpKept;              // per-tick moves that would have broken interpolation
int   g_nadesSpawned, g_nadesDetonated;
float g_maxPosErr, g_sumPosErr, g_maxYawErr, g_sumYawErr;
int   g_errSamples;
int   g_maxEntIndex;
int   g_maxRounds = 24;
int   g_botFlagCleared;
int   g_roundEndsBlocked, g_roundRestarts;
bool  g_restartPropOk;
int   g_replays;
int   g_runCmdCalls, g_shotsExpected, g_shotsFired, g_giveFailures;
int   g_maxPosErrFrame = -1, g_maxPosErrPlayer = -1, g_maxYawErrFrame = -1, g_maxYawErrPlayer = -1;
File  g_dbg;   // <clip>.debug.txt: grenade spawns/detonations, large errors

// ============================================================================
public void OnPluginStart()
{
	g_cvAutoplay   = CreateConVar("sm_csreplay_autoplay", "1", "Play data/csreplay/queue.txt on map start");
	g_cvQuit       = CreateConVar("sm_csreplay_quit", "1", "Quit the server when the queue is done");
	g_cvSkipNades  = CreateConVar("sm_csreplay_skip_nades", "", "Comma list of projectile classes not to spawn (debugging)");
	g_cvSetupDelay = CreateConVar("sm_csreplay_setup_delay", "1.0", "Seconds between round start and playback");

	RegServerCmd("sm_csreplay_play", Cmd_Play, "sm_csreplay_play <clip id>  - play one exported clip");
	RegServerCmd("sm_csreplay_queue", Cmd_Queue, "play data/csreplay/queue.txt");
	RegServerCmd("sm_csreplay_stop", Cmd_Stop, "stop playback");

	HookEvent("round_start", Event_RoundStart, EventHookMode_PostNoCopy);
	HookEvent("player_death", Event_PlayerDeathPre, EventHookMode_Pre);
	HookEvent("smokegrenade_detonate", Event_NadeDetonate);
	HookEvent("flashbang_detonate", Event_NadeDetonate);
	HookEvent("hegrenade_detonate", Event_NadeDetonate);
	HookEvent("inferno_startburn", Event_NadeDetonate);
	HookEvent("decoy_started", Event_NadeDetonate);
	HookEvent("weapon_fire", Event_WeaponFire, EventHookMode_PostNoCopy);
	HookEvent("smokegrenade_expired", Event_DebugEvent);
	HookEvent("inferno_expire", Event_DebugEvent);

	g_queue = new ArrayList(ByteCountToCells(96));

	// money award lines ("+$300: Award for neutralizing an enemy.") go only to
	// the player who earned them, so SourceTV never records them: re-send the
	// POV player's to everyone (SourceTV included)
	UserMsg textMsg = GetUserMessageId("TextMsg");
	if (textMsg != INVALID_MESSAGE_ID)
		HookUserMessage(textMsg, Hook_TextMsg, false);

	GameData gd = new GameData("sdkhooks.games");
	if (gd != null)
	{
		StartPrepSDKCall(SDKCall_Player);
		if (PrepSDKCall_SetFromConf(gd, SDKConf_Virtual, "Weapon_Switch"))
		{
			PrepSDKCall_AddParameter(SDKType_CBaseEntity, SDKPass_Pointer);
			PrepSDKCall_AddParameter(SDKType_PlainOldData, SDKPass_Plain);
			PrepSDKCall_SetReturnInfo(SDKType_Bool, SDKPass_Plain);
			g_hWeaponSwitch = EndPrepSDKCall();
		}
		delete gd;
	}
	if (g_hWeaponSwitch == null)
		LogError("Weapon_Switch SDKCall unavailable, falling back to 'use <weapon>'");

	for (int i = 0; i <= MaxClients; i++)
		g_clientIdx[i] = -1;
	for (int i = 1; i <= MaxClients; i++)
		if (IsClientInGame(i))
			OnClientPutInServer(i);
}

public void OnMapStart()
{
	g_restartPropOk = FindSendPropInfo("CCSGameRulesProxy", "m_flRestartRoundTime") > 0;
	PrecacheModel("models/weapons/w_eq_smokegrenade_thrown.mdl");
	PrecacheModel("models/weapons/w_eq_flashbang_dropped.mdl");
	PrecacheModel("models/weapons/w_eq_fraggrenade_dropped.mdl");
	PrecacheModel("models/weapons/w_eq_molotov_dropped.mdl");
	PrecacheModel("models/weapons/w_eq_incendiarygrenade_dropped.mdl");
	PrecacheModel("models/weapons/w_eq_decoy_dropped.mdl");

	g_playing = false;
	g_waitingBots = false;
	if (g_cvAutoplay.BoolValue)
		CreateTimer(3.0, Timer_AutoQueue, _, TIMER_FLAG_NO_MAPCHANGE);
}

public void OnClientPutInServer(int client)
{
	g_clientIdx[client] = -1;
	SDKHook(client, SDKHook_OnTakeDamage, Hook_OnTakeDamage);
}

public void OnClientDisconnect(int client)
{
	int idx = g_clientIdx[client];
	if (idx >= 0)
		g_pClient[idx] = 0;
	g_clientIdx[client] = -1;
}

// ============================================================================
// Commands / queue
// ============================================================================
public Action Timer_AutoQueue(Handle t)
{
	LoadQueue();
	StartNext();
	return Plugin_Stop;
}

public Action Cmd_Queue(int args)
{
	LoadQueue();
	StartNext();
	return Plugin_Handled;
}

public Action Cmd_Play(int args)
{
	if (args < 1)
	{
		PrintToServer("usage: sm_csreplay_play <clip id>");
		return Plugin_Handled;
	}
	char id[96];
	GetCmdArg(1, id, sizeof(id));
	g_queue.Clear();
	g_queue.PushString(id);
	StartNext();
	return Plugin_Handled;
}

public Action Cmd_Stop(int args)
{
	StopClip("stopped");
	g_queue.Clear();
	return Plugin_Handled;
}

void LoadQueue()
{
	char path[PLATFORM_MAX_PATH];
	BuildPath(Path_SM, path, sizeof(path), "data/csreplay/queue.txt");
	g_queue.Clear();
	File f = OpenFile(path, "r");
	if (f == null)
	{
		PrintToServer("[csreplay] no queue file at %s", path);
		return;
	}
	char line[96];
	while (f.ReadLine(line, sizeof(line)))
	{
		TrimString(line);
		if (line[0] != '\0' && line[0] != '#')
			g_queue.PushString(line);
	}
	delete f;
	PrintToServer("[csreplay] %d clip(s) queued", g_queue.Length);
}

void StartNext()
{
	while (g_queue.Length > 0)
	{
		char id[96];
		g_queue.GetString(0, id, sizeof(id));
		g_queue.Erase(0);
		if (LoadClip(id))
		{
			BeginClip();
			return;
		}
		WriteResult(id, "load_failed");
	}
	PrintToServer("[csreplay] queue done");
	if (g_cvQuit.BoolValue)
		CreateTimer(3.0, Timer_Quit);
}

public Action Timer_Quit(Handle t)
{
	ServerCommand("quit");
	return Plugin_Stop;
}

// ============================================================================
// Loading
// ============================================================================
bool LoadClip(const char[] id)
{
	UnloadClip();
	strcopy(g_clipId, sizeof(g_clipId), id);

	char path[PLATFORM_MAX_PATH];
	BuildPath(Path_SM, path, sizeof(path), "data/csreplay/%s.kv", id);
	KeyValues kv = new KeyValues("csreplay");
	if (!kv.ImportFromFile(path))
	{
		LogError("cannot read %s", path);
		delete kv;
		return false;
	}

	kv.GetString("map", g_map, sizeof(g_map));
	char cur[64];
	GetCurrentMap(cur, sizeof(cur));
	if (StrContains(cur, g_map, false) == -1)
	{
		LogError("clip %s is for %s but the server runs %s", id, g_map, cur);
		delete kv;
		return false;
	}

	g_recordFrame   = kv.GetNum("record_frame");
	g_scoreT        = kv.GetNum("score_t");
	g_maxRounds     = kv.GetNum("max_rounds", 24);
	g_scoreCT       = kv.GetNum("score_ct");
	g_roundTime     = kv.GetNum("round_time", 115);
	g_roundElapsed  = kv.GetFloat("round_elapsed_at_first");
	g_pov           = kv.GetNum("pov", -1);

	g_numPlayers = 0;
	if (kv.JumpToKey("players") && kv.GotoFirstSubKey())
	{
		do
		{
			if (g_numPlayers >= MAX_RP) break;
			kv.GetString("name", g_pName[g_numPlayers], MAX_NAME_LENGTH);
			g_pTeam[g_numPlayers] = kv.GetNum("team");
			g_pAccount[g_numPlayers] = kv.GetNum("account_id", 0);
			int p = g_numPlayers;
			g_skCount[p] = 0;
			g_glDef[p] = 0;
			if (kv.JumpToKey("gloves"))
			{
				g_glDef[p] = kv.GetNum("def");
				g_glPaint[p] = kv.GetNum("paint");
				g_glSeed[p] = kv.GetNum("seed");
				g_glWear[p] = kv.GetFloat("wear", 0.01);
				kv.GoBack();
			}
			if (kv.JumpToKey("skins"))
			{
				if (kv.GotoFirstSubKey())
				{
				do
				{
					if (g_skCount[p] >= MAX_SKINS) break;
					char key[16];
					kv.GetSectionName(key, sizeof(key));
					int k = g_skCount[p]++;
					g_skDef[p][k] = StringToInt(key);
					g_skPaint[p][k] = kv.GetNum("paint");
					g_skSeed[p][k] = kv.GetNum("seed");
					g_skWear[p][k] = kv.GetFloat("wear", 0.01);
				} while (kv.GotoNextKey());
				kv.GoBack();
				}
				kv.GoBack();
			}
			g_pClient[g_numPlayers] = 0;
			g_numPlayers++;
		} while (kv.GotoNextKey());
		kv.Rewind();
	}

	g_numWeapons = 0;
	if (kv.JumpToKey("weapons") && kv.GotoFirstSubKey())
	{
		do
		{
			if (g_numWeapons >= MAX_WEAPONS) break;
			kv.GetString("class", g_wClass[g_numWeapons], sizeof(g_wClass[]));
			g_wDef[g_numWeapons] = kv.GetNum("def");
			g_numWeapons++;
		} while (kv.GotoNextKey());
		kv.Rewind();
	}

	g_numKills = 0;
	if (kv.JumpToKey("kills") && kv.GotoFirstSubKey())
	{
		do
		{
			if (g_numKills >= MAX_EVENTS) break;
			g_kFrame[g_numKills] = kv.GetNum("frame");
			g_kAtt[g_numKills]   = kv.GetNum("attacker", -1);
			g_kVic[g_numKills]   = kv.GetNum("victim");
			g_kHS[g_numKills]    = kv.GetNum("headshot") != 0;
			kv.GetString("weapon", g_kWeapon[g_numKills], sizeof(g_kWeapon[]));
			g_numKills++;
		} while (kv.GotoNextKey());
		kv.Rewind();
	}

	g_numNades = 0;
	if (kv.JumpToKey("grenades") && kv.GotoFirstSubKey())
	{
		do
		{
			if (g_numNades >= MAX_EVENTS) break;
			g_gFrame[g_numNades]   = kv.GetNum("frame");
			g_gThrower[g_numNades] = kv.GetNum("thrower", -1);
			g_gInc[g_numNades]     = kv.GetNum("incendiary") != 0;
			kv.GetString("class", g_gClass[g_numNades], sizeof(g_gClass[]));
			g_gOrigin[g_numNades][0] = kv.GetFloat("ox");
			g_gOrigin[g_numNades][1] = kv.GetFloat("oy");
			g_gOrigin[g_numNades][2] = kv.GetFloat("oz");
			g_gVel[g_numNades][0] = kv.GetFloat("vx");
			g_gVel[g_numNades][1] = kv.GetFloat("vy");
			g_gVel[g_numNades][2] = kv.GetFloat("vz");
			g_gDetFrame[g_numNades] = kv.GetNum("det_frame", -1);
			g_gDet[g_numNades][0] = kv.GetFloat("dx");
			g_gDet[g_numNades][1] = kv.GetFloat("dy");
			g_gDet[g_numNades][2] = kv.GetFloat("dz");
			g_gEntRef[g_numNades] = INVALID_ENT_REFERENCE;
			g_numNades++;
		} while (kv.GotoNextKey());
		kv.Rewind();
	}
	delete kv;

	BuildPath(Path_SM, path, sizeof(path), "data/csreplay/%s.bin", id);
	g_bin = OpenFile(path, "rb");
	if (g_bin == null)
	{
		LogError("cannot open %s", path);
		return false;
	}
	int hdr[HEADER_CELLS];
	if (g_bin.Read(hdr, HEADER_CELLS, 4) != HEADER_CELLS || hdr[0] != MAGIC)
	{
		LogError("%s: bad header", path);
		delete g_bin;
		return false;
	}
	if (hdr[3] != g_numPlayers || hdr[4] != CELLS)
	{
		LogError("%s: header mismatch (players %d/%d, cells %d/%d)", path, hdr[3], g_numPlayers, hdr[4], CELLS);
		delete g_bin;
		return false;
	}
	g_numFrames   = hdr[2];
	g_firstTick   = hdr[5];
	g_recordFrame = hdr[7];

	BuildPath(Path_SM, path, sizeof(path), "data/csreplay/%s.geom.txt", id);
	g_geom = OpenFile(path, "w");
	if (g_geom != null)
		g_geom.WriteLine("frame\ttick\tplayer\tproblem\tx\ty\tz\tlift");

	BuildPath(Path_SM, path, sizeof(path), "data/csreplay/%s.debug.txt", id);
	g_dbg = OpenFile(path, "w");
	ResetCounters();
	g_replays = 0;

	g_loaded = true;
	PrintToServer("[csreplay] loaded %s: %d frames, %d players, %d kills, %d grenades",
		id, g_numFrames, g_numPlayers, g_numKills, g_numNades);
	return true;
}

// Per-playback metrics; reset at load and when playback starts over.
void ResetCounters()
{
	g_geomCount = 0;
	g_unexpectedDeaths = 0;
	g_killsForced = 0;
	g_awardsForwarded = 0;
	g_interpKept = 0;
	g_killsExpected = g_numKills;
	g_nadesSpawned = 0;
	g_nadesDetonated = 0;
	g_maxPosErr = 0.0; g_sumPosErr = 0.0;
	g_maxYawErr = 0.0; g_sumYawErr = 0.0;
	g_errSamples = 0;
	g_maxEntIndex = 0;
	g_botFlagCleared = 0;
	g_roundEndsBlocked = 0; g_roundRestarts = 0;
	g_runCmdCalls = 0; g_shotsExpected = 0; g_shotsFired = 0; g_giveFailures = 0;
	g_knifeDefFixed = 0; g_glovesGiven = 0;
	for (int k = 0; k < sizeof(g_giveFailLogged); k++) g_giveFailLogged[k] = false;
	g_maxPosErrFrame = -1; g_maxPosErrPlayer = -1; g_maxYawErrFrame = -1; g_maxYawErrPlayer = -1;
	g_recordServerTick = -1;
	for (int i = 0; i < MAX_RP; i++)
	{
		g_lastGeomFrame[i][0] = -1000;
		g_lastGeomFrame[i][1] = -1000;
	}
}

void UnloadClip()
{
	g_loaded = false;
	g_playing = false;
	g_waitingBots = false;
	delete g_bin;
	delete g_geom;
	delete g_dbg;
	for (int i = 1; i <= MaxClients; i++)
		g_clientIdx[i] = -1;
}

// ============================================================================
// Setup: server cvars, bots, round restart
// ============================================================================
// Bots are kept from one clip to the next: if the teams ever go empty, CS:GO
// schedules its own "game commencing" restart a few seconds after they fill
// up again, which would land in the middle of the next clip.
void BeginClip()
{
	ServerCommand("exec csreplay.cfg");
	ServerExecute();
	CreateTimer(0.5, Timer_AddBots, _, TIMER_FLAG_NO_MAPCHANGE);
}

public Action Timer_AddBots(Handle t)
{
	int needT = 0, needCT = 0;
	for (int i = 0; i < g_numPlayers; i++)
	{
		if (g_pTeam[i] == CS_TEAM_T) needT++; else needCT++;
	}
	int bots[MAXPLAYERS + 1], nb = 0, haveT = 0, haveCT = 0;
	for (int c = 1; c <= MaxClients; c++)
	{
		if (!IsClientInGame(c) || !IsFakeClient(c) || IsClientSourceTV(c)) continue;
		bots[nb++] = c;
		if (GetClientTeam(c) == CS_TEAM_T) haveT++;
		else if (GetClientTeam(c) == CS_TEAM_CT) haveCT++;
	}
	// too many bots: kick the extras
	for (int k = g_numPlayers; k < nb; k++)
		KickClient(bots[k], "csreplay: not needed");
	// too few: add the missing ones on the team that lacks them
	int missing = g_numPlayers - nb;
	int addT = needT - haveT;
	if (addT < 0) addT = 0;
	for (int k = 0; k < missing; k++)
		ServerCommand(k < addT ? "bot_add_t" : "bot_add_ct");
	g_waitingBots = true;
	CreateTimer(0.25, Timer_WaitBots, 0, TIMER_REPEAT | TIMER_FLAG_NO_MAPCHANGE);
	return Plugin_Stop;
}

public Action Timer_WaitBots(Handle t)
{
	static int tries = 0;
	if (!g_waitingBots) { tries = 0; return Plugin_Stop; }

	// Assign unassigned bots to unassigned replay players (same team first).
	for (int pass = 0; pass < 2; pass++)
	{
		for (int i = 0; i < g_numPlayers; i++)
		{
			if (g_pClient[i] != 0) continue;
			for (int c = 1; c <= MaxClients; c++)
			{
				if (!IsClientInGame(c) || !IsFakeClient(c) || IsClientSourceTV(c) || g_clientIdx[c] != -1)
					continue;
				int team = GetClientTeam(c);
				if (pass == 0 && team != g_pTeam[i]) continue;
				if (team < CS_TEAM_T) continue;
				if (team != g_pTeam[i]) CS_SwitchTeam(c, g_pTeam[i]);
				g_pClient[i] = c;
				g_clientIdx[c] = i;
				SetClientName(c, g_pName[i]);
				break;
			}
		}
	}

	int have = 0;
	for (int i = 0; i < g_numPlayers; i++)
		if (g_pClient[i] != 0) have++;

	if (have == g_numPlayers)
	{
		tries = 0;
		g_waitingBots = false;
		PrintToServer("[csreplay] %d bots ready, restarting round", have);
		ServerCommand("mp_restartgame 1");
		g_restartAt = GetGameTime() + 1.0;
		return Plugin_Stop;
	}
	if (++tries > 60)
	{
		tries = 0;
		g_waitingBots = false;
		LogError("only %d/%d bots joined (check bot_quota / maxplayers)", have, g_numPlayers);
		WriteResult(g_clipId, "bots_failed");
		UnloadClip();
		StartNext();
		return Plugin_Stop;
	}
	return Plugin_Continue;
}

// Several round_starts can arrive (warmup end, mp_restartgame): only the
// last one gets a setup, otherwise a later restart would undo it.
// While a clip plays nothing may end the round: not the clock, not an
// elimination, not CS:GO's own "game commencing" restart after the bots
// rejoin. Any of those would respawn everyone at the spawns mid-clip.
public Action CS_OnTerminateRound(float &delay, CSRoundEndReason &reason)
{
	if (!g_playing) return Plugin_Continue;
	g_roundEndsBlocked++;
	Dbg("blocked_round_end\tframe %d\treason %d", g_frame, view_as<int>(reason));
	return Plugin_Handled;
}

public void Event_RoundStart(Event e, const char[] name, bool dontBroadcast)
{
	if (g_playing)
	{
		g_roundRestarts++;
		Dbg("round_start_during_play\tframe %d", g_frame);
	}
	g_roundGen++;
	// Only the round started by our own mp_restartgame counts; earlier ones
	// (warmup end, "game commencing") would be undone by that restart.
	if (g_restartAt < 0.0 || GetGameTime() < g_restartAt - 0.1)
		return;
	if (g_loaded && !g_playing && !g_waitingBots && g_pClient[0] != 0)
		CreateTimer(g_cvSetupDelay.FloatValue, Timer_Setup, g_roundGen, TIMER_FLAG_NO_MAPCHANGE);
}

// CS:GO shows "BOT " before the name of every fake client. The client takes
// that from the fakeplayer flag in the userinfo string table (player_info_t),
// which the SourceTV demo records, so clear it there. Layout (CS:GO):
// 0 version(8) 8 xuid(8) 16 name[128] 144 userid 148 guid[33] 184 friendsID
// 188 friendsName[128] 316 fakeplayer 317 ishltv
#define UI_NAME_OFS 16
#define UI_FAKE_OFS 316
#define UI_XUID_OFS 8       // uint64, big endian in the table
#define UI_GUID_OFS 148     // "STEAM_1:y:z"
#define UI_FRIENDS_OFS 184  // uint32 account id, big endian

void PutBE32(char[] data, int ofs, int v)
{
	data[ofs]     = (v >> 24) & 0xFF;
	data[ofs + 1] = (v >> 16) & 0xFF;
	data[ofs + 2] = (v >> 8) & 0xFF;
	data[ofs + 3] = v & 0xFF;
}

// Also give the bot the real player's Steam identity (xuid, guid, friendsID),
// so the player HUD shows their Steam avatar instead of an empty one.
void ClearBotFlag(int c, int account)
{
	int table = FindStringTable("userinfo");
	if (table == INVALID_STRING_TABLE) return;
	char data[1024];
	int len = GetStringTableData(table, c - 1, data, sizeof(data));
	if (len <= UI_FAKE_OFS + 1) return;
	char name[MAX_NAME_LENGTH];
	GetClientName(c, name, sizeof(name));
	if (strncmp(data[UI_NAME_OFS], name, strlen(name)) != 0)
	{
		Dbg("userinfo\tlayout unexpected for %N, BOT prefix left", c);
		return;
	}
	if (data[UI_FAKE_OFS] == 0 && (account == 0 || data[UI_FRIENDS_OFS + 3] == (account & 0xFF)))
		return;
	data[UI_FAKE_OFS] = 0;
	if (account != 0)
	{
		PutBE32(data, UI_XUID_OFS, 0x01100001);
		PutBE32(data, UI_XUID_OFS + 4, account);
		PutBE32(data, UI_FRIENDS_OFS, account);
		char guid[33];
		FormatEx(guid, sizeof(guid), "STEAM_1:%d:%d", account & 1, account >>> 1);
		int glen = strlen(guid);
		for (int k = 0; k < 33; k++)
		{
			if (k < glen) data[UI_GUID_OFS + k] = guid[k];
			else data[UI_GUID_OFS + k] = 0;
		}
	}
	bool locked = LockStringTables(false);
	SetStringTableData(table, c - 1, data, len);
	LockStringTables(locked);
	g_botFlagCleared++;
}

// Gloves are a wearable_item entity in the player's m_hMyWearables (the way
// CS:GO glove plugins do it); the arms model is cleared so the gloves replace
// the agent's default ones.
void ApplyGloves(int c, int i)
{
	int old = GetEntPropEnt(c, Prop_Send, "m_hMyWearables");
	if (old > MaxClients && IsValidEdict(old))
		AcceptEntityInput(old, "KillHierarchy");
	if (g_glDef[i] == 0) return;
	SetEntPropString(c, Prop_Send, "m_szArmsModel", "");
	int ent = CreateEntityByName("wearable_item");
	if (ent == -1) return;
	SetEntProp(ent, Prop_Send, "m_iItemIDLow", -1);
	SetEntProp(ent, Prop_Send, "m_iItemDefinitionIndex", g_glDef[i]);
	SetEntProp(ent, Prop_Send, "m_nFallbackPaintKit", g_glPaint[i]);
	SetEntProp(ent, Prop_Send, "m_nFallbackSeed", g_glSeed[i]);
	SetEntPropFloat(ent, Prop_Send, "m_flFallbackWear", g_glWear[i]);
	if (g_pAccount[i] != 0)
		SetEntProp(ent, Prop_Send, "m_iAccountID", g_pAccount[i]);
	SetEntPropEnt(ent, Prop_Data, "m_hOwnerEntity", c);
	SetEntPropEnt(ent, Prop_Data, "m_hParent", c);
	SetEntPropEnt(ent, Prop_Data, "m_hMoveParent", c);
	SetEntProp(ent, Prop_Send, "m_bInitialized", 1);
	DispatchSpawn(ent);
	SetEntPropEnt(c, Prop_Send, "m_hMyWearables", ent);
	SetEntProp(c, Prop_Send, "m_nBody", 1);
	g_glovesGiven++;
}

void ClearBotFlags()
{
	for (int i = 0; i < g_numPlayers; i++)
		if (g_pClient[i] != 0 && IsClientInGame(g_pClient[i]))
			ClearBotFlag(g_pClient[i], g_pAccount[i]);
}

public Action Timer_Setup(Handle t, any gen)
{
	if (!g_loaded || g_playing || gen != g_roundGen) return Plugin_Stop;

	g_bin.Seek(HEADER_CELLS * 4, SEEK_SET);
	ReadFrame();

	CS_SetTeamScore(CS_TEAM_T, g_scoreT);
	SetTeamScore(CS_TEAM_T, g_scoreT);
	CS_SetTeamScore(CS_TEAM_CT, g_scoreCT);
	SetTeamScore(CS_TEAM_CT, g_scoreCT);
	GameRules_SetProp("m_iRoundTime", g_roundTime);
	// HUD "round N/M": rounds already played = score sum
	ServerCommand("mp_maxrounds %d", g_maxRounds);
	GameRules_SetProp("m_totalRoundsPlayed", g_scoreT + g_scoreCT);
	GameRules_SetPropFloat("m_fRoundStartTime", GetGameTime() - g_roundElapsed);

	for (int i = 0; i < g_numPlayers; i++)
	{
		int c = g_pClient[i];
		if (c == 0 || !IsClientInGame(c)) continue;
		if (!IsPlayerAlive(c)) CS_RespawnPlayer(c);
		StripWeapons(c);
		ApplyState(i, true);
		ApplyGloves(c, i);
	}
	// Players already dead at frame 0 (killed before the lead-in) die now,
	// silently, long before recording starts.
	for (int i = 0; i < g_numPlayers; i++)
	{
		int c = g_pClient[i];
		if (c != 0 && IsClientInGame(c) && IsPlayerAlive(c) && !(g_cur[i * CELLS + C_FLAGS] & F_ALIVE))
			Slay(c);
	}

	ClearBotFlags();
	g_restartAt = -1.0;
	g_bin.Seek(HEADER_CELLS * 4, SEEK_SET);
	g_frame = 0;
	g_frameServerTick0 = GetGameTickCount();
	g_playing = true;
	PrintToServer("[csreplay] playing %s (record from frame %d)", g_clipId, g_recordFrame);
	return Plugin_Stop;
}

// ============================================================================
// Playback
// ============================================================================
void ReadFrame()
{
	int n = g_numPlayers * CELLS;
	if (g_bin.Read(g_cur, n, 4) != n)
		LogError("%s: short read at frame %d", g_clipId, g_frame);
}

public void OnGameFrame()
{
	if (!g_playing) return;

	if (g_frame >= g_numFrames)
	{
		StopClip("ok");
		return;
	}
	// CS:GO sometimes schedules its own restart ("game commencing") shortly
	// after the bots join. Cancelling it leaves guns unable to fire, so let it
	// happen and play the clip again from frame 0 after the new round. The
	// recording starts much later (lead-in), so it is never affected.
	if (g_restartPropOk && GameRules_GetPropFloat("m_flRestartRoundTime") > 0.0
		&& g_recordServerTick < 0 && g_replays < 3)
	{
		float at = GameRules_GetPropFloat("m_flRestartRoundTime");
		Dbg("game_restart\tframe %d\tat %.1f (now %.1f)\tplaying again after it", g_frame, at, GetGameTime());
		g_replays++;
		g_playing = false;
		g_restartAt = at;
		ResetCounters();
		return;
	}
	if (g_frame == 0)
		g_frameServerTick0 = GetGameTickCount();
	else
		MeasureError();   // g_cur still holds the previous frame

	ReadFrame();

	if (g_frame == g_recordFrame)
	{
		ClearBotFlags();   // the demo starts with a full string table snapshot
		ServerCommand("tv_record \"%s\"", g_clipId);
		g_recordServerTick = GetGameTickCount();
	}

	if (g_frame % 8 == 0)
	{
		int top = GetEntityCount();
		if (top > g_maxEntIndex) g_maxEntIndex = top;
		Dbg("frame\t%d\tentities %d", g_frame, top);
	}
	ProcessKills();
	ProcessGrenades();
	for (int i = 0; i < g_numPlayers; i++)
		ApplyState(i, false);
	if (g_frame % GEOM_EVERY == 0)
		CheckGeometry();

	g_frame++;
}

// How far the bots ended the previous tick from where the data put them.
void MeasureError()
{
	for (int i = 0; i < g_numPlayers; i++)
	{
		int c = g_pClient[i];
		int base = i * CELLS;
		if (c == 0 || !IsClientInGame(c) || !IsPlayerAlive(c) || !(g_cur[base + C_FLAGS] & F_ALIVE))
			continue;
		float o[3], ang[3], d[3];
		GetClientAbsOrigin(c, o);
		// the networked eye angles are what SourceTV records
		ang[0] = GetEntPropFloat(c, Prop_Send, "m_angEyeAngles[0]");
		ang[1] = GetEntPropFloat(c, Prop_Send, "m_angEyeAngles[1]");
		if (i == 0 && g_frame % 64 == 1)
		{
			float ea[3];
			GetClientEyeAngles(c, ea);
			Dbg("angles\tframe %d\t%s\tdata %.2f %.2f\tnetprop %.2f %.2f\teye %.2f %.2f",
				g_frame - 1, g_pName[i], view_as<float>(g_cur[base + C_PITCH]), view_as<float>(g_cur[base + C_YAW]),
				ang[0], ang[1], ea[0], ea[1]);
		}
		d[0] = o[0] - view_as<float>(g_cur[base + C_X]);
		d[1] = o[1] - view_as<float>(g_cur[base + C_Y]);
		d[2] = o[2] - view_as<float>(g_cur[base + C_Z]);
		float pe = SquareRoot(d[0] * d[0] + d[1] * d[1] + d[2] * d[2]);
		float ye = FloatAbs(ang[1] - view_as<float>(g_cur[base + C_YAW]));
		while (ye > 180.0) ye = FloatAbs(ye - 360.0);
		if (pe > g_maxPosErr) { g_maxPosErr = pe; g_maxPosErrFrame = g_frame - 1; g_maxPosErrPlayer = i; }
		if (ye > g_maxYawErr) { g_maxYawErr = ye; g_maxYawErrFrame = g_frame - 1; g_maxYawErrPlayer = i; }
		if ((pe > 32.0 || ye > 30.0))
			Dbg("error\tframe %d\t%s\tpos_err %.1f\tyaw_err %.1f\tbot (%.0f %.0f %.0f) data (%.0f %.0f %.0f)",
				g_frame - 1, g_pName[i], pe, ye, o[0], o[1], o[2],
				view_as<float>(g_cur[base + C_X]), view_as<float>(g_cur[base + C_Y]), view_as<float>(g_cur[base + C_Z]));
		g_sumPosErr += pe;
		g_sumYawErr += ye;
		g_errSamples++;
	}
}

// Debug log line, flushed right away so a server crash still leaves a trace.
void Dbg(const char[] fmt, any ...)
{
	if (g_dbg == null) return;
	char line[512];
	VFormat(line, sizeof(line), fmt, 2);
	g_dbg.WriteLine("%s", line);
	g_dbg.Flush();
}

public void Event_DebugEvent(Event e, const char[] name, bool dontBroadcast)
{
	if (g_playing) Dbg("event\tframe %d\t%s", g_frame, name);
}

public void OnEntityDestroyed(int entity)
{
	if (!g_playing || entity <= MaxClients || !IsValidEdict(entity)) return;
	char cls[64];
	GetEdictClassname(entity, cls, sizeof(cls));
	if (StrContains(cls, "_projectile") != -1 || StrEqual(cls, "inferno"))
		Dbg("destroyed\tframe %d\t%s %d", g_frame, cls, entity);
}

public void Event_WeaponFire(Event e, const char[] name, bool dontBroadcast)
{
	if (g_playing) g_shotsFired++;
}

public void Event_NadeDetonate(Event e, const char[] name, bool dontBroadcast)
{
	if (!g_playing) return;
	g_nadesDetonated++;
	Dbg("detonate\tframe %d\t%s\t%.0f %.0f %.0f", g_frame, name,
			e.GetFloat("x"), e.GetFloat("y"), e.GetFloat("z"));
}

void ApplyState(int i, bool setup)
{
	int c = g_pClient[i];
	if (c == 0 || !IsClientInGame(c)) return;
	int base = i * CELLS;
	int flags = g_cur[base + C_FLAGS];

	if (!(flags & F_ALIVE))
	{
		// Dead in the data but alive here and not killed by a forced kill
		// this frame: world/bomb death or a kill we couldn't map.
		if (!setup && IsPlayerAlive(c) && !KillPending(i))
		{
			g_unexpectedDeaths++;
			Slay(c);
		}
		return;
	}
	if (!IsPlayerAlive(c))
	{
		if (!setup) return;   // never resurrect mid-clip
		CS_RespawnPlayer(c);
	}

	float origin[3], angles[3], vel[3];
	origin[0] = view_as<float>(g_cur[base + C_X]);
	origin[1] = view_as<float>(g_cur[base + C_Y]);
	origin[2] = view_as<float>(g_cur[base + C_Z]);
	angles[0] = view_as<float>(g_cur[base + C_PITCH]);
	angles[1] = view_as<float>(g_cur[base + C_YAW]);
	angles[2] = 0.0;
	vel[0] = view_as<float>(g_cur[base + C_VX]);
	vel[1] = view_as<float>(g_cur[base + C_VY]);
	vel[2] = view_as<float>(g_cur[base + C_VZ]);
	MoveKeepInterp(c, origin, angles, vel);

	int hp = g_cur[base + C_HEALTH];
	SetEntityHealth(c, hp > 0 ? hp : 1);
	SetEntProp(c, Prop_Send, "m_ArmorValue", g_cur[base + C_ARMOR]);
	SetEntProp(c, Prop_Send, "m_iAccount", g_cur[base + C_MONEY]);
	SetEntProp(c, Prop_Send, "m_bHasHelmet", (flags & F_HELMET) ? 1 : 0);
	SetEntProp(c, Prop_Send, "m_bHasDefuser", (flags & F_DEFUSER) ? 1 : 0);
	SetEntPropFloat(c, Prop_Send, "m_flDuckAmount", view_as<float>(g_cur[base + C_DUCK]));

	int w = EnsureWeapon(c, g_cur[base + C_WEAPON]);
	if (w > 0)
	{
		int ammo = g_cur[base + C_AMMO];
		if (HasEntProp(w, Prop_Send, "m_iClip1"))
		{
			if ((flags & F_FIRE) && ammo < 1) ammo = 1;
			if (ammo >= 0) SetEntProp(w, Prop_Send, "m_iClip1", ammo);
		}
		ApplyScope(c, w, flags, g_cur[base + C_ZOOM]);
		if ((flags & F_FIRE) && !IsGrenadeOrC4(w))
			g_shotsExpected++;
		if (flags & F_FIRE)
		{
			float now = GetGameTime();
			SetEntPropFloat(w, Prop_Send, "m_flNextPrimaryAttack", now - 0.01);
			SetEntPropFloat(c, Prop_Send, "m_flNextAttack", now - 0.01);
		}
	}
}

void ApplyScope(int c, int w, int flags, int zoom)
{
	bool scoped = (flags & F_SCOPED) != 0;
	SetEntProp(c, Prop_Send, "m_bIsScoped", scoped ? 1 : 0);
	if (HasEntProp(w, Prop_Send, "m_zoomLevel"))
		SetEntProp(w, Prop_Send, "m_zoomLevel", scoped ? zoom : 0);
	int fov = 0;   // 0 = default FOV
	if (scoped)
	{
		int def = GetEntProp(w, Prop_Send, "m_iItemDefinitionIndex");
		switch (def)
		{
			case 9:          fov = (zoom >= 2) ? 10 : 40;   // awp
			case 40, 11, 38: fov = (zoom >= 2) ? 15 : 40;   // ssg08, g3sg1, scar20
			case 8, 39:      fov = 45;                      // aug, sg556
			default:         fov = 40;
		}
	}
	SetEntProp(c, Prop_Send, "m_iFOV", fov);
}

// Returns the active weapon entity after making sure it matches the data.
int EnsureWeapon(int c, int widx)
{
	int active = GetEntPropEnt(c, Prop_Send, "m_hActiveWeapon");
	if (widx < 0 || widx >= g_numWeapons) return active;
	int def = g_wDef[widx];
	if (active > 0 && GetEntProp(active, Prop_Send, "m_iItemDefinitionIndex") == def)
		return active;

	int w = FindWeaponByDef(c, def);
	if (w == -1)
	{
		// CS:GO holds one gun per slot: drop (delete) whatever sits in the
		// slot first, otherwise the new weapon lands on the floor and we
		// would create one more every frame until the edicts run out.
		int slot = SlotForDef(def);
		if (slot != 3)
		{
			int old = GetPlayerWeaponSlot(c, slot);
			if (old > 0 && IsValidEdict(old))
			{
				RemovePlayerItem(c, old);
				AcceptEntityInput(old, "Kill");
			}
		}
		w = GivePlayerItem(c, g_wClass[widx]);
		if (w == -1)
			return active;
		// a custom knife may come out as the default one: make sure the item
		// definition is the one we asked for, or we'd give it again every frame
		if (GetEntProp(w, Prop_Send, "m_iItemDefinitionIndex") != def)
		{
			SetEntProp(w, Prop_Send, "m_iItemDefinitionIndex", def);
			g_knifeDefFixed++;
		}
		ApplySkin(c, w, def);
		// custom knives (weapon_knife_butterfly...) are created but not picked up
		if (GetEntPropEnt(w, Prop_Send, "m_hOwnerEntity") != c)
			EquipPlayerWeapon(c, w);
		if (GetEntPropEnt(w, Prop_Send, "m_hOwnerEntity") != c)
		{
			if (!g_giveFailLogged[widx])
			{
				g_giveFailLogged[widx] = true;
				Dbg("give failed: %s (def %d) for client %d", g_wClass[widx], def, c);
			}
			AcceptEntityInput(w, "Kill");
			g_giveFailures++;
			return active;
		}
	}
	if (g_hWeaponSwitch != null)
		SDKCall(g_hWeaponSwitch, c, w, 0);
	else
		FakeClientCommandEx(c, "use %s", g_wClass[widx]);
	return w;
}

// The original player's skin on a weapon we just gave (fallback paint kit:
// the way CS:GO shows a skin on an item that has no inventory item id).
void ApplySkin(int c, int w, int def)
{
	int i = g_clientIdx[c];
	if (i < 0) return;
	for (int k = 0; k < g_skCount[i]; k++)
	{
		if (g_skDef[i][k] != def) continue;
		SetEntProp(w, Prop_Send, "m_iItemIDHigh", -1);
		SetEntProp(w, Prop_Send, "m_iItemIDLow", -1);
		if (def >= 500 && def < 600)
			SetEntProp(w, Prop_Send, "m_iEntityQuality", 3);   // ★ knife
		// the client only builds the skin material for an initialized econ item
		SetEntProp(w, Prop_Send, "m_bInitialized", 1);
		SetEntProp(w, Prop_Send, "m_nFallbackPaintKit", g_skPaint[i][k]);
		SetEntProp(w, Prop_Send, "m_nFallbackSeed", g_skSeed[i][k]);
		SetEntPropFloat(w, Prop_Send, "m_flFallbackWear", g_skWear[i][k]);
		if (g_pAccount[i] != 0)
		{
			SetEntProp(w, Prop_Send, "m_iAccountID", g_pAccount[i]);
			if (HasEntProp(w, Prop_Send, "m_OriginalOwnerXuidLow"))
			{
				SetEntProp(w, Prop_Send, "m_OriginalOwnerXuidLow", g_pAccount[i]);
				SetEntProp(w, Prop_Send, "m_OriginalOwnerXuidHigh", 0x01100001);
			}
		}
		return;
	}
}

// Inventory slot of a weapon definition index (0 primary, 1 pistol, 2 knife, 3 grenade, 4 c4).
int SlotForDef(int def)
{
	switch (def)
	{
		case 1, 2, 3, 4, 30, 32, 36, 61, 63, 64: return 1;
		case 43, 44, 45, 46, 47, 48: return 3;
		case 49: return 4;
	}
	if (def == 31 || def == 41 || def == 42 || def == 59 || def >= 500) return 2;
	return 0;
}

int FindWeaponByDef(int c, int def)
{
	int size = GetEntPropArraySize(c, Prop_Send, "m_hMyWeapons");
	for (int s = 0; s < size; s++)
	{
		int w = GetEntPropEnt(c, Prop_Send, "m_hMyWeapons", s);
		if (w > 0 && IsValidEdict(w) && GetEntProp(w, Prop_Send, "m_iItemDefinitionIndex") == def)
			return w;
	}
	return -1;
}

void StripWeapons(int c)
{
	int size = GetEntPropArraySize(c, Prop_Send, "m_hMyWeapons");
	for (int s = 0; s < size; s++)
	{
		int w = GetEntPropEnt(c, Prop_Send, "m_hMyWeapons", s);
		if (w > 0 && IsValidEdict(w))
		{
			RemovePlayerItem(c, w);
			AcceptEntityInput(w, "Kill");
		}
	}
}

bool IsGrenadeOrC4(int w)
{
	int def = GetEntProp(w, Prop_Send, "m_iItemDefinitionIndex");
	return (def >= 43 && def <= 49);
}

// Usercmd: only view angles and attack/duck/walk buttons; no movement input.
public Action OnPlayerRunCmd(int client, int &buttons, int &impulse, float vel[3], float angles[3],
	int &weapon, int &subtype, int &cmdnum, int &tickcount, int &seed, int mouse[2])
{
	if (!g_playing || client < 1 || client > MaxClients) return Plugin_Continue;
	int i = g_clientIdx[client];
	if (i < 0) return Plugin_Continue;

	int base = i * CELLS;
	int flags = g_cur[base + C_FLAGS];
	g_runCmdCalls++;
	buttons = 0;
	if (flags & F_FIRE)
	{
		int w = GetEntPropEnt(client, Prop_Send, "m_hActiveWeapon");
		if (w > 0 && !IsGrenadeOrC4(w))
			buttons |= IN_ATTACK;
	}
	if (flags & F_DUCKING) buttons |= IN_DUCK;
	if (flags & F_WALKING) buttons |= IN_SPEED;
	vel[0] = 0.0; vel[1] = 0.0; vel[2] = 0.0;
	angles[0] = view_as<float>(g_cur[base + C_PITCH]);
	angles[1] = view_as<float>(g_cur[base + C_YAW]);
	angles[2] = 0.0;
	impulse = 0;
	weapon = 0;
	mouse[0] = 0; mouse[1] = 0;
	return Plugin_Changed;
}

// After movement ran, snap the origin back to the data (no drift).
public void OnPlayerRunCmdPost(int client, int buttons, int impulse, const float vel[3], const float angles[3],
	int weapon, int subtype, int cmdnum, int tickcount, int seed, const int mouse[2])
{
	if (!g_playing || client < 1 || client > MaxClients) return;
	int i = g_clientIdx[client];
	if (i < 0 || !IsPlayerAlive(client)) return;
	int base = i * CELLS;
	if (!(g_cur[base + C_FLAGS] & F_ALIVE)) return;
	float origin[3], v[3];
	origin[0] = view_as<float>(g_cur[base + C_X]);
	origin[1] = view_as<float>(g_cur[base + C_Y]);
	origin[2] = view_as<float>(g_cur[base + C_Z]);
	v[0] = view_as<float>(g_cur[base + C_VX]);
	v[1] = view_as<float>(g_cur[base + C_VY]);
	v[2] = view_as<float>(g_cur[base + C_VZ]);
	MoveKeepInterp(client, origin, NULL_VECTOR, v);

	// keep the bot's internal view angle (used for shots/tracers) on the data
	float ang[3];
	ang[0] = view_as<float>(g_cur[base + C_PITCH]);
	ang[1] = view_as<float>(g_cur[base + C_YAW]);
	ang[2] = 0.0;
	if (HasEntProp(client, Prop_Data, "v_angle"))
		SetEntPropVector(client, Prop_Data, "v_angle", ang);
}

// ============================================================================
// Kills and damage
// ============================================================================
public Action Hook_OnTakeDamage(int victim, int &attacker, int &inflictor, float &damage, int &damagetype)
{
	if (g_loaded && !g_forcing)
		return Plugin_Handled;   // only forced kills hurt; health comes from the data
	return Plugin_Continue;
}

void ProcessKills()
{
	for (int k = 0; k < g_numKills; k++)
	{
		if (g_kFrame[k] != g_frame) continue;
		int vi = g_kVic[k];
		if (vi < 0 || vi >= g_numPlayers) continue;
		int victim = g_pClient[vi];
		if (victim == 0 || !IsClientInGame(victim) || !IsPlayerAlive(victim)) continue;

		int ai = g_kAtt[k];
		int attacker = (ai >= 0 && ai < g_numPlayers) ? g_pClient[ai] : 0;
		if (attacker != 0 && !IsClientInGame(attacker)) attacker = 0;

		strcopy(g_forceWeapon, sizeof(g_forceWeapon), g_kWeapon[k]);
		g_forceHS = g_kHS[k];
		g_forcing = true;

		if (attacker == 0 || attacker == victim)
		{
			ForcePlayerSuicide(victim);   // g_forcing is set, so the damage hook lets it through
		}
		else
		{
			int dmgType = DMG_BULLET;
			if (StrEqual(g_kWeapon[k], "hegrenade")) dmgType = DMG_BLAST;
			else if (StrEqual(g_kWeapon[k], "inferno")) dmgType = DMG_BURN;
			else if (StrContains(g_kWeapon[k], "knife") != -1 || StrContains(g_kWeapon[k], "bayonet") != -1) dmgType = DMG_SLASH;
			int wpn = IsPlayerAlive(attacker) ? GetEntPropEnt(attacker, Prop_Send, "m_hActiveWeapon") : -1;
			SetEntityHealth(victim, 1);
			SetEntProp(victim, Prop_Send, "m_ArmorValue", 0);
			SDKHooks_TakeDamage(victim, attacker, attacker, 500.0, dmgType, wpn);
			if (IsPlayerAlive(victim))
				ForcePlayerSuicide(victim);
		}
		g_forcing = false;
	}
}

// Kill a player outside the kill list (setup, world/bomb deaths): let the
// suicide's damage through the damage hook, leave the killfeed event alone.
void Slay(int c)
{
	g_forceWeapon[0] = '\0';
	g_forcing = true;
	ForcePlayerSuicide(c);
	g_forcing = false;
}

// A forced kill for replay player i is due this frame or within 2 frames:
// CS2 can mark the victim dead a tick before the player_death event.
bool KillPending(int i)
{
	for (int k = 0; k < g_numKills; k++)
		if (g_kVic[k] == i && g_kFrame[k] >= g_frame && g_kFrame[k] <= g_frame + 2)
			return true;
	return false;
}

public Action Event_PlayerDeathPre(Event e, const char[] name, bool dontBroadcast)
{
	if (!g_forcing || g_forceWeapon[0] == '\0') return Plugin_Continue;
	g_killsForced++;
	e.SetString("weapon", g_forceWeapon);
	e.SetBool("headshot", g_forceHS);
	e.SetInt("penetrated", 0);
	return Plugin_Changed;
}

// ============================================================================
// Grenades: spawned at the original throw point with the original velocity
// ============================================================================
void ProcessGrenades()
{
	for (int g = 0; g < g_numNades; g++)
	{
		if (g_gDetFrame[g] == g_frame && StrEqual(g_gClass[g], "smokegrenade_projectile"))
			ForceSmoke(g);
		if (g_gFrame[g] != g_frame) continue;
		char skip[256];
		g_cvSkipNades.GetString(skip, sizeof(skip));
		if (skip[0] != '\0' && StrContains(skip, g_gClass[g]) != -1)
			continue;
		int ent = CreateEntityByName(g_gClass[g]);
		if (ent == -1)
		{
			LogError("cannot create %s", g_gClass[g]);
			continue;
		}
		int ti = g_gThrower[g];
		int thrower = (ti >= 0 && ti < g_numPlayers) ? g_pClient[ti] : 0;
		if (thrower != 0 && IsClientInGame(thrower))
		{
			SetEntPropEnt(ent, Prop_Send, "m_hOwnerEntity", thrower);
			SetEntPropEnt(ent, Prop_Send, "m_hThrower", thrower);
			SetEntProp(ent, Prop_Send, "m_iTeamNum", GetClientTeam(thrower));
		}
		if (g_gInc[g] && HasEntProp(ent, Prop_Send, "m_bIsIncGrenade"))
			SetEntProp(ent, Prop_Send, "m_bIsIncGrenade", 1);
		DispatchSpawn(ent);
		g_nadesSpawned++;
		Dbg("spawn\tframe %d\t%s%s\tthrower %d\t%.0f %.0f %.0f", g_frame, g_gClass[g],
				g_gInc[g] ? " (inc)" : "", ti, g_gOrigin[g][0], g_gOrigin[g][1], g_gOrigin[g][2]);
		SetGrenadeModel(ent, g_gClass[g], g_gInc[g]);
		TeleportEntity(ent, g_gOrigin[g], NULL_VECTOR, g_gVel[g]);
		AcceptEntityInput(ent, "InitializeSpawnFromWorld");
		g_gEntRef[g] = EntIndexToEntRef(ent);
	}
}

// CS:GO smokes spawned from a plugin never go off on their own, so at the CS2
// detonation tick: stop the projectile where the CS2 smoke went off and turn
// the smoke effect on (the client draws it from m_bDidSmokeEffect).
void ForceSmoke(int g)
{
	int ent = EntRefToEntIndex(g_gEntRef[g]);
	if (ent == INVALID_ENT_REFERENCE || !IsValidEntity(ent)) return;
	if (GetEntProp(ent, Prop_Send, "m_bDidSmokeEffect")) return;
	float zero[3];
	SetEntityMoveType(ent, MOVETYPE_NONE);
	TeleportEntity(ent, g_gDet[g], NULL_VECTOR, zero);
	SetEntProp(ent, Prop_Send, "m_bDidSmokeEffect", 1);
	SetEntProp(ent, Prop_Send, "m_nSmokeEffectTickBegin", GetGameTickCount());
	EmitGameSoundToAll("BaseSmokeEffect.Sound", ent);
	g_nadesDetonated++;
	Dbg("forced_smoke\tframe %d\t%.0f %.0f %.0f", g_frame, g_gDet[g][0], g_gDet[g][1], g_gDet[g][2]);
	CreateTimer(20.0, Timer_KillEnt, EntIndexToEntRef(ent), TIMER_FLAG_NO_MAPCHANGE);
}

public Action Timer_KillEnt(Handle t, any ref)
{
	int ent = EntRefToEntIndex(ref);
	if (ent != INVALID_ENT_REFERENCE && IsValidEntity(ent))
		AcceptEntityInput(ent, "Kill");
	return Plugin_Stop;
}

void SetGrenadeModel(int ent, const char[] cls, bool inc)
{
	if (StrEqual(cls, "smokegrenade_projectile"))      SetEntityModel(ent, "models/weapons/w_eq_smokegrenade_thrown.mdl");
	else if (StrEqual(cls, "flashbang_projectile"))    SetEntityModel(ent, "models/weapons/w_eq_flashbang_dropped.mdl");
	else if (StrEqual(cls, "hegrenade_projectile"))    SetEntityModel(ent, "models/weapons/w_eq_fraggrenade_dropped.mdl");
	else if (StrEqual(cls, "decoy_projectile"))        SetEntityModel(ent, "models/weapons/w_eq_decoy_dropped.mdl");
	else if (StrEqual(cls, "molotov_projectile"))
		SetEntityModel(ent, inc ? "models/weapons/w_eq_incendiarygrenade_dropped.mdl" : "models/weapons/w_eq_molotov_dropped.mdl");
}

// ============================================================================
// Geometry: positions that are inside CS:GO walls or floating in the air
// ============================================================================
// Only the map itself (world brushes + static props) counts as "wall":
// dropped weapons, grenades, doors and ragdolls are ignored.
public bool TraceFilter_World(int entity, int mask)
{
	return entity == 0;
}

void CheckGeometry()
{
	if (g_geom == null) return;
	for (int i = 0; i < g_numPlayers; i++)
	{
		int base = i * CELLS;
		int flags = g_cur[base + C_FLAGS];
		if (!(flags & F_ALIVE)) continue;

		float o[3];
		o[0] = view_as<float>(g_cur[base + C_X]);
		o[1] = view_as<float>(g_cur[base + C_Y]);
		o[2] = view_as<float>(g_cur[base + C_Z]);
		float top = (flags & F_DUCKING) ? 52.0 : 70.0;
		float mins[3] = {-15.0, -15.0, 2.0};
		float maxs[3];
		maxs[0] = 15.0; maxs[1] = 15.0; maxs[2] = top;

		TR_TraceHullFilter(o, o, mins, maxs, MASK_PLAYERSOLID, TraceFilter_World);
		if (TR_StartSolid())
		{
			// Lifting by up to a step and a bit clears it: the CS:GO floor is
			// higher here (feet sink into the floor). Otherwise: inside a wall.
			int lift = 0;
			for (int h = 2; h <= 24; h += 2)
			{
				float up[3];
				up[0] = o[0]; up[1] = o[1]; up[2] = o[2] + float(h);
				TR_TraceHullFilter(up, up, mins, maxs, MASK_PLAYERSOLID, TraceFilter_World);
				if (!TR_StartSolid()) { lift = h; break; }
			}
			LogGeom(i, 0, lift > 0 ? "below_floor" : "inside_wall", o, lift);
		}
		else if (!(flags & F_AIRBORNE))
		{
			float a[3], b[3];
			a[0] = o[0]; a[1] = o[1]; a[2] = o[2] + 4.0;
			b[0] = o[0]; b[1] = o[1]; b[2] = o[2] - 16.0;
			float fmins[3] = {-16.0, -16.0, 0.0};
			float fmaxs[3] = {16.0, 16.0, 2.0};
			TR_TraceHullFilter(a, b, fmins, fmaxs, MASK_PLAYERSOLID, TraceFilter_World);
			if (!TR_DidHit())
				LogGeom(i, 1, "in_air", o, 0);
		}
	}
}

void LogGeom(int i, int kind, const char[] what, const float o[3], int lift)
{
	g_lastGeomFrame[i][kind] = g_frame;
	g_geomCount++;
	g_geom.WriteLine("%d\t%d\t%s\t%s\t%.1f\t%.1f\t%.1f\t%d", g_frame, g_firstTick + g_frame, g_pName[i], what, o[0], o[1], o[2], lift);
}

// ============================================================================
// Finish
// ============================================================================
void StopClip(const char[] status)
{
	if (!g_loaded) return;
	bool wasPlaying = g_playing;
	g_playing = false;
	if (g_recordServerTick >= 0)
		ServerCommand("tv_stoprecord");
	if (wasPlaying || g_recordServerTick >= 0)
		WriteResult(g_clipId, status);
	UnloadClip();
	if (StrEqual(status, "ok"))
		CreateTimer(3.0, Timer_Next, _, TIMER_FLAG_NO_MAPCHANGE);
}

public Action Timer_Next(Handle t)
{
	StartNext();
	return Plugin_Stop;
}

void WriteResult(const char[] id, const char[] status)
{
	char path[PLATFORM_MAX_PATH];
	BuildPath(Path_SM, path, sizeof(path), "data/csreplay/%s.result.txt", id);
	File f = OpenFile(path, "w");
	if (f == null) return;
	f.WriteLine("status\t%s", status);
	f.WriteLine("frames\t%d", g_numFrames);
	f.WriteLine("frames_played\t%d", g_frame);
	f.WriteLine("first_tick\t%d", g_firstTick);
	f.WriteLine("record_frame\t%d", g_recordFrame);
	f.WriteLine("frame0_server_tick\t%d", g_frameServerTick0);
	f.WriteLine("record_server_tick\t%d", g_recordServerTick);
	f.WriteLine("geometry_reports\t%d", g_geomCount);
	f.WriteLine("unexpected_deaths\t%d", g_unexpectedDeaths);
	f.WriteLine("kills_expected\t%d", g_killsExpected);
	f.WriteLine("kills_forced\t%d", g_killsForced);
	f.WriteLine("awards_forwarded\t%d", g_awardsForwarded);
	f.WriteLine("interp_kept\t%d", g_interpKept);
	f.WriteLine("grenades_spawned\t%d", g_nadesSpawned);
	f.WriteLine("grenades_detonated\t%d", g_nadesDetonated);
	f.WriteLine("runcmd_calls\t%d", g_runCmdCalls);
	f.WriteLine("bot_flags_cleared\t%d", g_botFlagCleared);
	// entity index of each replay player: the demo keeps them, and the
	// renderer points the GOTV camera at the POV player with spec_player <index>
	for (int i = 0; i < g_numPlayers; i++)
	{
		f.WriteLine("player_%d_name\t%s", i, g_pName[i]);
		f.WriteLine("player_%d_client\t%d", i, g_pClient[i]);
	}
	f.WriteLine("weapon_give_failures\t%d", g_giveFailures);
	f.WriteLine("knife_def_fixed\t%d", g_knifeDefFixed);
	f.WriteLine("gloves_given\t%d", g_glovesGiven);
	f.WriteLine("round_ends_blocked\t%d", g_roundEndsBlocked);
	f.WriteLine("playback_restarts\t%d", g_replays);
	f.WriteLine("round_restarts_during_play\t%d", g_roundRestarts);
	f.WriteLine("max_entity_index\t%d", g_maxEntIndex);
	f.WriteLine("shots_expected\t%d", g_shotsExpected);
	f.WriteLine("shots_fired\t%d", g_shotsFired);
	f.WriteLine("max_pos_error_units\t%.2f", g_maxPosErr);
	f.WriteLine("max_pos_error_at\tframe %d %s", g_maxPosErrFrame, g_maxPosErrPlayer >= 0 ? g_pName[g_maxPosErrPlayer] : "-");
	f.WriteLine("max_yaw_error_at\tframe %d %s", g_maxYawErrFrame, g_maxYawErrPlayer >= 0 ? g_pName[g_maxYawErrPlayer] : "-");
	f.WriteLine("mean_pos_error_units\t%.3f", g_errSamples > 0 ? g_sumPosErr / g_errSamples : 0.0);
	f.WriteLine("max_yaw_error_deg\t%.2f", g_maxYawErr);
	f.WriteLine("mean_yaw_error_deg\t%.3f", g_errSamples > 0 ? g_sumYawErr / g_errSamples : 0.0);
	delete f;
	PrintToServer("[csreplay] %s finished: %s (%d geometry reports)", id, status, g_geomCount);
}

// ============================================================================
// POV player's chat lines into the GOTV demo
public Action Hook_TextMsg(UserMsg msgId, Protobuf msg, const int[] players, int playersNum, bool reliable, bool init)
{
	if (!g_playing || g_pov < 0 || playersNum != 1)
		return Plugin_Continue;
	int c = players[0];
	if (c < 1 || c > MaxClients || g_clientIdx[c] != g_pov)
		return Plugin_Continue;
	int dst = msg.ReadInt("msg_dst");
	if (dst != 3)   // HUD_PRINTTALK: the chat area
		return Plugin_Continue;
	char first[96];
	msg.ReadString("params", first, sizeof(first), 0);
	if (StrContains(first, "Cash_Award", false) == -1)
		return Plugin_Continue;
	DataPack dp = new DataPack();
	dp.WriteCell(dst);
	int n = msg.GetRepeatedFieldCount("params");
	dp.WriteCell(n);
	char s[256];
	for (int i = 0; i < n; i++)
	{
		msg.ReadString("params", s, sizeof(s), i);
		dp.WriteString(s);
	}
	RequestFrame(Frame_ForwardTextMsg, dp);   // no new message inside a message hook
	return Plugin_Continue;
}

public void Frame_ForwardTextMsg(DataPack dp)
{
	dp.Reset();
	int dst = dp.ReadCell();
	int n = dp.ReadCell();
	int clients[MAXPLAYERS];
	int num = 0;
	for (int i = 1; i <= MaxClients; i++)
		if (IsClientInGame(i) && IsClientSourceTV(i))
			clients[num++] = i;
	if (num == 0)
	{
		delete dp;
		return;
	}
	Protobuf pb = view_as<Protobuf>(StartMessage("TextMsg", clients, num, USERMSG_RELIABLE));
	pb.SetInt("msg_dst", dst);
	char s[256];
	for (int i = 0; i < n; i++)
	{
		dp.ReadString(s, sizeof(s));
		pb.AddString("params", s);
	}
	EndMessage();
	delete dp;
	g_awardsForwarded++;
}

// ============================================================================
// Moving a player with TeleportEntity bumps its interpolation frame (and may set
// EF_NOINTERP), which tells every client - and the GOTV demo - to snap the model
// to the new spot instead of interpolating. Done every tick, models and the POV
// camera move in 64 Hz steps. These moves are continuous: keep interpolation.
#define EF_NOINTERP 8
void MoveKeepInterp(int ent, const float origin[3], const float angles[3], const float vel[3])
{
	static int hasFrame = -1;
	if (hasFrame == -1)
		hasFrame = HasEntProp(ent, Prop_Data, "m_ubInterpolationFrame") ? 1 : 0;
	int frame = hasFrame ? GetEntProp(ent, Prop_Data, "m_ubInterpolationFrame") : 0;
	int effects = GetEntProp(ent, Prop_Send, "m_fEffects");
	TeleportEntity(ent, origin, angles, vel);
	bool changed = false;
	if (hasFrame && GetEntProp(ent, Prop_Data, "m_ubInterpolationFrame") != frame)
	{
		SetEntProp(ent, Prop_Data, "m_ubInterpolationFrame", frame);
		changed = true;
	}
	int now = GetEntProp(ent, Prop_Send, "m_fEffects");
	if ((now & EF_NOINTERP) && !(effects & EF_NOINTERP))
	{
		SetEntProp(ent, Prop_Send, "m_fEffects", now & ~EF_NOINTERP);
		changed = true;
	}
	if (changed)
		g_interpKept++;
}
