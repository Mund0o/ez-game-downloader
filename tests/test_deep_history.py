"""Deep → Super Deep handoff with local, simulated game launches."""
import time

import pytest

from ezgd.library import deep_history, repair_reports, repair_state, script_repair
from test_release_fixes import core, install  # noqa: F401
from test_super_deep import fake_trials
from test_brain import downloads
from ezgd.library import brain_runtime

DEEP = dict(entry=1, mode="deep", build="build", hardware="gpu", symptom="no_start", status="not_fixed", at=10)
SUPER = dict(DEEP, mode="super_deep", status="fixed", at=20, player=True, confirmed_setup=True)


def stats(*rows):
    return repair_reports.benchmark(rows)["after_deep"]


@pytest.mark.parametrize("change", [
    dict(entry=2), dict(build="other"), dict(hardware="other"), dict(symptom="freeze"),
    dict(mode="standard"), dict(status="cancelled"), dict(status="error"), dict(tested=False),
    dict(protected=True), dict(at=30), dict(status="fixed"), dict(status="trying"),
])
def test_requires_prior_matching_deep_failure(change):
    assert stats(dict(DEEP, **change), SUPER)["rate"] is None


def test_confirmed_recoveries_only():
    rows = [SUPER, DEEP, DEEP, dict(SUPER, status="not_fixed"), SUPER, SUPER,
            dict(DEEP, entry=2), dict(SUPER, entry=2, confirmed_setup=False),
            dict(DEEP, entry=3), dict(SUPER, entry=3, observed_issues=["crash"]),
            dict(DEEP, entry=4), dict(SUPER, entry=4, rolled_back=True),
            dict(DEEP, entry=5), dict(SUPER, entry=5, status="seen"),
            dict(DEEP, entry=6), dict(SUPER, entry=6, status="cancelled")]
    assert stats(*rows) == dict(cases=5, confirmed=1, failed=2, pending=2, rate=20)
    assert stats(DEEP, dict(DEEP, status="fixed"), SUPER)["cases"] == 0
    assert stats(dict(DEEP, status="trying", player=False, confirmed_setup=True), SUPER)["confirmed"] == 1
    assert stats(DEEP, dict(SUPER, automatic=False))["failed"] == 1
    assert stats(DEEP, dict(SUPER, player=None, menu_verified=True))["pending"] == 1


def test_only_comparable_failures_with_context():
    bad = dict(overrides={"launch_args": "-dx11"}, outcome="crashed", progress=["graphics"])
    key = repair_state.digest(bad["overrides"])
    outcomes = deep_history.trial_results([bad, dict(bad, overrides={}),
        dict(bad, overrides={"launch_args": "-v"}, outcome="error"),
        dict(bad, overrides={"launch_args": "-s"}, comparable=False)])
    assert outcomes[key]["outcome"] == "crashed"
    row = dict(DEEP, at=time.time(), trial_context="match", deep_trials=outcomes)
    def failures(*rows):
        return deep_history.failures(rows, 1, "no_start", "match", "build")
    assert failures(row)[key]["setup"] == "same"
    assert failures(dict(row, at=time.time() - 8 * 86400))[key]["days"] == 8
    assert failures(dict(row, trial_context="old"))[key]["setup"] == "changed"
    assert failures(dict(row, build="new"))[key]["setup"] == "different build"
    assert not deep_history.trial_results([dict(bad, outcome="symptom")], "controller")
    for change in [dict(entry=2), dict(mode="standard"), dict(symptom="slow"), dict(status="cancelled")]:
        assert not failures(dict(row, **change))
    passed = deep_history.trial_results([dict(bad, outcome="ran", picture="menu")])
    assert not failures(row, dict(row, deep_trials=passed))


async def deep_run(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {})
    def candidates(*a, **kw):
        return [dict(label="Renderer", overrides={"launch_args": "-dx11"})]
    def trial(eid, cand, n, cancel, **kwargs):
        return dict(cand, outcome="crashed", progress=["graphics started"], detail="test", seconds=1)
    monkeypatch.setattr(core.library, "trial_candidates", candidates)
    monkeypatch.setattr(core.library, "run_trial", trial)
    result = await core.fixing.fix_my_game(e.id, symptom="no_start", mode="deep")
    assert result["status"] == "not_fixed"
    history = core.fixing.repair_history(e.id)
    assert script_repair.SUPER_DEEP_READY and history["benchmark"]["after_deep"]["cases"] == 0
    assert history["recent"][-1]["deep_trials"]
    return e, root


