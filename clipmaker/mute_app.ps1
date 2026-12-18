# Mutes every Windows audio session of one process (per-app mute in the
# volume mixer) for as long as that process runs. The game still mixes its
# sound internally, so HLAE's WAV recording keeps the audio; only the
# speakers stay silent. Used by clipmaker\render.py while CS:GO renders.
param([int]$ProcessId, [int]$Seconds = 7200, [string]$LogFile = "", [switch]$Unmute)

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

[ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")] class MMDeviceEnumeratorCo {}

[Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDeviceEnumerator {
    int EnumAudioEndpoints(int dataFlow, int stateMask, out IMMDeviceCollection devices);
    int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice device);
}
[Guid("0BD7A1BE-7A1A-44DB-8397-CC5392387B5E"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDeviceCollection {
    int GetCount(out int count);
    int Item(int index, out IMMDevice device);
}
[Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDevice {
    int Activate(ref Guid iid, int clsCtx, IntPtr activationParams, [MarshalAs(UnmanagedType.IUnknown)] out object iface);
}
[Guid("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioSessionManager2 {
    int GetAudioSessionControl(IntPtr a, int b, out IntPtr c);
    int GetSimpleAudioVolume(IntPtr a, int b, out IntPtr c);
    int GetSessionEnumerator(out IAudioSessionEnumerator sessions);
}
[Guid("E2F5BB11-0570-40CA-ACDD-3AA01277DEE8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioSessionEnumerator {
    int GetCount(out int count);
    int GetSession(int index, out IAudioSessionControl2 session);
}
[Guid("bfb7ff88-7239-4fc9-8fa2-07c950be9c6d"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioSessionControl2 {
    int GetState(out int s); int GetDisplayName(out IntPtr p); int SetDisplayName(IntPtr a, IntPtr b);
    int GetIconPath(out IntPtr p); int SetIconPath(IntPtr a, IntPtr b); int GetGroupingParam(out Guid g);
    int SetGroupingParam(IntPtr a, IntPtr b); int RegisterAudioSessionNotification(IntPtr a);
    int UnregisterAudioSessionNotification(IntPtr a);
    int GetSessionIdentifier(out IntPtr p); int GetSessionInstanceIdentifier(out IntPtr p);
    int GetProcessId(out int pid);
}
[Guid("87CE5498-68D6-44E5-9215-6DA47EF883D8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface ISimpleAudioVolume {
    int SetMasterVolume(float level, ref Guid ctx); int GetMasterVolume(out float level);
    int SetMute(bool mute, ref Guid ctx); int GetMute(out bool mute);
}

public static class AppMute {
    // Mutes sessions of pid on every active render device; returns how many were muted now.
    public static int Mute(int pid, bool mute) {
        int n = 0;
        var en = (IMMDeviceEnumerator)new MMDeviceEnumeratorCo();
        IMMDeviceCollection col; en.EnumAudioEndpoints(0, 1, out col);
        int count; col.GetCount(out count);
        Guid iidMgr = typeof(IAudioSessionManager2).GUID;
        for (int d = 0; d < count; d++) {
            IMMDevice dev; col.Item(d, out dev);
            object o; if (dev.Activate(ref iidMgr, 23, IntPtr.Zero, out o) != 0) continue;
            var mgr = (IAudioSessionManager2)o;
            IAudioSessionEnumerator se; if (mgr.GetSessionEnumerator(out se) != 0) continue;
            int sc; se.GetCount(out sc);
            for (int i = 0; i < sc; i++) {
                IAudioSessionControl2 s; se.GetSession(i, out s);
                int p; s.GetProcessId(out p);
                if (p != pid) continue;
                var vol = (ISimpleAudioVolume)s;
                bool m; vol.GetMute(out m);
                if (m != mute) { Guid g = Guid.Empty; vol.SetMute(mute, ref g); n++; }
            }
        }
        return n;
    }
}
'@

# -Unmute: one shot, give the app its sound back. Windows remembers per-app
# mute, so this runs before the game quits or the user's CS:GO stays silent.
if ($Unmute) {
    $n = [AppMute]::Mute($ProcessId, $false)
    if ($LogFile) { Add-Content -Path $LogFile -Value "$(Get-Date -Format o) unmuted $n session(s)" }
    exit 0
}

$end = (Get-Date).AddSeconds($Seconds)
while ((Get-Date) -lt $end) {
    if (-not (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue)) { break }
    try {
        $n = [AppMute]::Mute($ProcessId, $true)
        if ($n -gt 0 -and $LogFile) { Add-Content -Path $LogFile -Value "$(Get-Date -Format o) muted $n session(s)" }
    } catch { if ($LogFile) { Add-Content -Path $LogFile -Value "error: $_" } }
    Start-Sleep -Milliseconds 200
}
