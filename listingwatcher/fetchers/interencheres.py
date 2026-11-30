"""Interenchères (interencheres.com): lots of French auction houses (commissaires-priseurs), as auctions.

Two public endpoints, both read anonymously (verified 23 November 2026):

- **search**: ``https://search.interencheres.com/v1/search/ie4_items?query=…&filters[…]=…`` is the JSON
  API the site itself calls. The page range goes in an ``x-range: items=1-100`` header, the answer's
  ``content-range: items 1-100/<total>`` gives the total. Filters used: ``auctioned=0`` (not yet
  sold), ``sale_states_canceled=0``, ``if_classic_datetime_gt=now+1``, ``datetime_range=<today>,``
  (sales from today on), ``ids=<id,id>`` (lookup of known lots, including finished ones: their
  ``pricing.auctioned`` = ``{"sold": true, "price": 100}`` once the auctioneer confirms the result).
  The site's own ``/recherche/*`` pages are disallowed by its robots.txt; this host has no robots.txt.
- **current bids**: ``wss://realtime.interencheres.com/v1/socket.io/`` (socket.io, Engine.IO 4).
  Emitting ``joinOnlineItems`` with a list of lot ids answers ``joinedOnlineItems``:
  ``[{item_id, has_ended, last_bid: {amount, sale_end_at, created, …} | null}]``. ``sale_end_at`` is the
  lot's real end (it moves when a late bid extends it). Only **online** (timed) sales have this; live
  and classic sales are bid in the room and their result arrives later through the search API.

Kinds of sale (``sale.sites.interencheres.type``): ``online`` (timed, every lot has its own end,
``online.end_at``), ``live`` (in the room, broadcast: ``sale.datetime`` is the start of the sale, the lot
comes up later) and ``classic`` (in the room, absentee bids only).

Price model: the listing's ``price`` is the **reference hammer price** = the highest of the current bid,
the starting price and the low estimate (an auction only goes up). ``fees`` = the buyer's premium
(``sale.options.commission_rate`` for the lot's type, voluntary or judicial, TTC) + the optional
``live_fee_pct`` of bidding through the site. Shipping: when the lot ships, the estimate ``shipping_eur``
(auction houses go through MBE-type carriers), otherwise pick-up only (``delivery = False``).
"""
from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlencode

from ..models import FetchResult, Listing
from .base import BaseFetcher
from .http import BlockedError, FetchError, PoliteClient

log = logging.getLogger("listingwatcher.interencheres")

SOURCE = "ie"
BASE = "https://www.interencheres.com"
SEARCH = "https://search.interencheres.com/v1/search/ie4_items"
REALTIME = "wss://realtime.interencheres.com/v1/socket.io/?site=interencheres&EIO=4&transport=websocket"
PAGE_SIZE = 100
# category "field" → URL segment; a wrong segment is redirected (301) to the right one, so the fallback is harmless
_FIELD_SLUG = {"pr": "biens-equipement", "mo": "art-decoration", "vh": "vehicules"}
KINDS = {"online": "en ligne", "live": "live", "classic": "en salle"}


# ---------------------------------------------------------------------- pure helpers (testable)

def _slug(text: str) -> str:
    s = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:80] or "vente"


def _tr(item: dict[str, Any], key: str) -> str:
    """Text of a `<key>_translations` field: French first, else the source language, else anything."""
    tr = item.get(f"{key}_translations") or {}
    if isinstance(tr, dict):
        for lang in ("fr-FR", "fr", item.get("source_lang")):
            if lang and tr.get(lang):
                return str(tr[lang]).strip()
        for v in tr.values():
            if v:
                return str(v).strip()
    return str(item.get(key) or "").strip()


def _num(v: Any) -> Optional[float]:
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def _iso_utc(s: Any) -> str:
    """'2026-12-03T21:18:00+00:00' / '…000Z' → '2026-12-03T21:18:00+00:00' (UTC, seconds); '' if unreadable."""
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse_dt(s: str) -> Optional[datetime]:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def reference_price(a: dict[str, Any]) -> float:
    """Hammer price to plan with: the highest of current bid, starting price and low estimate.
    A live lot without starting price often has a symbolic low estimate (1 €): then the high one."""
    cur = _num(a.get("current_bid")) or 0.0
    start = _num(a.get("starting_price")) or 0.0
    emin, emax = _num(a.get("estimate_min")) or 0.0, _num(a.get("estimate_max")) or 0.0
    est = emin if emin >= 0.2 * emax else emax
    return round(max(cur, start, est), 2)


