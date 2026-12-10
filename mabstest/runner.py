"""Test model and parallel runner."""
from __future__ import annotations

import concurrent.futures as cf
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .util import Progress, RunResult, describe_exit

PASS, FAIL, WARN, SKIP, ERROR = "PASS", "FAIL", "WARN", "SKIP", "ERROR"


@dataclass
class Outcome:
    status: str
    message: str = ""
    runs: List[RunResult] = field(default_factory=list)
    details: Dict[str, object] = field(default_factory=dict)

    @staticmethod
    def passed(msg: str = "", *runs: RunResult, **details) -> "Outcome":
        return Outcome(PASS, msg, list(runs), details)

    @staticmethod
    def failed(msg: str, *runs: RunResult, **details) -> "Outcome":
        return Outcome(FAIL, msg, list(runs), details)

    @staticmethod
    def warn(msg: str, *runs: RunResult, **details) -> "Outcome":
        return Outcome(WARN, msg, list(runs), details)

    @staticmethod
    def skip(msg: str, **details) -> "Outcome":
        return Outcome(SKIP, msg, [], details)

    @staticmethod
    def from_run(r: RunResult, ok_codes=(0,), must_match: Optional[str] = None,
                 outfile: Optional[Path] = None, soft: bool = False) -> "Outcome":
        """Standard judgement of a single process run."""
        import re
        bad = WARN if soft else FAIL
        if r.exc:
            return Outcome(bad, f"could not start: {r.exc}", [r])
        if r.timed_out:
            return Outcome(bad, f"timed out after {r.duration:.0f}s", [r])
        if r.returncode not in ok_codes:
            return Outcome(bad, f"exit code {describe_exit(r.returncode)}", [r])
        if must_match and not re.search(must_match, r.output, re.I | re.M):
            return Outcome(bad, f"output did not match /{must_match}/", [r])
        if outfile is not None:
            if not outfile.exists():
                return Outcome(bad, f"expected output file not created: {outfile.name}", [r])
            if outfile.stat().st_size == 0:
                return Outcome(bad, f"output file is empty: {outfile.name}", [r])
        return Outcome(PASS, "", [r])


@dataclass
class Test:
    id: str                    # stable id, e.g. "ffmpeg.encoder.video.libx264"
    group: str                 # "ffmpeg", "tools", "heavy"
    section: str               # "encoders/video", "filters", ...
    func: Callable[[], Outcome]
    quick: bool = False        # included in --quick
    soft: bool = False         # failure becomes WARN (hardware/network/optional)
    tags: List[str] = field(default_factory=list)
    timeout_hint: float = 120
    description: str = ""


@dataclass
class Result:
    test: Test
    outcome: Outcome
    duration: float

    @property
    def status(self) -> str:
        return self.outcome.status

    def to_dict(self) -> dict:
        o = self.outcome
        return {
            "id": self.test.id, "group": self.test.group, "section": self.test.section,
            "status": o.status, "message": o.message, "duration": round(self.duration, 2),
            "tags": self.test.tags, "description": self.test.description,
            "details": {k: v for k, v in o.details.items()},
            "runs": [{"cmd": r.cmdline(), "returncode": r.returncode,
                      "exit": describe_exit(r.returncode), "duration": round(r.duration, 2),
                      "timed_out": r.timed_out, "tail": r.tail(40)} for r in o.runs],
        }


class Runner:
    def __init__(self, jobs: int = 4, quiet: bool = False, fail_fast: bool = False):
        self.jobs = max(1, jobs)
        self.quiet = quiet
        self.fail_fast = fail_fast
        self.results: List[Result] = []
        self._lock = threading.Lock()

    def _exec(self, t: Test) -> Result:
        t0 = time.time()
        try:
            out = t.func()
        except Exception:  # a bug in the harness must not kill the run
            out = Outcome(ERROR, "harness exception:\n" + traceback.format_exc()[-1500:])
        if t.soft and out.status == FAIL:
            out.status = WARN
            out.message = "(optional/hardware/network) " + out.message
        return Result(t, out, time.time() - t0)

    def run(self, tests: List[Test], serial_tags=("serial",)) -> List[Result]:
        prog = Progress(len(tests), self.quiet)
        parallel = [t for t in tests if not any(tag in t.tags for tag in serial_tags)]
        serial = [t for t in tests if any(tag in t.tags for tag in serial_tags)]

        def done(res: Result):
            with self._lock:
                self.results.append(res)
            prog.tick(res.status, res.test.id + (f"  - {res.outcome.message}" if res.status not in (PASS,) and res.outcome.message else ""))

        with cf.ThreadPoolExecutor(max_workers=self.jobs) as ex:
            futs = [ex.submit(self._exec, t) for t in parallel]
            for f in cf.as_completed(futs):
                done(f.result())
        for t in serial:
            done(self._exec(t))
        order = {t.id: i for i, t in enumerate(tests)}
        self.results.sort(key=lambda r: order.get(r.test.id, 0))
        return self.results
