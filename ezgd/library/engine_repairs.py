"""Engine-specific trials and narrow, reversible factory preference recovery."""
from __future__ import annotations

import configparser
import io
import json
import re
from pathlib import Path

from ezgd.library import advisor, diagnose, fixgen, script_repair as sr


def renderer(entry, evidence):
    engine = diagnose.engine_of(Path(entry.executable))
    args = entry.launch_args or ""
    if re.search(r"(?i)(?:-dx\d|-d3d\d|-force-|-vulkan|--rendering-|--disable-gpu|RENPY_RENDERER)", args):
        return
    options = {
        "Unity": (r"(?:d3d12|vulkan|gfxdevice).*(?:fail|error|lost|removed)", "-force-d3d11"),
        "Unreal Engine": (r"(?:d3d12rhi|dxgi_error_device|d3d12.*failed)", "-dx11"),
        "Godot": (r"(?:failed to initialize vulkan|vulkan.*(?:failed|not supported))", "--rendering-method gl_compatibility"),
        "RPG Maker / NW.js": (r"(?:gpu process.*(?:crash|exit)|webgl.*fail)", "--disable-gpu"),
        "Ren'Py": (r"(?:renderer|directx|angle).*(?:failed|error|unavailable)", None),
    }
    if engine not in options or (engine == "Godot" and not re.search(r"Godot Engine v4\.", evidence)):
        return
    pattern, extra = options[engine]
    if re.search(pattern, evidence, re.I):
        opts = advisor.with_game_args(args, extra) if extra else fixgen.with_env(args, {"RENPY_RENDERER": "gl2"})
        return dict(label=f"{engine} renderer fallback", overrides={"launch_args": opts})


def _valid(key, value):
    key = key.lower()
    if key in {"width", "height", "resolutionsizex", "resolutionsizey"}:
        return str(value).isdecimal() and 240 <= int(value) <= 16384
    if key in {"volume", "musicvolume", "mastervolume", "sfxvolume"}:
        return bool(re.fullmatch(r"\d{1,3}(?:\.\d{1,5})?", str(value))) and float(value) <= 100
    if key in {"fullscreen", "vsync", "busevsync", "subtitles"}:
        return str(value).lower() in {"true", "false", "0", "1"}
    if key == "fullscreenmode":
        return str(value) in {"0", "1", "2"}
    return False


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate settings")
    return result


def _parse(data, as_json):
    text = data.decode("utf-8-sig")
    if as_json:
        obj = json.loads(text, object_pairs_hook=_unique)
        if not isinstance(obj, dict):
            raise ValueError("Unsupported preference format")
        return {"": obj}
    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = str
    config.read_string(text)
    if config.defaults():
        raise ValueError("Inherited preferences")
    return {k: dict(config[k]) for k in config.sections()}


def reconstruct(name, original, factory):
    """Only flat, known display/audio schemas. Never replace unknown settings or user data."""
    as_json = name.endswith(".json")
    defaults = _parse(factory, as_json)
    current = _parse(original, as_json)
    if not defaults or current.keys() - defaults.keys():
        return
    for section, fields in defaults.items():
        if not as_json and section.lower() not in {"display", "graphics", "audio", "settings",
                                                   "/script/engine.gameusersettings"}:
            return
        saved = current.get(section, {})
        if not fields or saved.keys() - fields.keys():
            return
        for key, value in fields.items():
            if not _valid(key, value):
                return
            if type(saved.get(key)) is type(value) and _valid(key, saved[key]):
                fields[key] = saved[key]
    if defaults == current:
        return
    if as_json:
        return json.dumps(defaults[""], indent=2).encode()
    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = str
    config.read_dict(defaults)
    buf = io.StringIO()
    config.write(buf)
    return buf.getvalue().encode()


def preferences(entry, changes, evidence):
    for name, (digest, factory) in changes.items():
        path = Path(entry.install_path) / name
        if (path.parent != Path(entry.executable).parent or path.name.lower() not in sr.CONFIGS
                or not factory or len(factory) > sr.MAX_SIZE or not re.search(
                    r"(?im)^(?=.*\b" + re.escape(path.name) + r"\b)(?=.*(?:invalid|missing|failed|error))", evidence)):
            continue
        try:
            before = sr._read(sr._target(entry, path.name))
            if sr._hash(before) != digest:
                continue
            after = reconstruct(path.name.lower(), before, factory)
            if after and len(after) <= sr.MAX_SIZE:
                yield sr.Patch(path.name, 1, "factory", "Invalid display/audio preferences",
                               "Factory defaults for damaged fields", before, after)
        except (ValueError, RecursionError, OSError, configparser.Error):
            continue


