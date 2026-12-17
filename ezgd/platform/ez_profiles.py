"""Reviewed settings for the EZ launcher. A profile cannot supply commands or paths."""

# These are the Steam ID cases from the pinned GE launcher. Its original checks
# use SteamGameId, which is deliberately absent for many direct launches.
DIRECT = {
    "wow64": ("747920", "4005300", "518920", "457420"),
    "startup": ("1361210",),
    "modes16": ("39540",),
    "modes32": ("524220", "814380", "374320", "357190", "730830", "229480"),
    "padid": ("939960", "250900", "297860", "331600"),
    "video": ("283640", "455490", "787810", "1199570", "1491460", "1588990", "1895130"),
}

OPTIONS = {
    "wow64": {"PROTON_USE_WOW64": "1"},
    "startup": {"WINE_IGNORE_STARTUP_SHOW_WINDOW": "1"},
    "modes16": {"PROTON_LIMIT_RESOLUTIONS": "16"},
    "modes32": {"PROTON_LIMIT_RESOLUTIONS": "32"},
    "padid": {"PROTON_SPOOF_STEAMINPUT_VIDPID": "1"},
    "video": {"PROTON_MEDIACONV_NO_VIDEO": "1"},
    "media": {"GST_REGISTRY_FORK": "no"},
    "dxvk": {"DXVK_SHADER_CACHE": "0"},
    "vkd3d": {"VKD3D_SHADER_CACHE_PATH": "0"},
    "sdr": {"DXVK_HDR": "0", "PROTON_ENABLE_HDR": "0"},
    "heap": {"PROTON_HEAP_DELAY_FREE": "1"},
    "zero": {"PROTON_HEAP_ZERO_MEMORY": "1"},
    "large": {"PROTON_FORCE_LARGE_ADDRESS_AWARE": "1"},
    "ntsync": {"PROTON_NO_NTSYNC": "1"},
    "server": {"PROTON_NO_NTSYNC": "1", "PROTON_NO_FSYNC": "1", "PROTON_NO_ESYNC": "1"},
    "drive": {"PROTON_SET_GAME_DRIVE": "1"},
    "webview": {"WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": "--disable-gpu"},
    "audio": {"PULSE_LATENCY_MSEC": "90"},
    "legacy": {"PROTON_NO_D7VK": "1"},
    "midi": {"PROTON_NO_MIDI_SYNTH": "1"},
    "pad": {"PROTON_XINPUT_PERSISTENT_PLAYER1": "1"},
    "cpu": {},
}


def launcher_code():
    defaults = {app: profile for profile, apps in DIRECT.items() for app in apps}
    return f"""
        # EZ-Proton. Only built-in literal settings, existing game options win.
        ez_profiles = {OPTIONS!r}
        ez_default = {defaults!r}.get(appid)
        ez_selected = self.env.pop("EZ_PROTON_FIX", "")
        if ez_selected != "off":
            if ez_selected == "cpu" and hasattr(os, "sched_getaffinity"):
                try:
                    cores = sorted(os.sched_getaffinity(0))
                    if len(cores) > 8 and "WINE_CPU_TOPOLOGY" not in self.env:
                        self.env.setdefault("PROTON_CPU_TOPOLOGY", "8:" + ",".join(map(str, cores[:8])))
                except OSError:
                    pass
            if ez_selected == "media" and self.env.get("STEAM_COMPAT_DATA_PATH"):
                registry = "ez-gst-" + platform.machine() + ".bin"
                self.env.setdefault("GST_REGISTRY_1_0", os.path.join(self.env["STEAM_COMPAT_DATA_PATH"], registry))
            for ez_name in (ez_selected, ez_default):
                for key, value in ez_profiles.get(ez_name, {{}}).items():
                    self.env.setdefault(key, value)
"""
