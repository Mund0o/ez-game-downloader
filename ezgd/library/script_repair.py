"""Local, deterministic source edits. Neither game code nor log text is ever evaluated here.

A finding carries an opaque ID. Only a patch re-derived from a local source file and
its traceback may be applied. A pending on-disk backup precedes every replacement.
"""
from __future__ import annotations

import ast
import base64
import hashlib
import os
import re
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from ezgd.library import game_files, repair_state

# Release gate. Recovery of existing backups is always available.
SUPER_DEEP_READY = False

MAX_SIZE = 512 * 1024
CONFIGS = {"settings.json", "config.json", "settings.ini", "gameusersettings.ini", "options.cfg"}
DIALECTS = {".pyw": ".py", ".cjs": ".js", ".mjs": ".js", ".luau": ".lua"}
SUFFIXES = {".py", ".js", ".lua", ".gd", ".rpy", *DIALECTS}
ABC = {"Mapping", "MutableMapping", "Sequence", "MutableSequence", "Iterable", "Iterator", "Callable",
       "Container", "Hashable", "MutableSet", "Set", "Sized", "Generator", "Collection", "Reversible"}


class PatchError(ValueError):
    pass


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _target(entry, name):
    if not entry.install_path or not entry.executable or not isinstance(name, str):
        raise PatchError("Missing game installation.")
    root = Path(entry.install_path)
    exe = Path(entry.executable)
    if (not root.is_absolute() or root.parent == root or not exe.is_file() or exe.is_symlink()
            or not exe.parent.is_relative_to(root) or not exe.resolve().is_relative_to(root.resolve())
            or name.startswith("/") or any(part.startswith(".") or not part for part in name.split("/"))
            or not re.fullmatch(r"[\w./ -]{1,220}", name) or (Path(name).suffix.lower() not in SUFFIXES
                and name.lower() not in CONFIGS)):
        raise PatchError("Unsupported script location.")
    path = game_files.local_path(root, str(exe.parent.relative_to(root) / name))
    if not path or not path.is_file() or path == exe:
        raise PatchError("A regular script in the game folder is required.")
    st = path.lstat()
    if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not 0 < st.st_size <= MAX_SIZE
            or st.st_mode & (stat.S_ISUID | stat.S_ISGID) or not st.st_mode & stat.S_IWUSR
            or (hasattr(os, "getuid") and st.st_uid != os.getuid())):
        raise PatchError("This script cannot be safely replaced.")
    return path


def _read(path):
    with path.open("rb") as stream:
        data = stream.read(MAX_SIZE + 1)
    if not data or len(data) > MAX_SIZE or b"\0" in data:
        raise PatchError("Unsupported script encoding or size.")
    return data


@dataclass(frozen=True)
class Patch:
    name: str
    number: int
    rule: str
    old: str
    new: str
    before: bytes
    after: bytes
    trigger: str = ""

    @property
    def token(self):
        return repair_state.digest([self.name, self.number, self.rule, _hash(self.before), _hash(self.after)])

    @property
    def location(self):
        return f"{self.name}:{self.number}"

    @property
    def preview(self):
        return (f"{self.trigger} → " if self.trigger else "") + f"{self.location} · {self.old} → {self.new}"


def _asset(root, line, error):
    """Repair a literal path only if every component resolves uniquely."""
    if not game_files.FILE_ERROR.search(error):
        return
    hits = list(game_files.ASSET_LOAD.finditer(line))
    if len(hits) != 1:
        return
    match = hits[0]
    raw = match[1]
    if not re.fullmatch(r"[A-Za-z0-9_ ./\\-]{1,180}", raw) or not game_files.ASSET.fullmatch(raw):
        return
    if "(" in match[0]:
        # Reject writes, computed paths and other parameters whose meaning is unknown.
        if not re.match(r"""(?:\s*,\s*['"](?:r|rb|rt|utf8|utf-8)['"])?\s*\)""", line[match.end():]):
            return
    elif line[match.end():].strip():
        return
    name = raw.replace("\\\\", "/").replace("\\", "/")
    expected = game_files.local_path(root, name)
    if not expected or (expected.is_file() and raw == name):
        return
    named = [m[1].replace("\\", "/").removeprefix("res://") for m in game_files.MISSING.finditer(error)]
    if named and name.casefold() not in {n.casefold() for n in named}:
        return
    current = root
    for part in name.split("/"):
        if not current.is_dir():
            return
        matches = [p for p in current.iterdir() if p.name.casefold() == part.casefold()]
        if len(matches) != 1 or matches[0].is_symlink():
            return
        current = matches[0]
    corrected = current.relative_to(root).as_posix()
    if (current.is_file() and current.stat().st_size and raw != corrected
            and re.fullmatch(r"[A-Za-z0-9_ ./-]+", corrected)):
        return "asset", match.start(1), raw, corrected


