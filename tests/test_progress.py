"""Live scan progress: plan, per-step result, errors, journal, and the web endpoint."""
import json
import urllib.request

from listingwatcher.fetchers.base import BaseFetcher
from listingwatcher.fetchers.http import BlockedError
from listingwatcher.models import FetchResult
from listingwatcher.pipeline import build_app, run_all
from listingwatcher.progress import PROGRESS, ScanProgress
from listingwatcher.store import Store
from listingwatcher.web import WebApp, WebServer
from tests.test_pipeline import L


class Src(BaseFetcher):
    def __init__(self, name, listings=(), boom=None):
        self.name = name
        self.listings = list(listings)
        self.boom = boom

    def fetch(self):
        if self.boom:
            raise self.boom
        import logging
        logging.getLogger("listingwatcher.lbc").info("%s p1: %s listings", self.name, len(self.listings))
        return FetchResult(self.name, list(self.listings), True, [])


def test_run_all_reports_steps_counts_and_errors(cfg, caplog):
    caplog.set_level("INFO", logger="listingwatcher")
    ok, blocked, broken = Src("lbc", [L("1", 230.0), L("2", 350.0)]), Src("ebay", boom=BlockedError("HTTP 403")), \
        Src("vinted", boom=RuntimeError("parse error"))
    app = build_app(cfg, db_path=":memory:", dry_run=True, only_watch="hdd", fetchers=[ok, blocked, broken])
    PROGRESS.next_trigger = "manual"
    run_all(app)
    p = PROGRESS.snapshot()
    assert p["state"] == "done" and p["trigger"] == "manual"
    assert p["steps_total"] == 3 and p["steps_done"] == 3 and p["current"] is None
    st = {s["source"]: s for s in p["steps"]}
    assert st["lbc"]["status"] == "ok" and st["lbc"]["counts"]["fetched"] == 2
    assert st["ebay"]["status"] == "blocked" and "403" in st["ebay"]["error"]
    assert st["vinted"]["status"] == "error" and "parse error" in st["vinted"]["error"]
    assert p["totals"]["fetched"] == 2
    assert sorted(e["where"] for e in p["errors"]) == ["hdd/ebay", "hdd/vinted"]   # once each
    assert st["vinted"]["warnings"] == 1 and st["lbc"]["warnings"] == 0
    assert any("lbc p1: 2 listings" in l["message"] for l in p["log"])
    # incremental journal: nothing newer than the last sequence number
    assert PROGRESS.snapshot(since=p["log_seq"])["log"] == []


def test_crash_marks_scan_failed_and_skips_the_rest():
    p = ScanProgress()
    p.start("scheduled", [("a", "A", "lbc"), ("a", "A", "ebay")])
    p.step("a", "lbc")
    p.set_phase("filter", 10)
    p.tick(4)
    cur = p.snapshot()["current"]
    assert cur["phase"] == "filter" and cur["item"] == 4 and cur["items"] == 10
    p.finish(failed="KeyError: x")
    s = p.snapshot()
    assert s["state"] == "failed" and [x["status"] for x in s["steps"]] == ["skipped", "skipped"]
    assert s["errors"][-1]["message"] == "KeyError: x"


def test_progress_endpoint(tmp_path):
    srv = WebServer(WebApp(lambda: Store(str(tmp_path / "t.sqlite")), title="T"), "127.0.0.1", 0)
    srv.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/api/scan/progress?since=0", timeout=5) as r:
            body = json.loads(r.read())
        assert {"state", "steps", "errors", "log", "log_seq", "current"} <= set(body)
    finally:
        srv.stop()
