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
