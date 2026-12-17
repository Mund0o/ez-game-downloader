"""Build one versioned EZ-Proton from the reviewed x86-64 GE release.

Run python -m ezgd.platform.ez_proton ARCHIVE OUTPUT_DIRECTORY to build offline.
Settings uses the same recipe. Bump REVISION whenever the patches change.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import platform
import sys
import tempfile
from pathlib import Path

from ezgd.platform.ez_profiles import launcher_code
from ezgd.platform.proton_install import ProtonInstallError, extract

BASE = "GE-Proton11-19"
SOURCE = "ba902ccae8f8a56cce149154490078c8f0b780be"
REVISION = 2
RESOURCES = Path(__file__).resolve().parents[1] / "resources" / "proton"
COMPONENTS = {
    "i386": "f391a447618b743b13ebbd53897172a620bc3e622c5e2deb7c1403408bd5f094",
    "x86_64": "0d972004569c65708bfcf8dad2b880df4aa422982d47f0259bd5dba6c6d2bee6",
}
NAME = f"EZ-Proton-{BASE.removeprefix('GE-Proton')}-r{REVISION}"
ARCHIVE = f"{BASE}-x86_64.tar.gz"
URL = f"https://github.com/GloriousEggroll/proton-ge-custom/releases/download/{BASE}/{ARCHIVE}"
SIZE = 599002993
SHA512 = ("b50f3727df97500a25964e17325383498a9aab774851197cb08f78b3c4dd91a0"
          "5b40b299b33816eb5dfbadabe8bb8ac988a1cd9890c9aef3c5c2eee596e71dc5")


def supported() -> bool:
    return sys.platform == "linux" and platform.machine() == "x86_64"


# GE's Session selects several controller, graphics and CPU fixes using appid.
# EZGD supplies a numeric UMU_ID without exporting SteamGameId to the game.
_ID_LOOKUP = '''        appid = os.environ.get("SteamGameId", 0)
        if not appid:
            umu_id = os.environ.get("UMU_ID", "")
            if umu_id.startswith("umu-") and umu_id[4:].isdigit():
                appid = umu_id[4:]
'''
_EZ_LOOKUP = '''        # EZ-Proton: accept both UMU formats without changing the game's environment.
        appid = os.environ.get("SteamGameId", 0)
        if not appid or appid == "0":
            candidate = os.environ.get("UMU_ID", "").removeprefix("umu-")
            if candidate.isascii() and candidate.isdigit():
                appid = candidate
'''

_LOG_PATH = '''            if "SteamGameId" not in os.environ:
                return False

            lfile_path = basedir + "/steam-" + os.environ["SteamGameId"] + ".log"
'''
_EZ_LOG_PATH = '''            # EZ-Proton: separate opt-in logs for non-Steam prefixes.
            game_id = os.environ.get("SteamGameId", "")
            if not (game_id.isascii() and game_id.isdigit() and game_id != "0"):
                import hashlib
                prefix = os.path.realpath(os.environ["STEAM_COMPAT_DATA_PATH"])
                game_id = "ez-" + hashlib.sha256(os.fsencode(prefix)).hexdigest()[:16]
            lfile_path = basedir + "/steam-" + game_id + ".log"
'''
_LOG_HEADER = '                    self.log_file.write("Proton: " + f.readline().strip() + "\\n")\n'


def patch_launcher(source: str) -> str:
    """Keep the patch set auditable. Stop a rebase if a hunk changes upstream."""
    for before, after in (
        (_ID_LOOKUP, _EZ_LOOKUP + launcher_code()),
        (_LOG_PATH, _EZ_LOG_PATH),
        (_LOG_HEADER, _LOG_HEADER + f'                self.log_file.write("Build: {NAME}\\n")\n'),
    ):
        if source.count(before) != 1:
            raise ProtonInstallError(f"{BASE} launcher changed. Review the EZ-Proton patches.")
        source = source.replace(before, after)
    # Avoid adding bytecode files to the pinned distribution on every launch.
    source = source.replace("import protonfixes\n", "sys.dont_write_bytecode = True\nimport protonfixes\n", 1)
    compile(source, "proton", "exec")
    return source


def _check_layout(tool: Path) -> None:
    for filename in ("proton", "compatibilitytool.vdf", "version", "toolmanifest.vdf",
                     "files/bin/wine", "files/bin/wineserver"):
        path = tool / filename
        if not path.is_file() or path.is_symlink() or (
                filename in ("proton", "files/bin/wine", "files/bin/wineserver") and not os.access(path, os.X_OK)):
            raise ProtonInstallError(f"Incomplete Proton build. Check {path}.")
    if not (tool / "protonfixes").is_dir():
        raise ProtonInstallError("Missing GE protonfixes.")


def _manifest() -> dict:
    return {"name": NAME, "base": BASE, "source": URL, "sha512": SHA512, "revision": REVISION,
            "ge_commit": SOURCE, "wine_patch": "wine-xinput-audio.patch"}


def installed(directory: Path) -> bool:
    """An unrelated folder with our name must never be replaced."""
    tool = directory / NAME
    if not tool.exists() and not tool.is_symlink():
        return False
    try:
        if not tool.is_symlink() and json.loads((tool / "ez-proton.json").read_bytes()) == _manifest():
            _check_layout(tool)
            return True
    except (OSError, ValueError):
        pass
    raise ProtonInstallError(f"Check the existing folder at {tool}. EZ-Proton will not overwrite it.")


def finish(tool: Path, *, native=False) -> None:
    """Apply the same launcher and metadata to SDK builds and verified GE archives."""
    _check_layout(tool)
    launcher = tool / "proton"
    launcher.write_text(patch_launcher(launcher.read_text("utf-8")), "utf-8")
    vdf = tool / "compatibilitytool.vdf"
    data = vdf.read_text("utf-8")
    old = f'"{tool.name}"'
    if data.count(old) != 2:
        raise ProtonInstallError("Unexpected GE compatibility tool registration.")
    vdf.write_text(data.replace(old, f'"{NAME}"'), "utf-8")
    for arch, digest in COMPONENTS.items():
        dest = tool / "files/lib/wine" / f"{arch}-windows" / "xinput1_4.dll"
        if not dest.is_file() or dest.is_symlink():
            raise ProtonInstallError("Missing Wine controller library.")
        if not native:
            payload = (RESOURCES / f"{arch}.dll.gz").read_bytes()
            if hashlib.sha256(payload).hexdigest() != digest:
                raise ProtonInstallError("EZ-Proton component checksum mismatch.")
            dest.unlink()
            dest.write_bytes(gzip.decompress(payload))
            dest.chmod(0o755)
    for filename in ("COPYING.LIB", "wine-xinput-audio.patch"):
        (tool / filename).write_bytes((RESOURCES / filename).read_bytes())
    (tool / "ez-proton.json").write_text(json.dumps(_manifest(), indent=2) + "\n", "utf-8")


def build(archive: Path, directory: Path, *, verified=None) -> Path:
    """Publish only a complete build. Leave every installed runner and prefix intact."""
    if not supported():
        raise ProtonInstallError("EZ-Proton requires x86-64 Linux.")
    target = directory / NAME
    if installed(directory):
        return target
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ez-build-", dir=directory) as scratch:
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha512").hexdigest() != SHA512:
                raise ProtonInstallError(f"Wrong SHA-512 checksum for {ARCHIVE}.")
            stream.seek(0)
            tool = extract(stream, Path(scratch), BASE)
        finish(tool)
        if not installed(directory):
            if verified:
                verified(tool)
            tool.rename(target)
    return target


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=f"Build {NAME} from {ARCHIVE}")
    parser.add_argument("archive", type=Path)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(build(args.archive, args.directory))