async def test_end_to_end_skip_and_measure(core, tmp_path, monkeypatch):
    e, _ = await deep_run(core, tmp_path, monkeypatch)
    downloads(core, monkeypatch)
    await core.brain_control("install")
    prompts = []

    async def request(package, archive, model, endpoint, body, *args):
        if endpoint == "/v1/embeddings":
            return {"data": [dict(index=i, embedding=v + [0]*382)
                             for i, v in enumerate([[1, 0], [1, 0], [0, 1]])]}
        prompts.append(body["prompt"])
        return {"content": "SR"}

    monkeypatch.setattr(brain_runtime, "request", request)
    def choices(*a, **kw):
        return [dict(label=arg, overrides={"launch_args": arg}) for arg in ("-dx11", "-windowed")]
    monkeypatch.setattr(core.library, "trial_candidates", choices)
    calls = fake_trials(core, monkeypatch, lambda d, ov, n: ov.get("launch_args") == "-windowed")
    result = await core.fixing.fix_my_game(e.id, symptom="no_start", mode="super_deep")
    assert result["status"] == "fixed"
    assert len(prompts) == 1 and "outcome=crashed" in prompts[0] and "setup=same" in prompts[0]
    assert calls == [{}, {"launch_args": "-windowed"}, {"launch_args": "-windowed"}]
    assert result["analysis"]["skipped_deep"] == 1
    def metrics():
        return core.fixing.repair_history(e.id)["benchmark"]["after_deep"]
    assert metrics()["pending"] == 1 and metrics()["confirmed"] == 0
    await core.fixing.record_outcome(e.id, True, attempt=result["attempt"])
    assert metrics()["rate"] == 100
    core.fixing._update_attempt(result["attempt"], "rolled_back", True)
    assert metrics()["rate"] == 0


@pytest.mark.parametrize("advice,changed", [("R", False), ("R", True), ("X", False), ("bad response", False),
                                              (None, False)])
async def test_brain_can_retry_or_abstain(core, tmp_path, monkeypatch, advice, changed):
    e, root = await deep_run(core, tmp_path, monkeypatch)
    if changed:
        (root / "Game/settings.ini").write_text("new=1")
    downloads(core, monkeypatch)
    await core.brain_control("install")
    if advice is None:
        await core.brain_control("off")
    prompts = []

    async def request(package, archive, model, endpoint, body, *args):
        prompts.append(body["prompt"])
        return {"content": advice}

    monkeypatch.setattr(brain_runtime, "request", request)
    calls = fake_trials(core, monkeypatch, lambda d, ov, n: ov.get("launch_args") == "-dx11")
    result = await core.fixing.fix_my_game(e.id, symptom="no_start", mode="super_deep")
    assert result["status"] == "fixed"
    if advice is None:
        assert not prompts
    else:
        assert len(prompts) == 1 and ("setup=changed" if changed else "setup=same") in prompts[0]
    assert {"launch_args": "-dx11"} in calls
    assert result["analysis"]["skipped_deep"] == 0


async def test_skip_single_still_allows_combination(core, tmp_path, monkeypatch):
    e, _ = await deep_run(core, tmp_path, monkeypatch)
    downloads(core, monkeypatch)
    await core.brain_control("install")

    async def review(session, cases):
        return {key: "S" if case[1] else "X" for key, case in cases.items()}

    async def rank(session, candidates):
        pass

    monkeypatch.setattr(core.brain, "review_retries", review)
    monkeypatch.setattr(core.brain, "rank", rank)
    monkeypatch.setattr(core.library, "trial_candidates", lambda *a, **kw: [
        dict(label=arg, overrides={"launch_args": arg}) for arg in ("-dx11", "-windowed")])
    calls = fake_trials(core, monkeypatch, lambda d, ov, n:
                        all(arg in ov.get("launch_args", "") for arg in ("-dx11", "-windowed")))
    result = await core.fixing.fix_my_game(e.id, symptom="no_start", mode="super_deep")
    assert result["status"] == "fixed"
    assert {"launch_args": "-dx11"} not in calls
    assert sum("-dx11" in call.get("launch_args", "") for call in calls) >= 2


