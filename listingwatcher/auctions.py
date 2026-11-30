"""Auction follow-up between scans: current bids, reminders before the end, outbid alert, final result.

The scans (3 a day) find the lots; this tick, every `auction.tick_minutes`, follows those already in
the database without searching again:

- **current bids** of the online lots that matter (followed, or kept when `remind: kept`) and end within
  `watch_hours`, over one socket.io connection for every watch, at most every `bid_refresh_minutes`
  (every tick once a lot ends within the hour). The price, the delivered price and the tier follow.
- **reminders** at `reminders_min` minutes before the end of an online lot or the start of a live sale
  (default 24 h, 1 h, 10 min). After a downtime only the nearest one goes out.
- **outbid**: a followed lot whose current bid passes the user's max bid alerts once (a new max re-arms it).
- **result**: an ended online lot is settled from its last bid; a live / classic lot from the search API
  (`pricing.auctioned`), checked every `live_check_minutes` from 2 h after the start of the sale, given up
  after `live_settle_hours` (status gone, result unknown). Sold lots keep their hammer price as a
  price-history point: the market median learns what lots really go for.

A lot is **followed** when it is starred (★) or has a max bid. Followed lots notify even on a silent watch
(`auction.notify_followed`). Database writes happen only when something changed.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from .fetchers.interencheres import (InterencheresFetcher, apply_bid, buyer_fees, parse_dt, reference_price,
                                     SOURCE)

log = logging.getLogger("listingwatcher.auctions")

DEFAULTS: dict[str, Any] = {
    "tick_minutes": 5, "reminders_min": [1440, 60, 10], "remind": "followed", "notify_followed": True,
    "bid_refresh_minutes": 10, "watch_hours": 48, "settle_grace_minutes": 5,
    "live_check_minutes": 60, "live_settle_hours": 72,
}


def auction_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    return {**DEFAULTS, **(cfg.get("auction") or {})}


def followed(row: dict[str, Any]) -> bool:
    return row.get("review") == "starred" or row.get("max_bid") is not None


def _fetcher(ctx) -> Optional[InterencheresFetcher]:
    return next((f for f in ctx.fetchers if isinstance(f, InterencheresFetcher)), None)


def _left(minutes: float) -> str:
    if minutes >= 120:
        h = round(minutes / 60)
        return f"{h // 24} j {h % 24} h" if h >= 24 else f"{h} h"
    return f"{max(1, round(minutes))} min"


def _tier(flt, unit: float) -> str:
    for th in flt.thresholds:
        if unit <= float(th["max_delivered"]):
            return str(th.get("priority", "default"))
    return "ignore"


def _reprice(ctx, row: dict[str, Any], a: dict[str, Any], price: float | None = None) -> dict[str, Any]:
    price = reference_price(a) if price is None else price
    fees = buyer_fees(price, a)
    delivered = round(price + fees + (row.get("shipping") or 0.0), 2)
    unit = round(delivered / max(1, row.get("quantity") or 1), 2)
    return {"price": price, "fees": fees, "delivered": delivered, "unit_price": unit, "tier": _tier(ctx.filter, unit)}


def _meta_due(store, key: str, now: datetime, minutes: float) -> bool:
    last = store.get_meta(key)
    try:
        return last is None or now - datetime.fromisoformat(last) >= timedelta(minutes=minutes)
    except ValueError:
        return True


def run_auction_tick(app, now: datetime | None = None) -> dict[str, int]:
    now = now or datetime.now(timezone.utc)
    acfg = auction_cfg(app.cfg)
    counts = {"bids": 0, "reminders": 0, "outbid": 0, "settled": 0}
    work = []                                         # (ctx, fetcher, rows)
    for ctx in app.contexts:
        f = _fetcher(ctx)
        if f is None:
            continue
        rows = [r for r in ctx.store.auction_rows(SOURCE) if (r.get("review") or "") != "ignored"]
        if rows:
            work.append((ctx, f, rows))
        ctx.notifier.auction_enabled = bool(acfg["notify_followed"])
    if not work:
        return counts

    def interesting(row):
        return followed(row) or (acfg["remind"] == "kept" and row.get("keep") == 1)

    # ---- current bids (online lots), one connection for every watch
    horizon = now + timedelta(hours=float(acfg["watch_hours"]))
    grace = timedelta(minutes=float(acfg["settle_grace_minutes"]))
    want: dict[str, list] = {}
    urgent = False
    for ctx, f, rows in work:
        for r in rows:
            a = json.loads(r["auction"] or "{}")
            end = parse_dt(r.get("ends_at") or a.get("ends_at"))
            if a.get("kind") != "online" or end is None:
                continue
            due = end <= now - grace                  # ended: needed for the result, whoever follows it
            if due or (interesting(r) and end <= horizon):
                want.setdefault(r["listing_id"], []).append((ctx, r, a))
                urgent = urgent or due or end <= now + timedelta(minutes=70)
    states: dict[str, dict[str, Any]] = {}
    if want and (urgent or _meta_due(app.store, "ie_bids_at", now, float(acfg["bid_refresh_minutes"]))):
        try:
            states = work[0][1].transport.bids(list(want))
            app.store.set_meta("ie_bids_at", now.isoformat())
        except Exception as e:  # noqa: BLE001
            log.warning("auction tick: realtime bids unavailable (%s)", e)
    for lid, st in states.items():
        for ctx, row, a in want.get(lid, []):
            before = (a.get("current_bid"), a.get("ends_at"))
            apply_bid(a, st)
            if st.get("has_ended"):
                bid = a.get("current_bid") if st.get("last_bid") else None
                a["result"] = {"sold": bid is not None, "price": bid}
                _settle(ctx, row, a, now, counts)
                continue
            if (a.get("current_bid"), a.get("ends_at")) != before:
                p = _reprice(ctx, row, a)
                ctx.store.update_auction(SOURCE, lid, a, p["price"], p["fees"], p["delivered"], p["unit_price"],
                                         tier=p["tier"], now=now)
                row.update(p, ends_at=a.get("ends_at"), auction=json.dumps(a))
                counts["bids"] += 1
            mb = row.get("max_bid")
            sent = json.loads(row.get("reminders") or "[]")
            if mb is not None and a.get("current_bid") is not None and a["current_bid"] > mb and "outbid" not in sent:
                if ctx.notifier.auction_outbid(row, a):
                    counts["outbid"] += 1
                ctx.store.add_reminders(SOURCE, lid, ["outbid"])

    # ---- live / classic results, from the search API
    live_due = []
    for ctx, f, rows in work:
        for r in rows:
            if r["status"] not in ("active", "pending"):
                continue
            a = json.loads(r["auction"] or "{}")
            start = parse_dt(r.get("ends_at") or a.get("ends_at"))
            if a.get("kind") != "online" and start is not None and start + timedelta(hours=2) <= now:
                live_due.append((ctx, r, a, start))
    if live_due and _meta_due(app.store, "ie_results_at", now, float(acfg["live_check_minutes"])):
        try:
            found = work[0][1].lookup(sorted({r["listing_id"] for _, r, _, _ in live_due}))
            app.store.set_meta("ie_results_at", now.isoformat())
        except Exception as e:  # noqa: BLE001
            log.warning("auction tick: result lookup failed (%s)", e)
            found = None
        if found is not None:
            for ctx, r, a, start in live_due:
                done = ((found.get(r["listing_id"]) or {}).get("pricing") or {}).get("auctioned")
                if isinstance(done, dict):
                    a["result"] = {"sold": bool(done.get("sold")), "price": done.get("price")}
                elif start + timedelta(hours=float(acfg["live_settle_hours"])) <= now:
                    a["result"] = {"sold": False, "price": None, "unknown": True}
                else:
                    continue
                _settle(ctx, r, a, now, counts)

    # ---- reminders
    offsets = sorted((float(x) for x in acfg["reminders_min"] or []), reverse=True)
    for ctx, f, rows in work:
        for r in rows:
            if r.get("_settled") or not interesting(r):
                continue
            if not followed(r) and r.get("tier") in ("ignore", None):
                continue
            a = json.loads(r["auction"] or "{}")
            end = parse_dt(r.get("ends_at") or a.get("ends_at"))
            if end is None or end <= now:
                continue
            left = (end - now).total_seconds() / 60
            sent = json.loads(r.get("reminders") or "[]")
            due = [o for o in offsets if left <= o and f"r{o:g}" not in sent]
            if not due:
                continue
            notes = ctx.filter.auction_notes(_as_listing(r, a), max(1, r.get("quantity") or 1))
            if ctx.notifier.auction_reminder(r, a, _left(left), notes, "high" if left <= 60 else "default"):
                counts["reminders"] += 1
            ctx.store.add_reminders(SOURCE, r["listing_id"], [f"r{o:g}" for o in due])
    if any(counts.values()):
        log.info("auction tick: %s", counts)
    return counts


def _as_listing(row: dict[str, Any], a: dict[str, Any]):
    from .models import Listing
    return Listing(SOURCE, row["listing_id"], row.get("url") or "", row.get("title") or "", row.get("price") or 0.0,
                   shipping=row.get("shipping"), fees=row.get("fees") or 0.0, auction=a, ends_at=row.get("ends_at") or "")


def _settle(ctx, row: dict[str, Any], a: dict[str, Any], now: datetime, counts: dict[str, int]) -> None:
    res = a.get("result") or {}
    sold = bool(res.get("sold")) and res.get("price") is not None
    p = _reprice(ctx, row, a, float(res["price"]) if sold else None)
    ctx.store.update_auction(SOURCE, row["listing_id"], a, p["price"], p["fees"], p["delivered"], p["unit_price"],
                             status="sold" if sold else "gone", now=now)
    row["_settled"] = True
    counts["settled"] += 1
    log.info("auction %s/%s settled: %s", ctx.watch, row["listing_id"], res)
    if followed(row):
        ctx.notifier.auction_result({**row, **p}, a, p["delivered"] if sold else None)