def premium_rate(a: dict[str, Any]) -> float:
    """Buyer's premium + site fee, as a fraction (0.26 for 26 %)."""
    return ((_num(a.get("premium_pct")) or 0.0) + (_num(a.get("site_fee_pct")) or 0.0)) / 100


def buyer_fees(price: float, a: dict[str, Any]) -> float:
    return round(price * premium_rate(a), 2)


def max_hammer(target_delivered: float, a: dict[str, Any], shipping: Optional[float], qty: int = 1) -> float:
    """Highest bid (hammer price) that keeps the delivered price per item at or under `target_delivered`."""
    return max(0.0, round((target_delivered * max(1, qty) - (shipping or 0.0)) / (1 + premium_rate(a)), 0))


def lot_url(item: dict[str, Any]) -> str:
    sale = item.get("sale") or {}
    field = ((item.get("category") or {}).get("field") or (sale.get("category") or {}).get("field") or "")
    name = _tr(sale, "name") or "vente"
    return f"{BASE}/{_FIELD_SLUG.get(field, 'biens-equipement')}/{_slug(name)}-{sale.get('id')}/lot-{item.get('id')}.html"


def auction_info(item: dict[str, Any], live_fee_pct: float = 0.0) -> dict[str, Any]:
    sale = item.get("sale") or {}
    kind = str(((sale.get("sites") or {}).get("interencheres") or {}).get("type") or "live")
    pricing = item.get("pricing") or {}
    est = pricing.get("estimates") or {}
    rates = (sale.get("options") or {}).get("commission_rate") or {}
    rate = rates.get(item.get("type") or "voluntary")
    if rate is None:
        rate = next((v for v in rates.values() if v is not None), None)
    org = item.get("organization") or {}
    names = org.get("names") or {}
    start = _iso_utc(sale.get("datetime") or sale.get("start_at"))
    end = _iso_utc((item.get("online") or {}).get("end_at")) if kind == "online" else ""
    done = pricing.get("auctioned") or None
    return {
        "kind": kind, "sale_id": sale.get("id"), "sale_name": _tr(sale, "name"),
        "lot": str(((item.get("meta") or {}).get("order_number") or {}).get("primary") or ""),
        "auctioneer": names.get(item.get("type") or "voluntary") or names.get("voluntary") or names.get("judicial") or "",
        "starts_at": start, "ends_at": end or start,
        "estimate_min": _num(est.get("min")), "estimate_max": _num(est.get("max")),
        "starting_price": _num(pricing.get("starting_price")),
        "reserve": pricing.get("reserve_price") is not None,
        "premium_pct": _num(rate), "site_fee_pct": live_fee_pct if kind == "live" else 0.0,
        "has_shipping": bool(item.get("has_shipping")),
        "current_bid": None,
        "result": ({"sold": bool(done.get("sold")), "price": _num(done.get("price"))} if isinstance(done, dict) else None),
    }


def item_to_listing(item: dict[str, Any], shipping_eur: Optional[float] = 25.0, live_fee_pct: float = 0.0) -> Listing:
    a = auction_info(item, live_fee_pct)
    sale = item.get("sale") or {}
    addr = sale.get("address") or (item.get("organization") or {}).get("address") or {}
    city = str(addr.get("city") or "").strip()
    pc = str(addr.get("postcode") or "").strip()
    price = reference_price(a)
    ships = a["has_shipping"]
    listing = Listing(
        source=SOURCE, listing_id=str(item.get("id")), url=lot_url(item), title=_tr(item, "title") or f"Lot {a['lot']}",
        price=price, shipping=(shipping_eur if ships else None), shipping_estimated=ships,
        fees=buyer_fees(price, a), description=_tr(item, "description"),
        condition=f"Enchère {KINDS.get(a['kind'], a['kind'])}", seller_name=a["auctioneer"], seller_type="pro",
        location=f"{city} ({pc[:2]})" if city and pc else city, country=str(addr.get("country") or "FR"),
        delivery=ships, secure_payment=True, ends_at=a["ends_at"], auction=a,
        raw={"sale": sale.get("id"), "kind": a["kind"]},
    )
    if a["result"]:
        listing.status = "sold" if a["result"]["sold"] else "gone"
    return listing


