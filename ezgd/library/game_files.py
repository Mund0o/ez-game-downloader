"""Local, bounded lookup of non-executable game assets. Log entries are untrusted."""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path

ASSET = re.compile(r".+\.(?:png|jpg|jpeg|webp|bmp|ogg|wav|mp3|flac|ttf|otf|dds)", re.I)
MISSING = re.compile(r"""(?:failed to (?:open|load)|no such file or directory:|file not found:|could not find file)\s*['"]([^'"\r\n]{1,220})['"]""", re.I)
LIMIT = 4 * 1024 * 1024


def local_path(root, name):
    """Reject absolute paths, traversal, hidden files and symbolic links at every level."""
    parts = name.replace("\\", "/").split("/")
    if not 1 <= len(parts) <= 14 or not root.is_dir() or root.is_symlink():
        return None
    p = root
    for part in parts:
        if not part or part.startswith(".") or ":" in part or not part.isprintable():
            return None
        p = p / part
        if p.is_symlink():
            return None
    return p


def case_pair(root, name):
    if not ASSET.fullmatch(name):
        return None
    dst = local_path(root, name)
    if not dst or dst.exists() or not dst.parent.is_dir():
        return None
    matches = [p for p in dst.parent.iterdir() if p.name.casefold() == dst.name.casefold()]
    if len(matches) != 1:
        return None
    src = matches[0]
    if src.is_symlink() or not src.is_file() or not 0 < src.stat().st_size <= LIMIT:
        return None
    return src, dst


def correct_case(root, name):
    pair = case_pair(root, name)
    if not pair:
        raise ValueError("The asset path changed or the match is ambiguous.")
    src, dst = pair
    with tempfile.TemporaryDirectory(dir=dst.parent, prefix=".asset-") as stage:
        copy = Path(stage) / "copy"
        shutil.copyfile(src, copy)
        # Publishing with link is exclusive. Never overwrite a file created in the meantime.
        os.link(copy, dst)
    return f"Added {dst.name} for a case-sensitive lookup. Kept {src.name}."


def findings(ctx):
    from ezgd.library.diagnose import Finding, Fix
    root = ctx.exe.parent
    if not ctx.entry.install_path or not root.resolve().is_relative_to(Path(ctx.entry.install_path).resolve()):
        return []
    out, seen = [], set()
    denial = DENIED.search(ctx.everything[-64000:])
    if denial and readonly_config(root, denial[1]):
        out.append(Finding("read-only-config", "A game settings file is read-only",
                           "If you want this game to save its settings, allow writes for your account only. "
                           "Keep it read-only if you locked these settings deliberately.",
                           .84, [denial[0]], Fix("allow_settings_write", denial[1], "Allow settings changes")))
    for match in MISSING.finditer(ctx.everything[-64000:]):
        name = match[1].replace("\\", "/")
        if name in seen:
            continue
        seen.add(name)
        pair = case_pair(root, name)
        if pair:
            src, dst = pair
            out.append(Finding("asset-case", "A game asset has the wrong capitalization",
                               f"The game requested {dst.name}, but the installed file is named {src.name}.",
                               .89, [match[0]], Fix("asset_case", name, "Add correctly named copy")))
        if len(out) >= 4 or len(seen) >= 32:
            break
    return out


# Match source locations, not executable instructions or shell commands. Restrict
# matches to the installed game's relative paths, including Godot's res:// prefix.
FRAME = re.compile(
    r"""(?:^|\bFile\s+["']|\bat\s+|\(|\s)(?:res://)?"""
    r"""([a-zA-Z0-9_][\w./\\-]{0,200}\.(?:pyw?|rpy|luau?|[cm]?js|gd|cs))"""
    r"""(?:["'],\s*line\s+|:)(\d{1,7})\b""", re.M)
ERROR = re.compile(r"error|exception|traceback|failed|can't open|cannot open|not found|no such file|nil value", re.I)
ASSET_LOAD = re.compile(
    r"""(?:\b(?:load|preload|open|loadImage|loadBitmap|Image|play|readFileSync|loadTexture)\s*\(\s*|"""
    r"""\b(?:play music|play sound|scene|show)\s+)['"](?:res://)?([^'"\r\n]{1,220})['"]""", re.I)
