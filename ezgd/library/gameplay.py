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

    advanced: bool = False
    previous_crash: bool = False
    trends: list = field(default_factory=list)
    measured_at: float = 0
    last_activity: int = -1
    activity: str = ""
    retry_after: int = 0
    retries: int = 0
    missing_since: int | None = None
    last_devices: tuple = ()
    waiting_for_pad: bool = False

    def __post_init__(self):
        self.probe = probes.Probe(self.symptom) if self.symptom in ("controller", "online", "no_sound") else None

        self.pad = self.probe if self.symptom == "controller" else None
        if self.advanced and not self.pad:
            self.pad = probes.Probe("controller")

    def retry_controller(self, library, entry, elapsed):
        """Retry once a Steam controller is available, even after re-enumeration."""
        if not self.pad or self.pad.pad_check_failed or entry.controller_profile == "native":
            self.missing_since = None
            return
        devices = tuple(sorted(p.get("physical") or p.get("name", "") for p in self.pad.pads))
        changed = bool(self.last_devices and devices != self.last_devices)
        self.last_devices = devices
        if not devices:
            self.waiting_for_pad = True
            self.missing_since = None
            return
        if self.pad.opened:
            self.waiting_for_pad = False
            self.missing_since = None
            return
        steam = entry.controller_profile == "steam" or entry.id in getattr(library, "_pad_expected", ())
        if not steam and not (self.pad.pad_losses and any(p["virtual"] for p in self.pad.pads)):
            return
        if changed or self.waiting_for_pad:
            self.missing_since = elapsed
            self.waiting_for_pad = False
        if self.missing_since is None:
            self.missing_since = elapsed
        if elapsed - self.missing_since < 10 or elapsed < self.retry_after or self.retries >= 3:
            return
        from ezgd.library.manager import LibraryError
        self.retry_after = elapsed + 45
        layout = library.input_layout
        if layout.held or layout.watched != {entry.id}:
            return
        try:
            self.retries += 1
            library.reconnect_controller(entry.id)
        except (LibraryError, OSError):
            self.issues.add("controller-interruption")

    def stall(self, elapsed):
        if not self.advanced:
            return "freeze"
        if self.last_activity >= 0 and elapsed - self.last_activity < 45:
            return self.activity
        if re.search(r"(?i)out of (?:video )?memory|memory allocation failed", self.last_log[-4096:]):
            return "memory-pressure"
        return "freeze"

    def track(self, seconds, mb, perf):
        if self.trends and seconds < self.trends[-1][0] + 30:
            return
        fps = None
        if perf and perf.get("at", 0) > max(self.since, self.measured_at) and 0 < perf.get("fps", 0) < 2000:
            fps = perf["fps"]
            self.measured_at = perf["at"]
        self.trends.append((seconds, mb, fps))
        del self.trends[:-42]

    def trend_issues(self):
        from statistics import median
        issues = set()
        for index, key in ((1, "memory-growth"), (2, "fps-drop")):
            data = [(row[0], row[index]) for row in self.trends if row[index]]
            if len(data) < 8 or data[-1][0] - data[0][0] < 240:
                continue
            begin = median(v for _, v in data[:3])
            end = median(v for _, v in data[-3:])
            if index == 1 and end >= max(begin * 1.5, begin + 512):
                issues.add(key)
            if index == 2 and end <= begin * 0.70:
                issues.add(key)
        return issues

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
        # A known menu is excluded from play time. Keep input recovery active while waiting.
        if self.menu_at is not None and self.start is None:
            if self.advanced and self.symptom == "controller":
                self.pad.sample(set(library.game_processes(entry.id)))
                self.retry_controller(library, entry, elapsed)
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
        if self.advanced and self.symptom == "controller":
            self.retry_controller(library, entry, elapsed)
        if self.advanced and self.start is not None:
            if self.pad and self.pad is not self.probe:
                self.pad.sample(pids)
            if not self.trends or self.seconds >= self.trends[-1][0] + 30:
                perf = None
                try:
                    log = probes.newest_log(library.measure_dir(entry.id))
                    if log and (stamp := log.stat().st_mtime) > max(self.since, self.measured_at):
                        perf = probes.read_log(log)
                        if perf:
                            perf["at"] = stamp
                except (OSError, ValueError, IndexError):
                    pass
                self.track(self.seconds, rss // 1024, perf)
        self.peak_mb = max(self.peak_mb, rss // 1024)
        return self.seconds >= WINDOW

    def observe(self, text, elapsed=None):
        if self.advanced and elapsed is not None:
            for line in reversed(text[-2048:].splitlines()):
                if line in self.last_log[-4096:]:
                    continue
                if re.search(r"(?i)compil.*shader|shader.*compil|building.*pipeline", line):
                    self.activity, self.last_activity = "shader-compilation", elapsed
                    break
                if re.search(r"(?i)(?:loading|streaming|preparing).*\d+\s*%", line):
                    self.activity, self.last_activity = "loading-progress", elapsed
                    break
        self.last_log = text
        if elapsed is not None and ENTERED.search(text):
            self.entered(elapsed, "game")
        elif elapsed is not None and self.menu_at is None and self.start is None and re.search(
                r"\bmain[ _]?menu\b", text, re.I):
            self.menu_at = elapsed
            self.timer = "menu"
        if self.advanced:
            for issue, pattern in (
                ("save-write", r"(?:failed to (?:write|create) (?:a )?save|savegame write failed|autosave failed)"),
                ("video-playback", r"(?:cutscene|movieplayer|video decoder).{0,80}(?:failed|unsupported codec)"),
                ("level-load", r"(?:failed to (?:stream|load) (?:level|map|scene)|loadmap failure)"),
                ("device-lost", r"(?:dxgi_error_device_(?:removed|hung|reset)|vk_error_device_lost)"),
            ):
                if re.search(pattern, text[-8192:], re.I):
                    self.issues.add(issue)
        if SAVE_ERROR.search(text):
            self.issues.add("save-load")
        if self.symptom == "online" and JOIN_ERROR.search(text):
            self.issues.add("join-failed")

    def result(self, ended=False, crashed=False):
        issues = set(self.issues)
        if self.advanced:
            issues.update(self.trend_issues())
            if self.pad and self.pad.pad_losses:
                issues.add("controller-interruption")
            if crashed and self.previous_crash:
                issues.add("recurring-crash")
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
                "disconnects": self.pad.pad_losses if self.pad else 0,
                **({"trend": self.trends, "controller_retries": self.retries} if self.advanced else {}),
                "connections": self.probe.connections if self.probe else 0}


def describe(result):
    timing = {"launch": "from launch (gameplay start unavailable)", "game": "from game activity",
              "menu": "of confirmed gameplay (menu only)", "player": "from your gameplay marker"}.get(result.get("timer"), "")
    verdict = ", ".join(issue.replace("-", " ") for issue in result.get("issues", [])) or ("No failure observed" if result.get("samples")
                                                       else "Ended before sampling")
    return (f"Play check · {result.get('seconds', 0)}s {timing} · {verdict} · "
            f"peak process memory {result.get('peak_mb', 0)} MB")


def next_symptom(issues):
    for symptom, causes in (
            ("load_save", {"save-load", "save-load-suspected"}),
            ("loading", {"level-load"}),
            ("black_screen", {"video-playback"}),
            ("crash_later", {"crash", "recurring-crash", "freeze", "device-lost", "save-write"}),
            ("controller", {"controller-interruption", "lost-handle", "doubled", "disconnected"}),
            ("slow", {"fps-drop", "memory-growth", "memory-pressure"}),
            ("no_sound", {"silent", "no-stream", "muted-stream", "other-output"}),
            ("online", {"join-failed"})):
        if causes.intersection(issues):
            return symptom
    return ""
