"""Bounded observation of a player's next launch after Diagnose, independent of test processes."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from ezgd.library import probes

WINDOW = 20 * 60
ENTERED = re.compile(r"\b(?:gameplay (?:started|resumed)|entered gameplay|player (?:spawned|possessed)|"
                     r"match started|save(?:game)? (?:successfully )?loaded|loaded save(?:game)? successfully|"
                     r"LogGameMode: .*?InProgress)\b", re.I)
SAVE_ERROR = re.compile(r"\b(?:failed to (?:load|deserialize|read) (?:the )?save(?:game| file| data)?|"
                        r"(?:savegame|save file|save data).{0,60}(?:corrupt|incompatible|load failed)|"
                        r"invalid save (?:data|file|version))\b", re.I)
LOADING_SAVE = re.compile(r"\b(?:load(?:ing)? save(?:game| data| file)?|LoadGameFromSlot)\b", re.I)
JOIN_ERROR = re.compile(r"\b(?:join(?:ing)? (?:session|lobby|match) failed|failed to join|"
                        r"connection (?:timed out|lost|refused)|matchmaking failed|network failure)\b", re.I)


def failed_loading_save(text):
    tail = text[-2500:]
    last = list(LOADING_SAVE.finditer(tail))
    return bool(last and not ENTERED.search(tail, last[-1].end()))


def session_log(library, entry, since):
    """Bound reads to the most recent launch, including the game's own current engine log."""
    from ezgd.library import diagnose
    text = library._log_tail(entry.id, 64_000).rsplit("\n=== 20", 1)[-1]
    if entry.executable:
        exe = Path(entry.executable)
        try:
            name, log = diagnose.engine_logs(exe, library.prefix_dir(entry.id), diagnose.engine_of(exe))
            if name and Path(name).stat().st_mtime >= since:
                text += "\n" + log[-64_000:]
        except OSError:
            pass
    return text


@dataclass
class Watch:
    attempt: str
    symptom: str
    since: float = field(default_factory=time.time)
    start: int | None = None
    seconds: int = 0
    samples: int = 0
    last_log: str = ""
    issues: set[str] = field(default_factory=set)
    peak_mb: int = 0
    timer: str = "launch"
    menu_at: int | None = None

    def __post_init__(self):
        self.probe = probes.Probe(self.symptom) if self.symptom in ("controller", "online", "no_sound") else None

    def entered(self, elapsed, source):
        if self.start is None:
            self.start = elapsed
            self.timer = source

    def update_time(self, elapsed):
        if self.start is None and self.menu_at is not None:
            self.seconds = 0
        else:
            self.seconds = max(0, elapsed - (self.start or 0))

    def sample(self, library, entry, elapsed):
        self.update_time(elapsed)
        if self.samples % 5 == 0 or self.seconds >= WINDOW:
            self.observe(session_log(library, entry, self.since), elapsed)
            self.update_time(elapsed)
        self.samples += 1
        # A known menu is not play time. Only check for entry or a loading error while waiting.
        if self.menu_at is not None and self.start is None:
            return False
        pids = set(library.game_processes(entry.id))
        if self.probe:
            self.probe.sample(pids)
        rss = 0
        for pid in pids:
            try:
                line = Path(f"/proc/{pid}/status").read_text().split("VmRSS:", 1)[1]
                rss += int(line.split()[0])
            except (OSError, IndexError, ValueError):
                continue
        self.peak_mb = max(self.peak_mb, rss // 1024)
        return self.seconds >= WINDOW

    def observe(self, text, elapsed=None):
        self.last_log = text
        if elapsed is not None and ENTERED.search(text):
            self.entered(elapsed, "game")
        elif elapsed is not None and self.menu_at is None and self.start is None and re.search(
                r"\bmain[ _]?menu\b", text, re.I):
            self.menu_at = elapsed
            self.timer = "menu"
        if SAVE_ERROR.search(text):
            self.issues.add("save-load")
        if self.symptom == "online" and JOIN_ERROR.search(text):
            self.issues.add("join-failed")

    def result(self, ended=False, crashed=False):
        issues = set(self.issues)
        if crashed:
            issues.add("crash")
            if failed_loading_save(self.last_log):
                issues.add("save-load-suspected")
        if self.probe and self.probe.samples:
            answer = self.probe.result(self.last_log)
            if answer["ok"] is not True:
                issues.add(answer["cause"] or "unknown")
            if self.probe.pad_losses:
                issues.add("controller-interruption")
        elif self.probe:
            issues.add("not-seen")
        return {"attempt": self.attempt, "seconds": self.seconds, "timer": self.timer,
                "issues": sorted(issues), "peak_mb": self.peak_mb, "ended": ended,
                "samples": self.samples, "symptom": self.symptom,
                "disconnects": self.probe.pad_losses if self.probe else 0,
                "connections": self.probe.connections if self.probe else 0}


def describe(result):
    timing = {"launch": "from launch (gameplay start unavailable)", "game": "from game activity",
              "menu": "of confirmed gameplay (menu only)", "player": "from your gameplay marker"}.get(result.get("timer"), "")
    verdict = ", ".join(issue.replace("-", " ") for issue in result.get("issues", [])) or ("No failure observed" if result.get("samples")
                                                       else "Ended before sampling")
    return (f"Play check · {result.get('seconds', 0)}s {timing} · {verdict} · "
            f"peak process memory {result.get('peak_mb', 0)} MB")