def _python(tree, line, number, error):
    """Use complete AST nodes on the reported line. Never replace text in comments or strings."""
    for node in ast.walk(tree):
        if getattr(node, "lineno", 0) != number or node.end_lineno != number:
            continue
        start = len(line.encode()[:node.col_offset].decode())
        if (isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
                and isinstance(node.value, ast.Name) and node.value.id == "sys" and node.attr == "maxint"
                and "AttributeError: module 'sys' has no attribute 'maxint'" in error
                and line.startswith("sys.maxint", start)):
            yield "python-maxsize", start, "sys.maxint", "sys.maxsize"
        if isinstance(node, ast.ImportFrom) and not node.level and node.module == "collections":
            missing = re.search(r"""ImportError: cannot import name ['"](\w+)['"] from ['"]collections['"]""", error)
            names = {alias.name for alias in node.names}
            if missing and missing[1] in names and names <= ABC and line.startswith("from collections import ", start):
                yield "collections-abc", start + 5, "collections", "collections.abc"
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id == "xrange" and re.search(
                r"""NameError: name ['"]xrange['"] is not defined""", error) and line.startswith("xrange(", start):
            yield "python-range", start, "xrange", "range"
        if (isinstance(node.func, ast.Name) and node.func.id in ("isinstance", "issubclass")
                and len(node.args) == 2 and isinstance(node.args[1], ast.Name)):
            arg = node.args[1]
            replacement = {"basestring": "str", "unicode": "str", "long": "int"}.get(arg.id)
            if replacement and f"NameError: name '{arg.id}' is not defined" in error:
                pos = len(line.encode()[:arg.col_offset].decode())
                yield "python-type", pos, arg.id, replacement
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            attr, obj = node.func.attr, node.func.value.id
            if (obj == "time" and attr == "clock" and not node.args and not node.keywords
                    and "AttributeError: module 'time' has no attribute 'clock'" in error
                    and line.startswith("time.clock()", start)):
                yield "python-clock", start, "time.clock", "time.perf_counter"
            if (attr in ("iteritems", "iterkeys", "itervalues") and not node.args and not node.keywords
                    and f"AttributeError: 'dict' object has no attribute '{attr}'" in error):
                old = f"{obj}.{attr}()"
                if line.startswith(old, start):
                    yield "dict-iterator", start, old, f"iter({obj}.{attr[4:]}())"


