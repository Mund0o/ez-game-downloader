"""A stand-in for the core, for testing one of its parts alone."""

from types import SimpleNamespace


def stand_in(data, **parts):
    """The smallest core a part works with; its files go to ``data``. ``parts``: what this test needs more."""
    core = SimpleNamespace(**{
        "paths": SimpleNamespace(data=data, logs=data), "emit": lambda *a: None, "_soon": lambda coro: coro.close(),
        "settings": SimpleNamespace(settings=SimpleNamespace(crash_reports=False)),
        "_attempt": None, "_state_file": lambda entry_id, kind: data / f"{kind}-{entry_id}.json", **parts})
    core.fixing = core.investigator = core
    return core
