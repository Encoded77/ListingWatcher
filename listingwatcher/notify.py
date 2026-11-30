"""ntfy notifications (JSON publish, clean UTF-8 in titles) and message formatting.

One Notifier per watch: its own topic (optional) and an `enabled` toggle. A silent watch is
stored and visible in the interface, but sends neither alerts nor digests."""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Optional

import httpx

from .models import Decision, Listing, ModelInfo
from .profiles.base import Profile

log = logging.getLogger("listingwatcher.notify")

_PRIORITY = {"urgent": 5, "high": 4, "default": 3, "low": 2, "min": 1}


def eur(v: float | None) -> str:
    if v is None:
        return "?"
    s = f"{v:,.2f}".replace(",", " ").replace(".", ",")
    return (s[:-3] if s.endswith(",00") else s) + " €"


class Notifier:
    def __init__(self, base_url: str, topic: str, token: str = "", dry_run: bool = False,
                 source_labels: dict[str, str] | None = None, timeout: float = 15.0,
                 profile: Profile | None = None, digest_title: str = "Digest annonces",
                 enabled: bool = True, label: str = ""):
        self.base_url = (base_url or "").rstrip("/")
        self.topic = topic
        self.token = token
        self.dry_run = dry_run or not (self.base_url and self.topic)
        self.labels = source_labels or {}
        self.timeout = timeout
        self.profile = profile or Profile()
        self.digest_title = digest_title
        self.enabled = enabled
        self.auction_enabled = True              # followed auction lots: reminders, outbid, result, even on a silent watch
        self.label = label                       # [label] prefix on titles, when several watches notify
        self.sent: list[dict[str, Any]] = []      # useful in tests and in --dry-run

    # ------------------------------------------------------------------ transport
    def send(self, title: str, message: str, priority: str = "default", tags: list[str] | None = None,
             click: Optional[str] = None) -> bool:
        payload: dict[str, Any] = {
            "topic": self.topic, "title": title, "message": message,
            "priority": _PRIORITY.get(priority, 3), "tags": tags or [],
        }
        if click:
            payload["click"] = click
            payload["actions"] = [{"action": "view", "label": "Ouvrir l'annonce", "url": click}]
        self.sent.append(payload)
        if self.dry_run:
            log.info("[dry-run] ntfy %s | %s\n%s", priority, title, message)
            return True
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        for attempt in range(3):
            try:
                r = httpx.post(self.base_url, json=payload, headers=headers, timeout=self.timeout)
                if r.status_code < 300:
                    return True
                log.warning("ntfy HTTP %s: %s", r.status_code, r.text[:200])
            except httpx.HTTPError as e:
                log.warning("ntfy network error: %s", e)
            time.sleep(2 * (attempt + 1))
        return False

    # ------------------------------------------------------------------ messages
    def listing_alert(self, listing: Listing, info: ModelInfo, decision: Decision, event: str,
                      prev_unit: float | None = None) -> bool:
        if not self.enabled:
            return False
        src = self.labels.get(listing.source, listing.source.upper())
        suspicious = bool(decision.suspicious)
        prefix = ""
        tags = [listing.source] + list(decision.tags)
        priority = decision.priority
        if event == "price_drop":
            prefix = "↓ "
            tags.append("arrow_down")
        if suspicious:
            prefix = "⚠️ " + prefix
            tags.append("warning")
            if priority != "min":                # lower, never raise a silent tier
                priority = "low"
        if self.label:
            prefix += f"[{self.label}] "
        qty = f" ×{info.quantity}" if info.quantity > 1 else ""
        per = self.profile.format_per_unit(decision.per_unit)
        title = f"{prefix}[{src}] {info.label} — {eur(decision.unit_price)}{qty}" + (f" ({per})" if per else "")
        if listing.auction:
            title += f" · {self.when(listing.ends_at, listing.auction)}"

        lines = [f"Modèle : {info.label}"]
        if listing.auction:
            lines.extend(self.auction_lines(listing.auction))
        ship = "inconnu" if listing.shipping is None else eur(listing.shipping) + (" est." if listing.shipping_estimated else "")
        fees = f" + frais {eur(listing.fees)}" if listing.fees else ""
        lines.append(f"Prix rendu : {eur(listing.delivered_price)} ({eur(listing.price)} + port {ship}{fees})")
        if info.quantity > 1:
            lines.append(f"Lot de {info.quantity} → {eur(decision.unit_price)} par article")
        if prev_unit is not None and event == "price_drop":
            lines.append(f"Avant : {eur(prev_unit)} par article")
        if listing.condition:
            lines.append(f"État : {listing.condition}")
        seller = listing.seller_name or "?"
        if listing.seller_rating is not None or listing.seller_reviews is not None:
            rating = f"{listing.seller_rating:.0f} %" if listing.seller_rating is not None else "?"
            seller += f" ({rating}, {listing.seller_reviews if listing.seller_reviews is not None else '?'} avis)"
        if listing.seller_type:
            seller += f" · {listing.seller_type}"
        lines.append(f"Vendeur : {seller}")
        if listing.location:
            lines.append(f"Lieu : {listing.location}")
        if listing.delivery is not None:
            lines.append("Livraison : " + ("oui" if listing.delivery else "non"))
        if listing.quantity and listing.quantity > 1:
            lines.append(f"Stock : {listing.quantity}")
        if listing.returns:
            lines.append(f"Retours : {listing.returns}")
        lines.extend(self.profile.attr_lines(info))
        for n in decision.notes:
            lines.append(f"• {n}")
        for s in decision.suspicious:
            lines.append(f"⚠ {s}")
        return self.send(title, "\n".join(lines), priority, tags, click=listing.url)

    # ------------------------------------------------------------------ auctions
    tz = None                                    # set by the pipeline (timezone of the config)

    def when(self, ends_at: str | None, a: dict[str, Any]) -> str:
        """'fin 03/12 22:18' (online) / 'vente live 26/11 14:30' / 'vente 26/11 14:30', in local time."""
        from datetime import datetime
        try:
            dt = datetime.fromisoformat(str(ends_at or a.get("ends_at") or "").replace("Z", "+00:00"))
        except ValueError:
            return ""
        if self.tz is not None:
            dt = dt.astimezone(self.tz)
        word = {"online": "fin", "live": "vente live"}.get(a.get("kind"), "vente")
        return f"{word} {dt:%d/%m %H:%M}"

    def auction_lines(self, a: dict[str, Any], max_bid: float | None = None) -> list[str]:
        kind = {"online": "en ligne (chronométrée)", "live": "live (en salle, retransmise)",
                "classic": "en salle (ordres d'achat)"}.get(a.get("kind"), a.get("kind") or "?")
        lines = [f"Vente {kind} : {a.get('sale_name') or '?'}" + (f", lot {a['lot']}" if a.get("lot") else "")]
        when = self.when(None, a)
        if when:
            lines.append(when[0].upper() + when[1:] + (" (le lot passe plus tard dans la vente)" if a.get("kind") != "online" else ""))
        if a.get("current_bid"):
            lines.append(f"Enchère en cours : {eur(a['current_bid'])}")
        if a.get("starting_price"):
            lines.append(f"Mise à prix : {eur(a['starting_price'])}")
        if a.get("estimate_min") or a.get("estimate_max"):
            lines.append(f"Estimation : {eur(a.get('estimate_min'))} – {eur(a.get('estimate_max'))}")
        if max_bid:
            lines.append(f"Ton enchère max : {eur(max_bid)}")
        if a.get("auctioneer"):
            lines.append(f"Commissaire-priseur : {a['auctioneer']}")
        return lines

    def _auction_title(self, row: dict[str, Any], head: str) -> str:
        src = self.labels.get(row.get("source") or "ie", "Interenchères")
        label = " ".join(x for x in (row.get("family"), row.get("model")) if x) or (row.get("title") or "")[:60]
        return (f"[{self.label}] " if self.label else "") + f"{head} [{src}] {label}"

    def auction_reminder(self, row: dict[str, Any], a: dict[str, Any], left: str, notes: list[str],
                         priority: str = "default") -> bool:
        if not self.auction_enabled:
            return False
        live = a.get("kind") != "online"
        title = self._auction_title(row, "⏰") + (f" — vente dans {left}" if live else f" — fin dans {left}")
        lines = [row.get("title") or ""] + self.auction_lines(a, row.get("max_bid"))
        lines.append(f"Prix rendu au prix actuel : {eur(row.get('unit_price'))}")
        lines.extend(f"• {n}" for n in notes)
        return self.send(title, "\n".join(lines), priority, ["alarm_clock", "ie"], click=row.get("url"))

    def auction_outbid(self, row: dict[str, Any], a: dict[str, Any]) -> bool:
        if not self.auction_enabled:
            return False
        title = self._auction_title(row, "📈") + f" — {eur(a.get('current_bid'))} > ta max {eur(row.get('max_bid'))}"
        lines = [row.get("title") or "", f"Enchère en cours : {eur(a.get('current_bid'))}",
                 f"Ton enchère max : {eur(row.get('max_bid'))}", self.when(None, a)]
        return self.send(title, "\n".join(x for x in lines if x), "default", ["chart_with_upwards_trend", "ie"],
                         click=row.get("url"))

    def auction_result(self, row: dict[str, Any], a: dict[str, Any], delivered: float | None) -> bool:
        if not self.auction_enabled:
            return False
        res = a.get("result") or {}
        if res.get("sold"):
            head = f"🔨 adjugé {eur(res.get('price'))}"
            lines = [row.get("title") or "", f"Adjugé {eur(res.get('price'))}, soit {eur(delivered)} rendu (frais et port compris)"]
        else:
            head = "invendu"
            lines = [row.get("title") or "", "Lot non adjugé" + (" : à surveiller en après-vente" if a.get("kind") != "online" else "")]
        if row.get("max_bid"):
            lines.append(f"Ton enchère max : {eur(row['max_bid'])}")
        return self.send(self._auction_title(row, head), "\n".join(lines), "low", ["hammer", "ie"], click=row.get("url"))

    def first_scan_summary(self, watch_title: str, source: str, decisions: list[Decision]) -> bool:
        """First scan of a watch on a source: one message instead of one alert per listing already online."""
        if not self.enabled:
            return False
        src = self.labels.get(source, source.upper())
        prices = sorted(d.unit_price for d in decisions)
        urgent = sum(1 for d in decisions if d.priority == "urgent" and not d.suspicious)
        suspicious = sum(1 for d in decisions if d.suspicious)
        title = (f"[{self.label}] " if self.label else "") + f"[{src}] {watch_title} : {len(decisions)} annonces déjà en ligne"
        lines = ["Première analyse : enregistrées sans notification une par une, à consulter dans l'interface.",
                 f"Prix rendus : de {eur(prices[0])} à {eur(prices[-1])}"]
        if urgent:
            lines.append(f"Au palier urgent : {urgent}")
        if suspicious:
            lines.append(f"Suspectes : {suspicious}")
        lines.append("Ensuite, seules les nouvelles annonces et les baisses de prix sont notifiées.")
        return self.send(title, "\n".join(lines), "default", [source, "clipboard"])

    def digest(self, rows: list[dict[str, Any]], send_if_empty: bool = False) -> bool:
        if not self.enabled:
            return False
        if not rows and not send_if_empty:
            return False
        if not rows:
            return self.send(self.digest_title, "Aucune annonce active retenue.", "low", ["clipboard"])
        lines = []
        for r in rows[:25]:
            src = self.labels.get(r["source"], r["source"].upper())
            label = " ".join(x for x in (r.get("family"), r.get("model")) if x) or "Modèle inconnu"
            qty = f" ×{r['quantity']}" if (r.get("quantity") or 1) > 1 else ""
            end = ""
            if r.get("auction"):
                try:
                    end = " · " + self.when(r.get("ends_at"), json.loads(r["auction"]))
                except ValueError:
                    end = ""
            lines.append(f"{eur(r['unit_price'])}{qty} · [{src}] {label} · {r.get('location') or ''}{end}\n{r['url']}")
        more = f"\n… et {len(rows) - 25} autres" if len(rows) > 25 else ""
        title = f"{self.digest_title} — {len(rows)} annonce{'s' if len(rows) > 1 else ''} active{'s' if len(rows) > 1 else ''}"
        return self.send(title, "\n".join(lines) + more, "low", ["clipboard"])

    def degraded(self, source: str, error: str, hours: float) -> bool:
        src = self.labels.get(source, source)
        msg = (f"{src} a répondu par un blocage ({error}). Source mise en pause {hours:.0f} h.\n"
               "Mode dégradé : activer « Sauvegarder la recherche » sur leboncoin pour recevoir leurs alertes mail."
               if source == "lbc" else f"{src} indisponible ({error}). Source mise en pause {hours:.0f} h.")
        return self.send(f"Veille annonces : {src} bloqué", msg, "default", ["no_entry"])