def specific(entry, evidence, symptom, choices, current):
    """Keep the base Proton fixed for layer comparisons. Only use installed variants."""
    engine = diagnose.engine_of(Path(entry.executable))
    options = entry.launch_args or ""
    result = []
    if primary := renderer(entry, evidence):
        result.append(primary)
    display = re.search(r"(?i)(?:fullscreen|swapchain|display mode|resolution).*(?:fail|error|invalid)", evidence)
    if display and not re.search(r"(?i)window|fullscreen|screen-width", options):
        flags = {"Source": "-windowed -w 1280 -h 720", "Unity": "-screen-fullscreen 0 -screen-width 1280 -screen-height 720",
                 "Unreal Engine": "-windowed -ResX=1280 -ResY=720", "Godot": "--windowed --resolution 1280x720",
                 "RPG Maker / NW.js": "--window-size=1280,720"}
        if engine in flags:
            result.append(dict(label=f"{engine} safe display mode",
                               overrides=dict(launch_args=advisor.with_game_args(options, flags[engine]))))
        elif engine == "Ren'Py":
            result.append(dict(label="Ren'Py windowed mode",
                               overrides=dict(launch_args=fixgen.with_env(options, {"RENPY_DISABLE_FULLSCREEN": "1"}))))
    if engine == "Unity" and not re.search(r"(?i)-force-(?:gfx|device)", options) and re.search(
            r"(?i)\b(?:gfxdeviceworker|gc\.waitforjobgroup|gfx\.waitforpresent)\b.*(?:deadlock|crash|timeout)", evidence):
        result.append(dict(label="Unity single-threaded graphics",
                           overrides=dict(launch_args=advisor.with_game_args(options, "-force-gfx-direct"))))
    if engine == "Unreal Engine" and "-norhithread" not in options.lower() and re.search(
            r"(?i)(?:crash|fatal|timeout|exception).{0,96}\brhithread\b|\brhithread\b.{0,96}(?:crash|timeout)", evidence):
        result.append(dict(label="Unreal Engine without the separate rendering interface thread",
                           overrides=dict(launch_args=advisor.with_game_args(options, "-norhithread"))))
    if (engine == "Godot" and "--audio-driver" not in options.lower()
            and re.search(r"(?i)audio drivers?.{0,120}\bXAudio2\b", evidence) and re.search(
            r"(?i)\bwasapi\b.*(?:failed|unavailable|error)", evidence)):
        result.append(dict(label="Godot alternate audio driver",
                           overrides=dict(launch_args=advisor.with_game_args(options, "--audio-driver XAudio2"))))
    legacy = re.search(r"(?i)dxvk|d3d(?:9|10|11)|dxgi", evidence)
    modern = re.search(r"(?i)vkd3d|d3d12", evidence)
    if (engine == "RE Engine" and modern and "VKD3D_CONFIG=" not in options
            and re.search(r"(?i)(?:ray.?tracing|\bdxr\b).{0,120}(?:failed|unsupported|invalid)", evidence)):
        result.append(dict(label="RE Engine without ray tracing",
                           overrides=dict(launch_args=fixgen.with_env(options, {"VKD3D_CONFIG": "nodxr"}))))
    if current and (legacy or modern):
        for choice in choices:
            name = choice["overrides"].get("proton_version", "")
            if ((legacy and name.startswith(current.name + " + DXVK "))
                    or (modern and name.startswith(current.name + " + VKD3D-Proton "))):
                result.append(choice)
    if legacy and not modern and (engine in ("GameMaker", "Source", "CryEngine") or symptom == "black_screen"):
        cfg = entry.compat_config.to_dict()
        cfg["options"] = sorted(set(cfg["options"]) | {"wined3d"})
        result.append(dict(label=f"{engine or 'DirectX'} via WineD3D", overrides={"compat": cfg}))
    return result
