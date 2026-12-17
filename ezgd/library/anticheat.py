"""Classify explicit anti-cheat failures in this launch. File presence is not a verdict."""
import re

_NAME = re.compile(r"(?i)\b(?:easy[ _-]?anti[ _-]?cheat(?:_eos)?|EAC|BattlEye|BEService|anti[ -]?cheat)\b")
_NEGATIVE = re.compile(r"(?i)\b(?:fail(?:ed|ure|s)?|error(?:\s+code)?|missing|not (?:installed|found|running|initialized|supported)|"
                       r"unsupported|denied|blocked|refused|incompatible|requires? windows|timed? out|kicked|unable to|could not)\b")
_OK = re.compile(r"(?i)\b(?:success(?:ful(?:ly)?)?|initialized successfully|initialization complete|"
                 r"service started|authentication complete|no errors?|error(?: code)?[ :=]+(?:0|0x0+)\b)")
_OS = re.compile(r"(?i)\b(?:linux|proton|wine|unsupported (?:os|operating system|platform)|platform (?:is )?not supported|requires? windows|windows.only)\b")
_AUTH = re.compile(r"(?i)\b(?:login|authentication|session|credentials|ticket|token|sign.in|connection|network|server|timed? out)\b")
_MISSING = re.compile(r"(?i)\b(?:runtime|service|client|install(?:ed|ation)?|not found|missing|initializ\w*)\b")
_OFFLINE = re.compile(r"(?i)\b(?:official|supported|select|choose|offers?)\b.{0,60}\boffline mode\b")


def mentioned(text):
    """Stricter eligibility check for generated edits, separate from diagnosing failures."""
    return bool(_NAME.search(text) or re.search(r"(?i)easyanticheat|battleye|beservice|start_protected_game", text))


def classify(text):
    latest = {}
    tail = text[-256000:]
    for line in tail.splitlines():
        m = _NAME.search(line)
        if not m:
            continue
        vendor = m[0].lower()
        name = ("BattlEye" if vendor.startswith(("be", "battle")) else
                "Easy Anti-Cheat" if vendor.startswith(("eac", "easy")) else "Anti-cheat")
        part = line[max(0, m.start() - 70):m.end() + 180]
        if _OK.search(part):
            latest.pop(name, None)
            continue
        if re.search(r"(?i)\b(?:initialized|connected|loaded|authenticated|started)\b", part) and not _NEGATIVE.search(part):
            latest.pop(name, None)
            continue
        if not _NEGATIVE.search(part):
            continue
        if _OS.search(part) and re.search(r"(?i)unsupported|not supported|denied|blocked|refused|incompatible|requires? windows|windows.only", part):
            kind = "unsupported"
        elif _AUTH.search(part):
            kind = "authentication"
        elif _MISSING.search(part):
            kind = "runtime"
        elif re.search(r"(?i)\b(?:failed|failure|denied|blocked|refused|kicked|error(?: code)?[ :=]+\d+)\b", part):
            kind = "failure"
        else:
            continue
        latest[name] = (kind, name, part.strip())
    if latest:
        kind, name, evidence = max(latest.values(), key=lambda row: row[0] == "unsupported")
        return kind, name, evidence, bool(_OFFLINE.search(tail))


def advice(result):
    kind, name, _, offline = result
    if kind == "unsupported":
        message = "The log reports a platform restriction. Check whether the publisher supports Proton for this mode."
    elif kind == "authentication":
        message = "Check the service status and your connection, then sign in again through the official launcher."
    elif kind == "runtime":
        runtime = {"BattlEye": "Proton BattlEye Runtime", "Easy Anti-Cheat": "Proton EasyAntiCheat Runtime"}.get(name)
        message = ("Verify the game files through the official launcher. "
                   + (f"For Steam games supporting Proton, check {runtime} under Library → Tools."
                      if runtime else "Check the publisher’s instructions for its required runtime."))
    else:
        message = "Verify the game files and check the publisher’s support information for this error."
    if offline:
        message += " The game mentions an offline mode. Use its official menu if available."
    return message


def blocker(findings):
    return next((f for f in findings if (f.get("key") or "").startswith("anticheat:")), None)