def apply_bid(listing_auction: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Merge a `joinedOnlineItems` entry into an auction dict (returns the same dict)."""
    bid = state.get("last_bid") or None
    if bid:
        listing_auction["current_bid"] = _num(bid.get("amount"))
        end = _iso_utc(bid.get("sale_end_at"))
        if end:
            listing_auction["ends_at"] = end
    listing_auction["has_ended"] = bool(state.get("has_ended"))
    return listing_auction


# ---------------------------------------------------------------------- realtime (current bids)

def fetch_online_bids(ids: Iterable[int | str], timeout: float = 20.0, chunk: int = 150) -> dict[str, dict[str, Any]]:
    """{lot id: {"last_bid": {...} | None, "has_ended": bool}} for online lots, over one socket.io connection."""
    ids = [int(i) for i in dict.fromkeys(str(i) for i in ids) if str(i).isdigit()]
    if not ids:
        return {}
    from curl_cffi import requests as cffi_requests
    out: dict[str, dict[str, Any]] = {}
    session = cffi_requests.Session(impersonate="chrome")
    ws = session.ws_connect(REALTIME, headers={"Origin": BASE})
    try:
        batches = [ids[i:i + chunk] for i in range(0, len(ids), chunk)]
        deadline = time.monotonic() + timeout
        waiting = 0
        while time.monotonic() < deadline and (batches or waiting):
            msg = ws.recv()
            data = msg[0] if isinstance(msg, tuple) else msg
            txt = data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else str(data)
            if txt.startswith("0{"):
                ws.send_str("40")
            elif txt == "2":
                ws.send_str("3")
            elif txt.startswith("40"):
                for b in batches:
                    ws.send_str("42" + json.dumps(["joinOnlineItems", b]))
                    waiting += 1
                batches = []
            elif txt.startswith("42"):
                try:
                    event, *args = json.loads(txt[2:])
                except ValueError:
                    continue
                if event == "joinedOnlineItems" and args:
                    for st in args[0] or []:
                        out[str(st.get("item_id"))] = st
                    waiting -= 1
            elif txt.startswith("44"):
                raise FetchError(f"realtime refusé : {txt[:200]}")
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass
    return out


# ---------------------------------------------------------------------- fetcher

class InterencheresTransport:
    """Polite JSON client shared by every watch + the scan's page cache + the realtime bid lookup."""

    def __init__(self, client: PoliteClient, bids: Callable[[list[str]], dict[str, dict[str, Any]]] | None = None):
        self.client = client
        self.pages: dict[str, tuple[list[dict[str, Any]], int]] = {}
        self.bids_fn = bids or (lambda ids: fetch_online_bids(ids))

    def search(self, params: dict[str, Any], first: int, last: int, cache: bool = True) -> tuple[list[dict[str, Any]], int]:
        url = f"{SEARCH}?{urlencode(sorted(params.items()))}"
        key = f"{url}#{first}-{last}"
        if not cache:
            self.pages.pop(key, None)
        if key not in self.pages:
            r = self.client.get(url, headers={"x-range": f"items={first}-{last}", "Origin": BASE, "Accept": "application/json"})
            try:
                items = r.json()
            except ValueError as e:
                raise FetchError(f"réponse illisible ({e})") from e
            m = re.search(r"/(\d+)", r.headers.get("content-range") or "")
            self.pages[key] = (items if isinstance(items, list) else [], int(m.group(1)) if m else len(items or []))
        return self.pages[key]

    def bids(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        return self.bids_fn(ids)

    def reset(self) -> None:
        self.pages.clear()


class InterencheresFetcher(BaseFetcher):
    name = SOURCE
    supports_enrich = False
    is_auction = True           # lots leave the search when they end: settled by the auction tick, never "gone" by absence

    def __init__(self, scfg: dict[str, Any], cfg: dict[str, Any], transport: InterencheresTransport | None = None):
        super().__init__(scfg, cfg)
        self.queries = [str(q).strip() for q in (scfg.get("queries") or []) if str(q).strip()]
        self.max_pages = int(scfg.get("max_pages", 2))
        self.price_max = _num(scfg.get("price_max"))
        self.shipping_only = bool(scfg.get("shipping_only", False))
        ship = scfg.get("shipping_eur", 25)
        self.shipping_eur = None if ship in (None, "") else float(ship)
        self.live_fee_pct = float(scfg.get("live_fee_pct", 0) or 0)
        self.live_bids = bool(scfg.get("live_bids", True))
        self.transport = transport or self.make_transport(scfg)

    @staticmethod
    def make_transport(scfg: dict[str, Any]) -> InterencheresTransport:
        return InterencheresTransport(PoliteClient(
            min_delay=float(scfg.get("min_delay_s", 2)), max_delay=float(scfg.get("max_delay_s", 4)),
            respect_robots=bool(scfg.get("respect_robots", True)),
        ))

    def params(self, query: str, today: str | None = None) -> dict[str, Any]:
        today = today or datetime.now(timezone.utc).date().isoformat()
        p = {"query": query, "filters[auctioned]": 0, "filters[sale_states_canceled]": 0,
             "filters[if_classic_datetime_gt]": "now+1", "filters[datetime_range]": f"{today},"}
        if self.shipping_only:
            p["filters[has_shipping]"] = 1
        return p

    def to_listing(self, item: dict[str, Any]) -> Listing:
        return item_to_listing(item, self.shipping_eur, self.live_fee_pct)

    def fetch(self) -> FetchResult:
        found: dict[str, Listing] = {}
        errors: list[str] = []
        complete = True
        for q in self.queries:
            for page in range(self.max_pages):
                first, last = page * PAGE_SIZE + 1, (page + 1) * PAGE_SIZE
                try:
                    items, total = self.transport.search(self.params(q), first, last)
                except BlockedError:
                    raise
                except FetchError as e:
                    log.warning("interencheres '%s': %s", q, e)
                    errors.append(f"{q}: {e}")
                    complete = False
                    break
                for it in items:
                    lid = str(it.get("id"))
                    if lid in found or (it.get("states") or {}).get("hidden"):
                        continue
                    listing = self.to_listing(it)
                    if self.price_max is not None and listing.price > self.price_max:
                        continue
                    found[lid] = listing
                log.info("interencheres '%s' p%s: %s lots / %s (%s kept so far)", q, page + 1, len(items), total, len(found))
                if last >= total or not items:
                    break
        self.refresh_bids(found.values())
        return FetchResult(SOURCE, list(found.values()), complete, errors)

    def refresh_bids(self, listings: Iterable[Listing]) -> int:
        """Current bid of the online lots (one socket.io connection); the price follows it."""
        online = {l.listing_id: l for l in listings if l.auction.get("kind") == "online"}
        if not online or not self.live_bids:
            return 0
        try:
            states = self.transport.bids(list(online))
        except Exception as e:  # noqa: BLE001 - the search result stands without current bids
            log.warning("interencheres realtime: %s", e)
            return 0
        for lid, st in states.items():
            l = online.get(lid)
            if l is None:
                continue
            apply_bid(l.auction, st)
            l.ends_at = l.auction["ends_at"]
            l.price = reference_price(l.auction)
            l.fees = buyer_fees(l.price, l.auction)
        return len(states)

    def lookup(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        """Search entries of known lots (finished ones included), by id, 100 at a time."""
        out: dict[str, dict[str, Any]] = {}
        ids = [i for i in dict.fromkeys(ids) if str(i).isdigit()]
        for i in range(0, len(ids), PAGE_SIZE):
            chunk = ids[i:i + PAGE_SIZE]
            items, _ = self.transport.search({"filters[ids]": ",".join(chunk), "filters[datetime_range]": "2000-01-01,"},
                                             1, PAGE_SIZE, cache=False)
            for it in items:
                out[str(it.get("id"))] = it
        return out
