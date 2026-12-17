"""Additional reversible EZ-Proton experiments, offered only for matching failures."""
import re

from ezgd.library import fixgen
from ezgd.platform import ez_proton
from ezgd.platform.ez_profiles import OPTIONS

# No broad 'crash' rule. Keep each experiment attributable to one mechanism.
RULES = (
    ("media", "Private media plugin cache", r"(?:gstreamer|gstregistry|gst-plugin-scanner|winegstreamer).{0,120}(?:error|failed|timeout|corrupt|blacklist)"),
    ("video", "Original cutscene stream", r"(?:mediaconv|video.foz).{0,80}(?:error|fail|missing|invalid)"),
    ("dxvk", "DXVK without its shader cache", r"dxvk.*(?:shader|pipeline).*cache.*(?:fail|invalid|corrupt)"),
    ("vkd3d", "DirectX 12 without cached pipelines", r"vkd3d.*(?:cache|pipeline library).*(?:fail|invalid|corrupt)"),
    ("sdr", "Standard dynamic range", r"(?:hdr|pq_eotf|color_space).*(?:fail|unsupported|invalid)"),
    ("cpu", "Limit the game to eight available CPUs", r"(?:too many (?:logical )?(?:cores|processors|threads)|(?:cpu topology|processor count|worker thread pool).*(?:invalid|fail|overflow))"),
    ("heap", "Delay reuse of released memory", r"use.after.free|heap.*(?:double free|already freed|invalid free)"),
    ("zero", "Initialize heap allocations", r"uninitiali[sz]ed (?:heap|memory read)"),
    ("large", "Allow more address space", r"(?:32.bit|x86|wow64).*(?:address space|out of memory|virtualalloc failed)"),
    ("ntsync", "Use the previous synchronization backend", r"ntsync.*(?:fail|timeout|hang|invalid|deadlock)"),
    ("server", "Use Wine server synchronization", r"(?:fsync|esync|futex).*(?:deadlock|failed|timed out|timeout|unsupported)"),
    ("drive", "Expose the install folder as a drive", r"filename_exced_range|path.?too.?long|path exceeds max_path"),
    ("webview", "Software rendering in the launcher", r"(?:webview2|msedgewebview2).*(?:gpu|d3d|dxgi).*(?:crash|fail|exit)"),
    ("audio", "Increase audio buffering", r"(?:pulse|xaudio2|faudio|wasapi).*(?:underrun|xrun|starv|underflow)"),
    ("midi", "Start without the software MIDI synthesizer", r"(?:fluidsynth|midi synth).*(?:timeout|failed|hang)"),
    ("legacy", "Wine DirectDraw for older games", r"(?:d7vk|ddraw|d3d[567]\b).*(?:failed|unsupported|device lost|crash)"),
    ("pad", "Keep player one available during reconnection", r"(?:xinput|gamepad|controller).*(?:disconnected|hotplug|lost connection|reconnect)"),
)


def choices(entry, text, runners, current, extra=None):
    if ez_proton.NAME not in runners or not entry.executable.lower().endswith(".exe"):
        return []
    args = entry.launch_args or ""
    if "EZ_PROTON_FIX=" in args:
        return []
    result = []
    base = {} if current == ez_proton.NAME else {"proton_version": ez_proton.NAME}
    if base and re.search(r"(?i)unimplemented function xinput1_4(?:\.dll)?[!.]XInputGetAudioDeviceIds", text):
        result.append(dict(label="EZ-Proton controller audio query", overrides=base))
    rules = [(extra, "Verified game profile", "")] if extra in OPTIONS else []
    seen = set()
    for key, label, pattern in rules + list(RULES):
        if key in seen or not re.search(pattern, text[-96000:], re.I):
            continue
        if any(name + "=" in args for name in OPTIONS[key]):
            continue
        seen.add(key)
        result.append(dict(label=f"EZ-Proton · {label}", overrides=dict(
            base, launch_args=fixgen.with_env(args, {"EZ_PROTON_FIX": key}))))
    return result