# These substitutions preserve the argument list and do not introduce imports.
CALLS = (
    (".lua", "lua-gfind", "string.gfind", "string.gmatch",
     r"attempt to call (?:a nil value \(field 'gfind'\)|field 'gfind' \(a nil value\))"),
    (".gd", "godot-interpolation", "range_lerp", "remap", r"Function ['\"]range_lerp\(\)['\"] not found"),
    (".gd", "godot-str-to-var", "str2var", "str_to_var", r"Function ['\"]str2var\(\)['\"] not found"),
    (".js", "js-parse-float", "Number.parseFloat", "parseFloat", r"TypeError: Number\.parseFloat is not a function"),
    (".gd", "godot-amplitude", "db2linear", "db_to_linear", r"Function ['\"]db2linear\(\)['\"] not found"),
    (".gd", "godot-decibels", "linear2db", "linear_to_db", r"Function ['\"]linear2db\(\)['\"] not found"),
    (".gd", "godot-microseconds", "OS.get_ticks_usec", "Time.get_ticks_usec",
     r"""(?:[Nn]onexistent function|[Ss]tatic function) ["']get_ticks_usec(?:\(\))?["'].*\bOS\b"""),
    (".lua", "lua-mod", "math.mod", "math.fmod", r"attempt to call (?:a nil value \(field 'mod'\)|field 'mod' \(a nil value\))"),
    (".js", "js-parse-int", "Number.parseInt", "parseInt", r"TypeError: Number\.parseInt is not a function"),
    (".gd", "godot-snap", "stepify", "snapped", r"Function ['\"]stepify\(\)['\"] not found"),
    (".js", "js-own", "Object.hasOwn", "Object.prototype.hasOwnProperty.call",
     r"TypeError: Object\.hasOwn is not a function"),
    (".lua", "lua-unpack", "unpack", "table.unpack",
     r"attempt to call (?:a nil value \(global 'unpack'\)|global 'unpack' \(a nil value\))"),
    (".lua", "lua-global-unpack", "table.unpack", "unpack",
     r"attempt to call (?:a nil value \(field 'unpack'\)|field 'unpack' \(a nil value\))"),
    (".gd", "godot-degrees", "deg2rad", "deg_to_rad", r"""Function ["']deg2rad\(\)["'] not found"""),
    (".gd", "godot-radians", "rad2deg", "rad_to_deg", r"""Function ["']rad2deg\(\)["'] not found"""),
    (".gd", "godot-ticks", "OS.get_ticks_msec", "Time.get_ticks_msec",
     r"""(?:[Nn]onexistent function|[Ss]tatic function) ["']get_ticks_msec(?:\(\))?["'].*\bOS\b"""),
)


def _edits(path, root, text, line, number, error):
    suffix = DIALECTS.get(path.suffix.lower(), path.suffix.lower())
    tree = None
    if suffix != ".py":
        # Reject possible multiline strings and comments in scripts without a full parser.
        prefix = "\n".join(text.split("\n", number - 1)[:-1])
        if ("/*" in prefix or "`" in prefix or re.search(r"\[=*\[", prefix)
                or '"""' in prefix or "'" * 3 in prefix or "\\\n" in prefix + "\n"):
            return
    if suffix == ".rpy" and (statement := re.match(r"^\s*\$\s+", line)):
        # A Ren'Py one-line Python statement has its own indentation and grammar.
        offset = statement.end()
        expression = line[offset:]
        for rule, start, old, new in _edits(path.with_suffix(".py"), root, expression, expression, 1, error):
            ast.parse(expression[:start] + new + expression[start + len(old):])
            yield rule, offset + start, old, new
        return
    if suffix == ".py":
        tree = ast.parse(text)
        yield from _python(tree, line, number, error)
    else:
        # Accept only simple calls, assignments and returns.
        for ext, rule, old, new, pattern in CALLS:
            if suffix == ext and re.search(pattern, error):
                call = re.fullmatch(r"\s*(?:(?:(?:var|const|let|local)\s+)?\w+\s*=\s*|return\s+)?("
                                    + re.escape(old) + r")\s*\([\w., '\"\[\]]*\)\s*;?\s*", line)
                if call:
                    yield rule, call.start(1), old, new
    change = _asset(root, line, error)
    if not change:
        return
    _, start, raw, _ = change
    if tree is not None:
        # Require the path to be the literal first argument of a real call.
        left = len(line[:start].encode())
        if not any(isinstance(n, ast.Call) and n.lineno == number and n.args
                   and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str)
                   and n.args[0].lineno == number and n.args[0].end_lineno == number
                   and n.args[0].end_col_offset == left + len(raw.encode()) + 1
                   and n.args[0].value in (raw, "res://" + raw, raw.replace("\\\\", "\\"))
                   for n in ast.walk(tree)):
            return
    elif not re.fullmatch(r"""[\w. \t=]*(?:\(\s*|\s+)['"](?:res://)?""", line[:start]):
        return
    yield change


