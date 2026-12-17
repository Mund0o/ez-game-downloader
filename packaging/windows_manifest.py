"""Check the native packages transferred to the Linux release host before signing."""

import argparse
import hashlib
import json
import sys
from pathlib import Path
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ezgd import __version__


def metadata(folder: Path, version: str) -> dict:
    exe = folder / "EZGameDownloader-windows-x64.exe"
    archive = exe.with_suffix(".zip")
    with exe.open("rb") as stream, ZipFile(archive) as z:
        if stream.read(2) != b"MZ":
            raise ValueError("Missing Windows executable header")
        with z.open("EZGameDownloader/ezgd.exe") as program:
            if program.read(2) != b"MZ":
                raise ValueError("Invalid Windows executable in ZIP")
        z.getinfo("EZGameDownloader/install_windows.ps1")
        z.getinfo("EZGameDownloader/_internal/python312.dll")
    hashes = {}
    for file in (exe, archive):
        with file.open("rb") as stream:
            hashes[file.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"version": version, "sha256": hashes}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("write", "verify"))
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    path = args.folder / "windows-build.json"
    expected = metadata(args.folder, __version__)
    if args.action == "write":
        path.write_text(json.dumps(expected, indent=2) + "\n", encoding="utf-8")
    elif json.loads(path.read_text(encoding="utf-8")) != expected:
        sys.exit("Windows package or version mismatch. Rebuild both Windows packages.")