FILE_ERROR = re.compile(r"FileNotFoundError|ENOENT|no such file|file not found|failed to (?:open|load)|"
                        r"could not (?:find|load|open)|can't open|cannot open|resource not found", re.I)


def _session_text(ctx):
    """Supplement captured trial logs with current, game-local logs for a real launch."""
    chunks = [ctx.everything[-96000:]]
    if ctx.run_started and not ctx.investigated:
        for name in ("traceback.txt", "error.log", "Game.log", "game.log", "console.log", "script.log"):
            path = ctx.exe.parent / name
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_mtime < ctx.run_started - 2:
                    continue
                with path.open("rb") as stream:
                    stream.seek(max(0, path.stat().st_size - 32000))
                    chunks.append(stream.read(32000).decode("utf8", "replace"))
            except OSError:
                continue
    return chunks


def _source_line(path, number):
    if not path or not 1 <= number <= 100000:
        return None
    try:
        if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
            return None
        with path.open("rb") as stream:
            for index, line in enumerate(stream, 1):
                if index == number:
                    if len(line) > 2048 or b"\0" in line:
                        return None
                    return line.decode("utf8", "replace").strip()
    except OSError:
        pass
    return None


def script_findings(ctx):
    """Trace a failure to a shipped script. Only return an operation and location, never source text."""
    from ezgd.library.diagnose import Finding, Fix
    root = ctx.exe.parent
    if not ctx.entry.install_path or not root.resolve().is_relative_to(Path(ctx.entry.install_path).resolve()):
        return []
    seen, out = set(), []
    for text in _session_text(ctx):
        for frame in reversed(list(FRAME.finditer(text))[-12:]):
            name, number = frame[1].replace("\\", "/"), int(frame[2])
            where = f"{name}:{number}"
            if where in seen:
                continue
            nearby = text[max(0, frame.start() - 600):frame.end() + 600]
            if not ERROR.search(nearby):
                continue
            seen.add(where)
            if len(seen) > 8:
                return out
            line = _source_line(local_path(root, name), number)
            if not line or line.startswith(("#", "//", "--")):
                continue
            references = ASSET_LOAD.findall(line)
            if len(references) == 1 and FILE_ERROR.search(nearby):
                asset = references[0].replace("\\", "/")
                pair = case_pair(root, asset)
                if pair:
                    src, dst = pair
                    out.append(Finding("script-asset", "The script requests a differently named asset",
                                       f"{where} requests {dst.name}. The installed file is named {src.name}.",
                                       .92, [where, "File load failed at a script reference"],
                                       Fix("asset_case", asset, "Add correctly named copy")))
                    continue
            action = "loads a resource" if references else "appears in the error trace"
            out.append(Finding("script-location", "Game script identified",
                               f"{where} {action}. A stack frame alone cannot establish a safe code change. "
                               "Check the original game files or an update to the affected script.",
                               .48, [where]))
    return out


DENIED = re.compile(r"""(?:permission denied|access is denied|eacces):?\s+['"]([^'"\r\n]{1,220})['"]""", re.I)


def readonly_config(root, name):
    """Only offer a per-file change for a private, player-owned configuration."""
    import stat
    if not hasattr(os, "fchmod") or not name.lower().endswith((".ini", ".cfg")):
        return None
    path = local_path(root, name)
    if path and path.is_file():
        st = path.stat()
        if (st.st_uid == os.getuid() and st.st_nlink == 1 and st.st_size <= LIMIT
                and stat.S_IMODE(st.st_mode) in (0o400, 0o440, 0o444)):
            return path
    return None


def allow_settings_write(root, name):
    import stat
    path = readonly_config(root, name)
    if not path:
        raise ValueError("The game settings file or permissions changed.")
    with path.open("rb") as stream:
        st = os.fstat(stream.fileno())
        if not readonly_config(root, name) or not os.path.samestat(st, path.stat()):
            raise ValueError("The file changed during the check.")
        os.fchmod(stream.fileno(), stat.S_IMODE(st.st_mode) | stat.S_IWUSR)
    return f"Allowed your account to update {path.name}."