def _imported_asset(entry, name, number, error, text):
    """Follow bounded, unambiguous references. Never call a function from the game."""
    tree = ast.parse(text)
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and n.lineno == number
             and n.end_lineno == number and isinstance(n.func, ast.Name)
             and n.func.id in {"load", "loadImage", "loadTexture", "Image", "open"}
             and not n.keywords and len(n.args) == 1]
    if len(calls) != 1:
        return
    expr = calls[0].args[0]
    target, source, seen = name, text, set()
    before = _read(_target(entry, name))
    for _ in range(8):
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            break
        function = isinstance(expr, ast.Call) and not expr.args and not expr.keywords
        ref = expr.func if function else expr
        if isinstance(ref, ast.Attribute) and isinstance(ref.value, ast.Name):
            alias = ref.value.id
            modules = [a.name for n in tree.body if isinstance(n, ast.Import) for a in n.names
                       if (a.asname or a.name) == alias and a.name.isidentifier()]
            if (len(modules) != 1 or (target, alias) in seen or not (function or ref.attr.isupper())
                    or sum(isinstance(n, ast.Name) and n.id == alias for n in ast.walk(tree)) != 1
                    or any(isinstance(n, ast.arg) and n.arg == alias for n in ast.walk(tree))):
                return
            seen.add((target, alias))
            target = str(Path(target).with_name(modules[0] + ".py"))
            before = _read(_target(entry, target))
            source = before.decode("utf-8-sig")
            tree = ast.parse(source)
            if not all(isinstance(n, (ast.Assign, ast.ImportFrom, ast.Import, ast.FunctionDef)) for n in tree.body):
                return
            expr = ast.Name(id=ref.attr, ctx=ast.Load())
            if function:
                expr = ast.Call(func=expr, args=[], keywords=[])
            continue
        if not isinstance(ref, ast.Name) or (not function and not ref.id.isupper()):
            return
        key = ref.id
        if (target, key) in seen or sum(isinstance(n, ast.Name) and n.id == key
                and isinstance(n.ctx, ast.Load) for n in ast.walk(tree)) > 1:
            return
        seen.add((target, key))
        bindings = []
        for n in tree.body:
            if isinstance(n, ast.ImportFrom) and not n.level and n.module and n.module.isidentifier():
                bindings.extend((n.module, a.name) for a in n.names if (a.asname or a.name) == key)
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                if n.targets[0].id == key and not function:
                    bindings.append(n.value)
            if (function and isinstance(n, ast.FunctionDef) and n.name == key and not n.decorator_list
                    and len(n.body) == 1 and isinstance(n.body[0], ast.Return)
                    and not (n.args.args or n.args.posonlyargs or n.args.kwonlyargs or n.args.vararg or n.args.kwarg)):
                bindings.append(n.body[0].value)
        if len(bindings) != 1:
            return
        value = bindings[0]
        if isinstance(value, tuple):
            module, symbol = value
            target = str(Path(target).with_name(module + ".py"))
            before = _read(_target(entry, target))
            source = before.decode("utf-8-sig")
            tree = ast.parse(source)
            if not all(isinstance(n, (ast.Assign, ast.ImportFrom, ast.Import, ast.FunctionDef)) for n in tree.body):
                return
            expr = ast.Name(id=symbol, ctx=ast.Load())
            if function:
                expr = ast.Call(func=expr, args=[], keywords=[])
        else:
            expr = value
    else:
        return
    literal = expr
    if literal.lineno != literal.end_lineno or (target == name and literal.lineno == number):
        return
    encoding = "utf-8-sig" if before.startswith(b"\xef\xbb\xbf") else "utf-8"
    raw = literal.value
    if (not re.fullmatch(r"[a-zA-Z0-9_ ./-]{1,180}", raw)
            or raw not in game_files.MISSING.findall(error)
            or ast.get_source_segment(source, literal) not in (repr(raw), '"' + raw + '"')):
        return
    change = _asset(Path(entry.executable).parent, f'load("{raw}")', error)
    if change:
        lines = source.encode().split(b"\n")
        row = lines[literal.lineno - 1]
        lines[literal.lineno - 1] = row[:literal.col_offset+1] + change[3].encode() + row[literal.end_col_offset-1:]
        result = b"\n".join(lines).decode()
        ast.parse(result)
        return Patch(target, literal.lineno, "imported-asset", raw, change[3], before, result.encode(encoding),
                     f"{name}:{number}")


