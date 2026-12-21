"""Progress of one run, step by step, for the admin's stepper.

The pipeline calls `Progress.step(...)` as it goes; the snapshot (a plain dict) is handed to a sink,
which on Modal writes it to a shared Dict keyed by the job id, so GET /jobs/{id} can show it while
the job runs. Writes are throttled; a change of step is always written at once.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

# The steps, in order. "model" runs alongside "collect": the GPU starts while pages are read.
STEPS: list[tuple[str, str]] = [
    ("collect", "Read the docs"),
    ("model", "Start the model"),
    ("plan", "Plan topics"),
    ("draft", "Write questions"),
    ("verify", "Check questions"),
]

Sink = Callable[[dict[str, Any]], None]


class Progress:
    def __init__(self, sink: Sink | None = None, min_interval: float = 2.0, clock: Callable[[], float] = time.monotonic):
        self.sink = sink
        self.min_interval = min_interval
        self.clock = clock
        self.started = clock()
        self._last_write = 0.0
        self.steps: dict[str, dict[str, Any]] = {k: {"key": k, "label": label, "state": "waiting"} for k, label in STEPS}

    def step(self, key: str, state: str = "active", done: int | None = None, total: int | None = None, note: str | None = None) -> None:
        s = self.steps[key]
        changed = s["state"] != state
        s["state"] = state
        if done is not None:
            s["done"] = done
        if total is not None:
            s["total"] = total
        if note is not None:
            s["note"] = note
        self._emit(force=changed or state == "done")

    def snapshot(self) -> dict[str, Any]:
        return {"elapsed_s": round(self.clock() - self.started, 1), "steps": [dict(v) for v in self.steps.values()]}

    def _emit(self, force: bool = False) -> None:
        if self.sink is None:
            return
        now = self.clock()
        if not force and now - self._last_write < self.min_interval:
            return
        self._last_write = now
        try:
            self.sink(self.snapshot())
        except Exception:  # progress is a nicety; never fail a run over it
            pass
