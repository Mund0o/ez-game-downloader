"""Read a small, local Python call chain. Never import or evaluate the game's modules."""
from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import re

from ezgd.library import repair_state, script_repair as sr

ERROR = re.compile(r"(?m)^(ZeroDivisionError|IndexError|AttributeError|FileNotFoundError): [^\n]{1,300}$")
PYTHON_FRAME = re.compile(r"""(?m)^[ \t]*(File[ \t]+(["'])([^\r\n]+?)\2,[ \t]*line[ \t]+\d+\b[^\n]*)""")
PATHLIB = re.compile(r"/usr/lib/python3\.\d+/pathlib(?:/[_a-z]+)?\.py")
PROTECTED = re.compile(r"(?i)save|profile|password|credential|account|token|login|network|socket|"
                       r"drm|launcher|billing|\beac\b|auth|crypto|steam|payment|license|purchase|cheat|battleye|security|anti.?tamper|"
                       r"updat|install|bootstrap|sitecustomize|usercustomize|unlock|permission|entitlement")


@dataclass(frozen=True)
class Frame:
    name: str
    number: int
    function: str
    imports: tuple
    values: tuple
    calls: tuple
    source_hash: str
    statement: str


@dataclass(frozen=True)
class Trace:
    frames: tuple[Frame, ...]
    error: str
    message: str

    @property
    def key(self):
        return repair_state.digest([self.message, [(f.name, f.number, f.source_hash) for f in self.frames]])

    @property
    def leaf(self):
        return self.frames[-1]


def identifier(name):
    return isinstance(name, str) and bool(re.fullmatch("[a-zA-Z][a-zA-Z0-9_]{0,39}", name)
                                         and not PROTECTED.search(name))


def literal(node, values):
    if isinstance(node, ast.Constant) and type(node.value) is int and abs(node.value) <= 1000000:
        return node.value
    if isinstance(node, ast.Name) and identifier(node.id):
        return values.get(node.id)
    if isinstance(node, (ast.List, ast.Tuple)) and 0 < len(node.elts) <= 32:
        items = tuple(literal(n, values) for n in node.elts)
        if all(type(n) is int for n in items):
            return items


def read_module(entry, name):
    if not name.endswith((".py", ".pyw")) or PROTECTED.search(name):
        raise ValueError("Unsupported source")
    raw = sr._read(sr._target(entry, name))
    if len(raw) > 96000 or max(map(len, raw.split(b"\n"))) > 1024:
        raise ValueError("Source exceeds analysis limits")
    if any(re.search(br"coding[:=]", line) for line in raw.splitlines()[:2]):
        raise ValueError("Explicit source encoding")
    text = raw.decode("utf-8-sig")
    tree = ast.parse(text)
    if sum(1 for _ in ast.walk(tree)) > 12000:
        raise ValueError("Too many nodes")
    return raw, tree


def read_frame(entry, name, line, caller):
    raw, tree = read_module(entry, name)
    scopes = [fn for fn in tree.body if isinstance(fn, ast.FunctionDef) and fn.lineno < line <= fn.end_lineno]
    fn = scopes[0] if len(scopes) == 1 else None
    body = fn.body if fn else tree.body
    sites = [node for node in body if node.lineno == node.end_lineno == line]
    if len(sites) != 1:
        raise ValueError("Ambiguous statement")
    site = sites[0]
    if any(isinstance(n, ast.Name) and PROTECTED.search(n.id)
           or isinstance(n, ast.Attribute) and PROTECTED.search(n.attr) for n in ast.walk(site)):
        raise ValueError("Protected operation")
    values, imports = {}, []
    for node in tree.body:
        if node.lineno >= line:
            break
        if isinstance(node, ast.ImportFrom) and not node.level and node.module:
            imports.extend((a.asname or a.name, node.module, a.name) for a in node.names)
        if isinstance(node, ast.Import):
            imports.extend((a.asname or a.name, a.name, "") for a in node.names)
    if fn:
        if not identifier(fn.name) or fn.decorator_list or fn.args.vararg or fn.args.kwarg:
            raise ValueError("Unsupported function")
        if caller:
            module = Path(name).with_suffix("").as_posix().replace("/", ".")
            aliases = {alias if target else alias + "." + fn.name for alias, mod, target in caller.imports
                       if mod in (module, Path(name).stem) and target in ("", fn.name)}
            if caller.name == name:
                aliases.add(fn.name)
            matches = [args for label, args in caller.calls if label in aliases]
            params = fn.args.posonlyargs + fn.args.args
            if len(matches) == 1 and len(matches[0]) == len(params):
                values.update((p.arg, v) for p, v in zip(params, matches[0]) if type(v) is int)
    for node in body[:body.index(site)]:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target = node.targets[0].id
            value = literal(node.value, values)
            if identifier(target) and value is not None:
                values[target] = value
            else:
                values.pop(target, None)
        elif isinstance(node, ast.FunctionDef):
            values.pop(node.name, None)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    values.clear()
                values.pop(alias.asname or alias.name.split(".")[0], None)
        else:
            values.clear()
    calls = []
    for call in ast.walk(site):
        if isinstance(call, ast.Call) and not call.keywords and len(call.args) <= 8:
            calls.append((ast.unparse(call.func), tuple(literal(arg, values) for arg in call.args)))
    return Frame(name, line, fn.name if fn else "", tuple(imports[:48]), tuple(values.items())[-32:],
                 tuple(calls[:8]), sr._hash(raw), ast.unparse(site))


def trace(entry, evidence):
    traces = {}
    try:
        for field in ("text", "extra"):
            text = (evidence.get(field) or "")[-96000:].replace("\r\n", "\n")
            block = text.rsplit("Traceback (most recent call last):", 1)[-1]
            errors = list(ERROR.finditer(block))
            if not errors:
                continue
            if len(errors) != 1:
                return
            err = errors[0]
            frames = list(PYTHON_FRAME.finditer(block[:err.start()]))
            if not frames:
                continue
            if len(frames) > 8:
                return
            chain = []
            in_pathlib = False
            for frame in frames:
                # Never silently drop a foreign leaf and blame the last local caller.
                if err[1] == "FileNotFoundError" and chain and PATHLIB.fullmatch(frame[3]):
                    in_pathlib = True
                    continue
                match = next(sr._frames(entry, frame[1]), None)
                if in_pathlib or not match or match.start() != 0 or not match[0].startswith("File"):
                    return
                chain.append(read_frame(entry, match[1], int(match[2]), chain[-1] if chain else None))
            result = Trace(tuple(chain), err[1], err[0])
            traces[result.key] = result
        if len(traces) == 1:
            return next(iter(traces.values()))
    except (ValueError, OSError, SyntaxError, RecursionError, OverflowError):
        return