def propose(entry, name, number, error):
    try:
        path = _target(entry, name)
        if path.suffix.lower() not in SUFFIXES:
            return
        before = _read(path)
        text = before.decode("utf-8-sig")
        lines = text.split("\n")
        if not 1 <= number <= len(lines) or len(lines[number - 1]) > 2048:
            return
        line = lines[number - 1].removesuffix("\r")
        if not line.strip() or line.lstrip().startswith(("#", "//", "--", "/*")):
            return
        choices = list(_edits(path, Path(entry.executable).parent, text, line, number, error))
        if not choices and path.suffix.lower() in (".py", ".pyw") and game_files.FILE_ERROR.search(error):
            return _imported_asset(entry, name, number, error, text)
        if len(choices) != 1:
            return
        rule, start, old, new = choices[0]
        if not line.startswith(old, start):
            return
        lines[number - 1] = line[:start] + new + lines[number - 1][start + len(old):]
        changed = "\n".join(lines)
        if path.suffix.lower() in (".py", ".pyw"):
            ast.parse(changed)
        after = changed.encode("utf-8-sig" if before.startswith(b"\xef\xbb\xbf") else "utf-8")
        if len(after) <= MAX_SIZE:
            return Patch(name, number, rule, old, new, before, after)
    except (OSError, ValueError, SyntaxError, RecursionError, OverflowError):
        return


def _frames(entry, text):
    # Accept native and Wine Z: absolute frames only under the exact launch directory.
    # Leave foreign drive paths and unrelated files unresolved, even with a matching basename.
    directory = Path(entry.executable or "").parent.as_posix().rstrip("/")
    text = text[-96000:].replace("\\", "/")
    if directory:
        text = re.sub(r"""(?<![^\s"'(])(?:[Zz]:|file://(?:/[Zz]:)?)?""" + re.escape(directory + "/"), "", text)
    for frame in game_files.FRAME.finditer(text):
        # A path with spaces must never be shortened to its last word.
        if re.search(r"""["'],\s*line\s+""", frame[0]) and not frame[0].startswith("File"):
            continue
        if frame[0][0].isspace():
            left = text[text.rfind("\n", 0, frame.start(1)) + 1:frame.start(1)]
            if any(ch in left for ch in ('"', "'", "/")):
                continue
        yield frame


def discover(entry, chunks):
    seen = set()
    for text in chunks:
        for frame in reversed(list(_frames(entry, text))[-12:]):
            name, number = frame[1], int(frame[2])
            if (name, number) in seen:
                continue
            if len(seen) >= 8:
                return
            seen.add((name, number))
            source = frame.string
            error = source[max(0, frame.start() - 400):frame.end() + 600]
            patch = propose(entry, name, number, error)
            if patch:
                yield patch


def findings(ctx):
    if not SUPER_DEEP_READY:
        return []
    from ezgd.library.diagnose import Finding, Fix
    return [Finding("script-patch:" + p.rule, "A local script repair is available",
                    p.preview + ". This changes one reference in the installed script and keeps a private backup.",
                    .87, [p.location], Fix("script_patch", p.token, "Review script repair"))
            for p in discover(ctx.entry, game_files._session_text(ctx))]


def recurs(entry, patches, evidence):
    locations = {loc for patch in patches for loc in (patch.location, patch.trigger) if loc}
    for key in ("text", "extra"):
        text = (evidence.get(key) or "")[-96000:]
        for frame in _frames(entry, text):
            if (f"{frame[1]}:{int(frame[2])}" in locations
                    and game_files.ERROR.search(frame.string[max(0, frame.start() - 400):frame.end() + 600])):
                return True
    return False


def trial_plans(entry, evidence):
    chunks = [(evidence.get("text") or "")[-96000:], (evidence.get("extra") or "")[-96000:]]
    return list(discover(entry, chunks))


def review(entry, log, prefix, evidence, token):
    """Rebuild the edit locally. A button or a shared report cannot supply replacement code."""
    from types import SimpleNamespace
    from ezgd.library import diagnose
    if evidence:
        for patch in trial_plans(entry, evidence):
            if patch.token == token:
                return patch
        raise PatchError("The script changed. Run Diagnose again for a new preview.")
    run = diagnose.last_run(log)
    try:
        started = time.mktime(time.strptime(run.started, "%Y-%m-%d %H:%M:%S")) if run.started else 0
    except ValueError:
        started = 0
    exe = Path(entry.executable or "")
    name, engine = diagnose.engine_logs(exe, prefix, diagnose.engine_of(exe))
    if name and started and Path(name).stat().st_mtime < started - 60:
        engine = ""
    chunks = game_files._session_text(SimpleNamespace(exe=exe, everything=run.text + "\n" + engine,
                                                     run_started=started, investigated=False))
    for patch in discover(entry, chunks):
        if patch.token == token:
            return patch
    raise PatchError("The script or error changed. Run Diagnose again for a new preview.")


