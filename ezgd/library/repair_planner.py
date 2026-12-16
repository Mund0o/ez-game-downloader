"""Decisions shared between automatic diagnosis, trial selection and follow-up."""
from __future__ import annotations

from itertools import combinations
from pathlib import Path

from ezgd.library import repair_state, repairs


def symptom_for(findings, trial=None):
    """Only infer specific symptoms when the first run or a finding supports them."""
    if trial:
        picture = trial.get("picture")
        if picture in ("loading", "black", "frozen"):
            return {"black": "black_screen", "loading": "loading", "frozen": "freeze"}[picture]
    for finding in findings:
        key = finding.get("key", "")
        if key in ("save-load", "save-load-suspected"):
            return "load_save"
        if key in ("no-exe", "wrong-exe", "prefix-incomplete") or key.startswith("missing-dll:"):
            return "no_start"
    return ""


def triples(results):
    """Use at most three distinct changes with evidence of startup progress."""
    from ezgd.library.manager import merge_overrides
    singles = []
    seen = [r.get("overrides") for r in results]
    for r in results:
        if (r.get("combined") or r.get("rejected") or not r.get("comparable", True)
                or not r.get("overrides") or r.get("outcome") not in ("crashed", "exited", "symptom")
                or not r.get("progress") or r["overrides"] in [s["overrides"] for s in singles]):
            continue
        singles.append(r)
    singles.sort(key=lambda r: len(r["progress"]), reverse=True)
    out = []
    for a, b, c in combinations(singles[:6], 3):
        pair = merge_overrides(a["overrides"], b["overrides"])
        merged = merge_overrides(pair, c["overrides"]) if pair else None
        if not merged or merged in seen:
            continue
        seen.append(merged)
        out.append(dict(label=" + ".join(r["label"] for r in (a, b, c)), overrides=merged,
                        combined=True, why="Each change reached a startup milestone. Testing them together."))
        if len(out) == 3:
            break
    return out


def pattern(entry, symptom, findings):
    """Only exchange votes for locally generated choices, never another game's paths or flags."""
    from ezgd.library.diagnose import engine_of
    engine = engine_of(Path(entry.executable)) if entry.executable else None
    keys = sorted({f["key"] for f in findings if f.get("confidence", 0) >= .6})[:4]
    if not engine or not (symptom or keys):
        return ""
    return repair_state.digest([engine, symptom, keys, repair_state.hardware()])


def prior_setup(profiles, key, findings, entry, symptom):
    if key in profiles:
        return profiles[key], "Player-verified setup for this game version"
    if any(f.get("key", "").startswith("regression") for f in findings):
        older = [p for p in profiles.values() if p.get("symptom") == symptom
                 and p.get("settings", {}).get("executable") == entry.executable
                 and p.get("install") == entry.added_at]
        if older:
            return max(older, key=lambda p: p["at"]), "Test your verified setup from before this update"
    return None, ""


def confidence(verdict, runs):
    """Evidence levels describe coverage, never a predicted probability."""
    if verdict["status"] in ("cancelled", "error"):
        return "Incomplete check"
    if verdict["status"] in ("trying", "fixed"):
        wins = [r for r in runs if repairs.passed(r)]
        if len(wins) >= 2 and wins[-1].get("overrides") == wins[-2].get("overrides"):
            menu = all(r.get("picture") == "menu" for r in wins[-2:])
            return ("Menu reached twice" if menu else "Two startup checks passed") + " · real play pending"
        return "Provisional change · awaiting real play"
    if verdict["status"] == "changed":
        return "Changes applied · launch unverified"
    return "Original problem remains unverified"


def strategy(candidate):
    if candidate.get("combined"):
        return ""
    ov = candidate["overrides"]
    if set(ov) == {"proton_version"}:
        return "proton"
    return (candidate.get("gen_id") or "").split(":")[0]


def failure(run):
    if (not run.get("comparable", True) or run.get("outcome") not in ("crashed", "exited", "symptom")
            or not (run.get("probe") or {}).get("cause") and run.get("exit_code") is None):
        return None
    return (run["outcome"], run.get("exit_code"), (run.get("probe") or {}).get("cause"),
            run.get("picture"), tuple(run.get("progress") or []))


def rank_generated(generated, rows, pattern):
    """Only reuse a trial ID which this game generated independently."""
    votes = {}
    for row in rows:
        gid = row.get("generator")
        if not gid or row.get("pattern") != pattern or row.get("confirmed_setup") is False:
            continue
        outcome = row.get("player")
        if outcome is None and row.get("automatic") is False:
            outcome = False
        if outcome is None and row.get("play_verified") and not row.get("observed_issues"):
            outcome = True
        if isinstance(outcome, bool):
            votes.setdefault(gid, {})[row.get("entry")] = 1 if outcome else -1

    def ranked(item):
        outcomes = votes.get(item.get("gen_id"), {})
        if not outcomes:
            return item
        score = sum(outcomes.values()) / (len(outcomes) + 2)
        return dict(item, effectiveness=score, verified_games=len(outcomes))

    return sorted(map(ranked, generated), key=lambda item: -item.get("effectiveness", 0))
