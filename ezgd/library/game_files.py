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