def _replace(entry, name, old, new):
    target = _target(entry, name)
    mode = stat.S_IMODE(target.stat().st_mode)
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".ezgd-", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(new)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temp.chmod(mode)
            if _target(entry, name) != target or _read(target) != old:
                raise PatchError("The script changed during repair. Preserved the newer file.")
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)


def backup_dir(data, entry_id):
    return data / "diagnosis" / "scripts" / str(int(entry_id))


def backups(data, entry_id):
    return sorted(backup_dir(data, entry_id).glob("*.json"), reverse=True)


class Transaction:
    """One Undo for a chain of repairs. Pending records are rolled back after an interrupted trial."""

    def __init__(self, data, entry, attempt=None):
        if any(repair_state.read(path).get("pending") for path in backups(data, entry.id)):
            raise PatchError("An interrupted repair still needs recovery. Check the script backup first.")
        self.entry = entry
        self.path = backup_dir(data, entry.id) / f"{time.time_ns()}.json"
        self.record = {"build": repair_state.build(entry), "root": str(Path(entry.executable).parent.resolve()),
                       "attempt": attempt, "pending": True, "files": {}}

    def add(self, patch):
        if repair_state.build(self.entry) != self.record["build"]:
            raise PatchError("The installation changed during the test.")
        files = self.record["files"]
        name = patch.name
        current = _read(_target(self.entry, name))
        if current != patch.before or (name in files and _hash(current) != files[name]["after"]):
            raise PatchError("The script has changed. Preserved the newer version.")
        item = files.setdefault(name, {"original": base64.b64encode(current).decode(), "hash": _hash(current)})
        item.update(previous=_hash(current), after=_hash(patch.after))
        repair_state.write(self.path, self.record)
        _replace(self.entry, name, current, patch.after)

    def keep(self):
        for name, item in self.record["files"].items():
            if _hash(_read(_target(self.entry, name))) != item["after"]:
                raise PatchError("A script changed during testing. Check the backup before continuing.")
        repair_state.write(self.path, dict(self.record, pending=False))

    def rollback(self):
        if self.path.exists():
            restore(self.path, self.entry)


def restore(path, entry):
    record = repair_state.read(path)
    if (record.get("build") != repair_state.build(entry) or not isinstance(record.get("files"), dict)
            or not 1 <= len(record["files"]) <= 10
            or record.get("root") != str(Path(entry.executable or "").parent.resolve())):
        raise PatchError("This backup belongs to another installation or build. No scripts changed.")
    restore_files = []
    preserved = []
    for name, item in record["files"].items():
        original = base64.b64decode(item["original"], validate=True)
        current = _read(_target(entry, name))
        if not 0 < len(original) <= MAX_SIZE or b"\0" in original or _hash(original) != item["hash"]:
            raise PatchError("The backup failed its integrity check.")
        if current == original:
            continue
        digest = _hash(current)
        if digest != item["after"] and not (record["pending"] and digest == item["previous"]):
            if not record["pending"]:
                raise PatchError(f"{name} was edited after the repair. Preserved it and kept the backup.")
            preserved.append(name)
            continue
        restore_files.append((name, current, original))
    for name, current, original in restore_files:
        _replace(entry, name, current, original)
    if preserved:
        raise PatchError("Preserved later edits and kept the backup for " + ", ".join(preserved))
    path.unlink()


def protected_paths(data, entry):
    """Size-based archive checks must not overwrite intentional edits or later user changes."""
    paths = set()
    for backup in backups(data, entry.id):
        record = repair_state.read(backup)
        if (record.get("root") != str(Path(entry.executable or "").parent.resolve())
                or not isinstance(record.get("files"), dict)):
            continue
        for name in record.get("files", {}):
            target = game_files.local_path(Path(record["root"]), name)
            if target:
                paths.add(target.resolve())
    return paths
