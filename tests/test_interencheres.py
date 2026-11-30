"""Interenchères: parsing of the search API, price model, current bids, and the auction tick
(reminders, outbid, results) with a fake transport and a fixed clock."""
import copy
import json
from datetime import datetime, timedelta, timezone

from listingwatcher.auctions import run_auction_tick
from listingwatcher.config import normalize_watches
from listingwatcher.fetchers.interencheres import (InterencheresFetcher, item_to_listing, max_hammer, reference_price)
from listingwatcher.filtering import Filter
from listingwatcher.pipeline import build_app, run_scan
from tests.conftest import FIXTURES

ITEMS = json.loads((FIXTURES / "ie_items.json").read_text(encoding="utf-8"))
ONLINE, LIVE, SOLD = ITEMS
END = datetime(2026, 12, 3, 21, 18, tzinfo=timezone.utc)          # ONLINE's online.end_at


class FakeTransport:
    def __init__(self, items, bids=None):
        self.items = items
        self.states = bids or {}
        self.searches = []
        self.bid_calls = []

    def search(self, params, first, last, cache=True):
        self.searches.append(dict(params))
        if "filters[ids]" in params:
            ids = params["filters[ids]"].split(",")
            found = [i for i in self.items if str(i["id"]) in ids]
            return found, len(found)
        return (list(self.items) if first == 1 else []), len(self.items)

    def bids(self, ids):
        self.bid_calls.append(list(ids))
        return {i: self.states[i] for i in ids if i in self.states}

    def reset(self):
        pass


def test_parse_online_lot():
    l = item_to_listing(ONLINE, shipping_eur=25)
    a = l.auction
    assert l.source == "ie" and l.listing_id == "90034736"
    assert l.url == ("https://www.interencheres.com/biens-equipement/"
                     f"{l.url.split('/')[4]}/lot-90034736.html") and l.url.split("/")[4].endswith("-694698")
    assert a["kind"] == "online" and a["ends_at"] == "2026-12-03T21:18:00+00:00" == l.ends_at
    assert a["starting_price"] == 1 and a["estimate_max"] == 14 and a["premium_pct"] == 24.6
    # low estimate 1 € is symbolic next to 14 €: the high one is the reference
    assert l.price == 14 and l.fees == round(14 * 0.246, 2) and l.shipping == 25 and l.delivery is True
    assert l.title.startswith("PHIHONG") and l.seller_type == "pro" and l.status == "active"


def test_parse_live_and_sold_lots():
    live = item_to_listing(LIVE)
    assert live.auction["kind"] == "live" and live.ends_at == live.auction["starts_at"] and live.price == 90
    sold = item_to_listing(SOLD)
    assert sold.status == "sold" and sold.auction["result"] == {"sold": True, "price": 100.0}
    assert sold.auction["premium_pct"] == 14.28            # judicial sale: the voluntary rate is empty
    assert sold.delivery is False and sold.shipping is None


def test_price_helpers():
    a = {"current_bid": 120, "starting_price": 50, "estimate_min": 100, "estimate_max": 150, "premium_pct": 25}
    assert reference_price(a) == 120
    # 300 € delivered with 25 € shipping and 25 % premium → hammer ≤ 220
    assert max_hammer(300, a, 25) == 220


def test_fetch_applies_current_bids():
    t = FakeTransport([ONLINE, LIVE], bids={"90034736": {"last_bid": {"amount": 30, "sale_end_at": "2026-12-03T21:20:30.000Z"},
                                                        "has_ended": False}})
    f = InterencheresFetcher({"queries": ["adaptateur"], "shipping_eur": 25}, {}, transport=t)
    res = f.fetch()
    by = {l.listing_id: l for l in res.listings}
    on = by["90034736"]
    assert on.auction["current_bid"] == 30 and on.price == 30 and on.ends_at == "2026-12-03T21:20:30+00:00"
    assert t.bid_calls == [["90034736"]]                 # live lots have no realtime bids
    p = t.searches[0]
    assert p["filters[auctioned]"] == 0 and p["filters[sale_states_canceled]"] == 0 and p["query"] == "adaptateur"


