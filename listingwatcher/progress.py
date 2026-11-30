"""Live progress of the running scan, for the web interface.

One process-wide `ScanProgress` (scans never run in parallel). The pipeline declares the plan
(one step per watch × source), then reports the phase of the current step (fetch, filtering,
enrichment) and its result. While a scan runs, a logging handler copies the application's
INFO+ records into a short journal, so the page-by-page lines the fetchers already log
("lbc ordinateurs/epyc p2: 35 listings") show where the scan is without touching every fetcher.
Everything lives in memory: nothing is written to disk."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

LOG_MAX = 300          # journal lines kept (current or last scan)
ERRORS_MAX = 100


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ScanProgress:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.next_trigger = ""                   # label for the next run_all (set by the scheduler)
        self._reset("idle", "")

    def _reset(self, state: str, trigger: str) -> None:
        self.state = state                       # idle | running | done | failed
        self.trigger = trigger                   # startup | scheduled | manual
        self.started_at: Optional[str] = None
        self.finished_at: Optional[str] = None
        self._t0 = 0.0
        self.steps: list[dict[str, Any]] = []
        self.current: Optional[int] = None
        self.phase = ""
        self.detail = ""
        self.item = 0
        self.items = 0
        self.log: list[dict[str, str]] = []
        self.errors: list[dict[str, str]] = []
        self._seq = 0

    # ------------------------------------------------------------------ pipeline side
    def start(self, trigger: str, plan: list[tuple[str, str, str]]) -> None:
        """`plan`: (watch, watch title, source) in scan order."""
        with self._lock:
            self._reset("running", trigger)
            self.started_at = _now()
            self._t0 = time.monotonic()
            self.steps = [{"watch": w, "title": t, "source": s, "status": "pending", "counts": None,
                           "error": "", "warnings": 0, "seconds": None} for w, t, s in plan]

    def step(self, watch: str, source: str) -> None:
        with self._lock:
            for i, st in enumerate(self.steps):
                if st["watch"] == watch and st["source"] == source and st["status"] == "pending":
                    st["status"] = "running"
                    st["_t0"] = time.monotonic()
                    self.current = i
                    break
            self.phase, self.detail, self.item, self.items = "fetch", "", 0, 0

    def set_phase(self, phase: str, items: int = 0, detail: str = "") -> None:
        with self._lock:
            self.phase, self.items, self.item, self.detail = phase, items, 0, detail

    def tick(self, item: int) -> None:
        self.item = item                          # plain int write: no lock needed

    def end_step(self, watch: str, source: str, status: str, counts: dict[str, int] | None = None,
                 error: str = "") -> None:
        """status: ok | blocked | paused | error"""
        with self._lock:
            for st in self.steps:
                if st["watch"] == watch and st["source"] == source and st["status"] in ("running", "pending"):
                    st["status"] = status
                    st["counts"] = counts
                    st["error"] = error
                    t0 = st.pop("_t0", None)
                    st["seconds"] = round(time.monotonic() - t0, 1) if t0 else 0
                    logged = st.pop("_errs", [])
                    if error and status != "paused":
                        self._error(f"{watch}/{source}", error)
                    elif not error:                   # errors the step logged but survived
                        for m in logged:
                            self._error(f"{watch}/{source}", m)
                    break
            self.phase, self.detail, self.item, self.items = "", "", 0, 0

    def finish(self, failed: str = "") -> None:
        with self._lock:
            if failed:
                self._error("scan", failed)
            for st in self.steps:                 # a crash leaves steps behind
                if st["status"] in ("pending", "running"):
                    st["status"] = "skipped"
                    st.pop("_t0", None)
            self.state = "failed" if failed else "done"
            self.finished_at = _now()
            self.current = None
            self.phase = self.detail = ""

    def _error(self, where: str, message: str) -> None:
        self.errors.append({"at": _now(), "where": where, "message": message[:500]})
        del self.errors[:-ERRORS_MAX]

    # ------------------------------------------------------------------ logging side
    def add_log(self, level: str, message: str) -> None:
        if self.state != "running":
            return
        with self._lock:
            self._seq += 1
            self.log.append({"seq": self._seq, "at": _now(), "level": level, "message": message[:400]})
            del self.log[:-LOG_MAX]
            st = self.steps[self.current] if self.current is not None else None
            if st is not None and level != "INFO":
                st["warnings"] += 1
            if level in ("ERROR", "CRITICAL"):
                if st is None:
                    self._error("scan", message)
                else:                             # settled by end_step: its own message, or these
                    st.setdefault("_errs", []).append(message[:500])
            elif st is not None:
                self.detail = message[:200]       # latest line = where the step is at

    # ------------------------------------------------------------------ web side
    def snapshot(self, since: int = 0) -> dict[str, Any]:
        with self._lock:
            done = sum(1 for s in self.steps if s["status"] not in ("pending", "running"))
            cur = self.steps[self.current] if self.current is not None else None
            elapsed = round(time.monotonic() - self._t0) if self.state == "running" else None
            totals: dict[str, int] = {}
            for s in self.steps:
                for k, v in (s["counts"] or {}).items():
                    totals[k] = totals.get(k, 0) + v
            return {
                "state": self.state, "trigger": self.trigger, "started_at": self.started_at,
                "finished_at": self.finished_at, "elapsed_s": elapsed,
                "steps_done": done, "steps_total": len(self.steps),
                "current": None if cur is None else {
                    "index": self.current, "watch": cur["watch"], "title": cur["title"], "source": cur["source"],
                    "phase": self.phase, "detail": self.detail, "item": self.item, "items": self.items,
                    "seconds": round(time.monotonic() - cur["_t0"], 1) if cur.get("_t0") else 0},
                "totals": totals,
                "steps": [{k: v for k, v in s.items() if not k.startswith("_")} for s in self.steps],
                "errors": list(self.errors),
                "log": [l for l in self.log if l["seq"] > since],
                "log_seq": self._seq,
            }


class _Handler(logging.Handler):
    def __init__(self, progress: ScanProgress):
        super().__init__(logging.INFO)
        self.progress = progress

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.name.startswith("listingwatcher.web"):
                return
            msg = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                msg += f" ({type(record.exc_info[1]).__name__}: {record.exc_info[1]})"
            self.progress.add_log(record.levelname, msg)
        except Exception:  # noqa: BLE001 - logging must never break a scan
            pass


PROGRESS = ScanProgress()
_handler = _Handler(PROGRESS)
logging.getLogger("listingwatcher").addHandler(_handler)
