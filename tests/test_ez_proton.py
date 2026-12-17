"""Exercise the real EZ-Proton recipe against a small GE-shaped distribution."""
import asyncio
import hashlib
import io
import json
import os
import tarfile

import pytest

from ezgd.platform import ez_proton as ez, proton_install as pi, steam

pytestmark = pytest.mark.skipif(not ez.supported(), reason="x86-64 Linux runner")


def ge_archive(monkeypatch, *, changed=False):
    source = '''#!/usr/bin/env python3
import os
class Session:
    def identity(self):
        self.env = dict(os.environ)
        appid = os.environ.get("SteamGameId", 0)
        if not appid:
            umu_id = os.environ.get("UMU_ID", "")
            if umu_id.startswith("umu-") and umu_id[4:].isdigit():
                appid = umu_id[4:]
        return appid
    def setup_logging(self, basedir):
        if True:
            if "SteamGameId" not in os.environ:
                return False

            lfile_path = basedir + "/steam-" + os.environ["SteamGameId"] + ".log"
            return lfile_path
    def header(self):
        if True:
            if True:
                with open("version") as f:
                    self.log_file.write("Proton: " + f.readline().strip() + "\\n")
'''
    if changed:
        source = source.replace("umu-", "other-")
    top = ez.BASE + "-x86_64"
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tf:
        for filename, content in {
            "proton": source,
            "compatibilitytool.vdf": f'"compatibilitytools" {{ "compat_tools" {{ "{top}" {{ "display_name" "{top}" }} }} }}',
            "toolmanifest.vdf": '"manifest" { "require_tool_appid" "4183110" }',
            "version": f"123 {ez.BASE}",
            "files/lib/wine/i386-windows/xinput1_4.dll": "test",
            "files/lib/wine/x86_64-windows/xinput1_4.dll": "test",
            "files/bin/wine": "wine",
            "files/bin/wineserver": "wineserver",
            "protonfixes/__init__.py": "",
            "LICENSE": "upstream notices",
        }.items():
            item = tarfile.TarInfo(f"{top}/{filename}")
            item.size, item.mode = len(content.encode()), 0o755
            tf.addfile(item, io.BytesIO(content.encode()))
    blob = data.getvalue()
    monkeypatch.setattr(ez, "SHA512", hashlib.sha512(blob).hexdigest())
    return blob


def test_build_and_identity(tmp_path, monkeypatch):
    archive = tmp_path / ez.ARCHIVE
    archive.write_bytes(ge_archive(monkeypatch))
    out = pi.compat_dir(tmp_path)
    tool = ez.build(archive, out)
    assert ez.installed(out) and tool == out / ez.NAME
    assert (tool / "compatibilitytool.vdf").read_text().count(f'"{ez.NAME}"') == 2
    assert (tool / "version").read_text() == f"123 {ez.BASE}"
    assert (tool / "LICENSE").read_text() == "upstream notices"
    assert os.access(tool / "proton", os.X_OK)
    assert steam.ProtonInstall(tool.name, tool).require_tool_appid == 4183110
    namespace = {}
    exec((tool / "proton").read_text(), namespace)
    session = namespace["Session"]()
    monkeypatch.delenv("SteamGameId", raising=False)
    monkeypatch.setenv("STEAM_COMPAT_DATA_PATH", "/prefix one")
    for umu, expected in (("1702330", "1702330"), ("umu-1702330", "1702330"), ("umu-0", "0"), ("../123", 0)):
        monkeypatch.setenv("UMU_ID", umu)
        assert session.identity() == expected and "SteamGameId" not in os.environ
    first = session.setup_logging("/logs")
    assert first.startswith("/logs/steam-ez-") and first == session.setup_logging("/logs")
    monkeypatch.setenv("STEAM_COMPAT_DATA_PATH", "/prefix two")
    assert first != session.setup_logging("/logs")
    monkeypatch.setenv("UMU_ID", "1702330")
    monkeypatch.setenv("SteamGameId", "0")
    assert session.identity() == "1702330"
    monkeypatch.setenv("SteamGameId", "42")
    assert session.identity() == "42" and session.setup_logging("/logs") == "/logs/steam-42.log"


def test_failed_build_leaves_no_visible_runner(tmp_path, monkeypatch):
    out = tmp_path / "out"
    archive = tmp_path / ez.ARCHIVE
    archive.write_bytes(b"bad data")
    with pytest.raises(pi.ProtonInstallError, match="checksum"):
        ez.build(archive, out)
    archive.write_bytes(ge_archive(monkeypatch, changed=True))
    with pytest.raises(pi.ProtonInstallError, match="launcher changed"):
        ez.build(archive, out)
    assert not list(out.iterdir())
    (out / ez.NAME).mkdir()
    with pytest.raises(pi.ProtonInstallError, match="overwrite"):
        ez.build(archive, out)
    assert (out / ez.NAME).is_dir()


async def test_on_demand_install(app_paths, tmp_path, server, monkeypatch):
    from ezgd.core.app_core import AppCore
    root = tmp_path / "Steam"
    (root / "steamapps").mkdir(parents=True)
    monkeypatch.setenv("EZGD_STEAM_ROOT", str(root))
    previous = root / "steamapps/common/Proton 10.0"
    previous.mkdir(parents=True)
    (previous / "proton").write_text("unchanged")
    blob = ge_archive(monkeypatch)
    server.add("/ge.tar.gz", data=blob, content_type="application/gzip")
    monkeypatch.setattr(ez, "URL", server.url("/ge.tar.gz"))
    core = AppCore(app_paths, allow_private_network=True, enable_torrents=False)
    events = []
    core.set_emitter(lambda name, payload: events.append((name, payload)))
    await core.start()
    try:
        assert [p.name for p in core.library.protons()] == [previous.name]
        assert await asyncio.gather(core.install_ez_proton(), core.install_ez_proton()) == [ez.NAME, ez.NAME]
        assert events.count(("ez_proton_install", "building")) == 1
        assert [p.name for p in core.library.protons()] == [previous.name, ez.NAME]
        assert (previous / "proton").read_text() == "unchanged"
        assert pi.installed(root) == [ez.NAME]
        assert ez.NAME in json.loads((app_paths.data / "diagnosis/trusted-protons.json").read_text())
        assert not (app_paths.cache / "ez-proton" / ez.ARCHIVE).exists()
    finally:
        await core.shutdown()