def test_filter_auction_rules():
    wcfg = {"thresholds": [{"max_delivered": 60, "priority": "urgent"}, {"max_delivered": 120, "priority": "default"},
                           {"max_delivered": 200, "priority": "low"}],
            "market": {"min_unit_price": 50, "reference_unit_price": 300}}
    flt = Filter(wcfg)
    from listingwatcher.models import ModelInfo
    l = item_to_listing(LIVE, shipping_eur=25)              # 90 € reference, estimate high 90 ≥ floor 50
    d = flt.decide(l, ModelInfo("accept"))
    assert d.keep and d.tier == "low" and d.unit_price == 137.5 and d.suspicious == []   # 90 + 25 % + 25 port; far under the 300 € median: not a scam signal
    assert any(n.startswith("enchère max : ") and "urgent" in n for n in d.notes)
    cheap = item_to_listing(ONLINE, shipping_eur=0)        # 14 € reference: under the floor, kept with a warning
    d = flt.decide(cheap, ModelInfo("accept"))
    assert d.keep and d.tier == "urgent" and any("symbolique" in n for n in d.notes)


# ---------------------------------------------------------------------- tick

def _app(cfg, transport, notify=False):
    raw = copy.deepcopy({k: v for k, v in cfg.items() if k != "watches"})
    raw["watches"] = {"ench": {
        "title": "Enchères", "notify": {"enabled": notify},
        "thresholds": [{"max_delivered": 150, "priority": "urgent"}, {"max_delivered": 300, "priority": "default"}],
        "profile": {"type": "keywords", "keywords": {"require_any": ["adaptateur", "disque", "projecteur"]}},
        "sources": {"interencheres": {"queries": ["x"]}},
    }}
    c = normalize_watches(raw)
    f = InterencheresFetcher({**c["sources"]["interencheres"], "queries": ["x"]}, c, transport=transport)
    return build_app(c, db_path=":memory:", dry_run=True, fetchers=[f])


def test_tick_reminders_outbid_and_result(cfg):
    t = FakeTransport([ONLINE])
    app = _app(cfg, t)
    ctx = app.contexts[0]
    run_scan(ctx)
    row = ctx.store.get("ie", "90034736")
    assert row["keep"] == 1 and row["ends_at"] == "2026-12-03T21:18:00+00:00"
    assert ctx.notifier.sent == []                       # silent watch: no "new lot" alert

    # not followed: no reminder
    assert run_auction_tick(app, END - timedelta(hours=23))["reminders"] == 0
    ctx.store.set_review("ie", "90034736", "starred")
    c = run_auction_tick(app, END - timedelta(hours=23))
    assert c["reminders"] == 1 and "fin dans 23 h" in ctx.notifier.sent[-1]["title"]
    assert run_auction_tick(app, END - timedelta(hours=22))["reminders"] == 0     # once per offset

    # max bid 20, the bid climbs to 25: one outbid alert, price follows
    ctx.store.set_max_bid("ie", "90034736", 20.0)
    t.states = {"90034736": {"last_bid": {"amount": 25, "sale_end_at": "2026-12-03T21:18:00Z"}, "has_ended": False}}
    c = run_auction_tick(app, END - timedelta(minutes=50))
    assert c["outbid"] == 1 and c["reminders"] == 1 and c["bids"] == 1
    row = ctx.store.get("ie", "90034736")
    assert row["price"] == 25 and json.loads(row["auction"])["current_bid"] == 25
    assert run_auction_tick(app, END - timedelta(minutes=45))["outbid"] == 0

    # ended: settled from the last bid, result notified, hammer price in the history
    t.states = {"90034736": {"last_bid": {"amount": 25, "sale_end_at": "2026-12-03T21:18:00Z"}, "has_ended": True}}
    c = run_auction_tick(app, END + timedelta(minutes=10))
    assert c["settled"] == 1
    row = ctx.store.get("ie", "90034736")
    assert row["status"] == "sold" and json.loads(row["auction"])["result"] == {"sold": True, "price": 25}
    assert "adjugé 25 €" in ctx.notifier.sent[-1]["title"]
    assert run_auction_tick(app, END + timedelta(minutes=20))["settled"] == 0


def test_tick_settles_live_lot_from_search(cfg):
    live = copy.deepcopy(LIVE)
    t = FakeTransport([live])
    app = _app(cfg, t)
    ctx = app.contexts[0]
    run_scan(ctx)
    start = datetime.fromisoformat(ctx.store.get("ie", "90085382")["ends_at"])
    assert run_auction_tick(app, start + timedelta(hours=1))["settled"] == 0     # too early to look
    live["pricing"]["auctioned"] = {"sold": True, "price": 40}
    c = run_auction_tick(app, start + timedelta(hours=3))
    assert c["settled"] == 1 and ctx.store.get("ie", "90085382")["status"] == "sold"


def test_lot_absent_from_search_is_not_marked_gone(cfg):
    t = FakeTransport([ONLINE])
    app = _app(cfg, t)
    ctx = app.contexts[0]
    run_scan(ctx)
    t.items = []
    run_scan(ctx)
    run_scan(ctx)
    assert ctx.store.get("ie", "90034736")["status"] == "active"