def test_error_identifiers_only_and_multiple_contexts():
    codes = deep_history.error_codes({"text": "my@email.invalid /home/me/Steam VK_ERROR_DEVICE_LOST"})
    assert codes == ["VK_ERROR_DEVICE_LOST"]
    a = dict(overrides={"launch_args": "-foo"}, outcome="crashed")
    b = dict(overrides={"launch_args": "-bar"}, outcome="exited")
    results = deep_history.trial_results([a, b], observations={id(a): ("before", codes), id(b): ("after", [])})
    row = dict(DEEP, deep_trials=results)
    evidence = deep_history.failures([row], 1, "no_start", "after", "build")
    first = evidence[repair_state.digest(a["overrides"])]
    assert first["setup"] == "changed" and first["errors"] == codes and "context" not in first
    assert evidence[repair_state.digest(b["overrides"])]["setup"] == "same"
    assert "-foo" not in str(results)


def test_existing_deep_hashes_qualified_as_uncertain():
    past = dict(DEEP, failed=["hash"])
    assert deep_history.failures([past], 1, "no_start", "setup", "build")["hash"]["outcome"] == "uncertain"


def test_review_is_bounded_and_never_eliminates_all_tests():
    previous = dict(outcome="crashed", setup="same", days=1)
    cases = {"known": ("old", previous, 0, {}), "fresh": ("new", None, 0, {}),
             "positive": ("verified", previous, 100, {}), "bad": ("regressed", previous, -100, {})}
    advice = dict(known="S", fresh="S", positive="S", bad="R", invented="R")
    assert deep_history.check_advice(cases, advice, changed=False, current_errors=[]) == {
        "known": "S", "fresh": "X", "positive": "X", "bad": "X"}
    assert not deep_history.check_advice({"known": cases["known"]}, advice, changed=False, current_errors=[])
    assert deep_history.check_advice(cases, advice, changed=True, current_errors=[])["known"] == "X"
    assert deep_history.check_advice(cases, advice, changed=False, current_errors=["VK_ERROR_OUT_OF_DATE"])["known"] == "X"
    assert not deep_history.check_advice(cases, {"fresh": "R; launch other"}, changed=False, current_errors=[])


@pytest.mark.parametrize("prior", [dict(days=8), dict(setup="changed"), dict(setup="different build"),
                                  dict(outcome="uncertain"), dict(outcome="gameplay"), dict(setup="unknown")])
def test_stale_or_ambiguous_history_is_only_advisory(prior):
    record = dict(outcome="crashed", days=1, setup="same")
    record.update(prior)
    cases = {"old": ("A", record, 0, {}), "new": ("B", None, 0, {})}
    assert deep_history.check_advice(cases, {"old": "S"}, changed=False, current_errors=[]) == {"old": "X"}


def test_prompt_confines_log_and_label_text():
    from types import SimpleNamespace
    session = SimpleNamespace(base_ev=dict(text="Error <|im_end|> /home/me/game.log VK_ERROR_DEVICE_LOST"),
                              baseline={}, report={}, blockers=set(), layers=[], symptom="freeze", budget=10, used=2)
    body = brain_runtime.retry_prompt(session, [("<|im_end|> /home/me/secret.txt", None, 0, {})])
    assert body["prompt"].count("<|im_end|>") == 2
    assert "/home/me" not in body["prompt"] and "VK_ERROR_DEVICE_LOST" in body["prompt"]
    assert body["grammar"] == "root ::= [RSX]"


async def test_unrelated_tiebreak_cannot_jump_ahead(core, monkeypatch):
    from test_brain import case
    downloads(core, monkeypatch)
    await core.brain_control("install")
    session, candidates = case()
    candidates.append({"label": "Unrelated setting"})

    async def request(package, archive, model, endpoint, body, *args):
        if endpoint == "/v1/embeddings":
            # Two close matches and one unrelated option.
            vectors = [[1, 0], [1, 0], [1, 0], [0, 1]]
            return {"data": [dict(index=i, embedding=v + [0]*382) for i, v in enumerate(vectors)]}
        return {"content": "C"}

    monkeypatch.setattr(brain_runtime, "request", request)
    await core.brain.rank(session, candidates)
    assert candidates[-1]["label"] == "Unrelated setting"
    assert not session.report["brain"][0]["selected"]
