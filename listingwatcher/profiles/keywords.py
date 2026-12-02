"""Generic config-driven profile, no code: required / forbidden keywords, keyword-based
families, regex reference, lot quantity. Enough to watch a specific object
(a graphics card, a bike, a camera) in a few lines of YAML:

profile:
  type: keywords
  keywords:
    unit_label: ""                      # or "€/Go" with unit_divisor
    unit_divisor: null
    require_any: ["rtx 3080", "3080"]   # at least one (title + description), otherwise reject `no_match`
    require_all: [["mini pc", "nuc"], ["128 go", "128gb"]]   # alternative to require_any: one word of every group
    reject: ["pour pieces", "hs", "bloc alim"]          # title + description
    reject_title: ["boitier", "pc complet"]             # title only
    families:                            # first match → family
      - {name: "RTX 3080 Ti", any: ["3080 ti", "3080ti"]}
      - {name: "RTX 3080", any: ["3080"]}
    require_family: false                # true = reject without a family ; flag = keep, low priority
    model_regex: "\\b(?:TUF|ROG|GAMING X|VENTUS)[ \\w-]{0,12}\\b"   # optional, reference/variant
    lot_regex: "\\blot de (\\d{1,2})\\b"                            # optional
"""
from __future__ import annotations

import re
from typing import Any

from ..models import ModelInfo
from ..normalize import _kw_regex, norm
from .base import Profile

# a reject word right after a negation states the opposite: "NO vendor locked", "non HS", "ohne Defekt"
_NEGATED = re.compile(r"(?<![a-z0-9])(?:no|not|non|sans|pas|pas de|ohne|nicht|kein|keine|senza|sin|niet|geen|zero)\s*[-:]?\s*$")


def _first_unnegated(rx: re.Pattern, text: str):
    for m in rx.finditer(text):
        if not _NEGATED.search(text[max(0, m.start() - 12):m.start()]):
            return m
    return None


class KeywordsProfile(Profile):
    name = "keywords"
    low_flags = frozenset({"family_unknown"})
    flag_notes = {"family_unknown": "variante non précisée dans l'annonce : à confirmer"}

    def __init__(self, pcfg: dict[str, Any] | None = None):
        super().__init__(pcfg)
        c = self.cfg
        self.unit_label = str(c.get("unit_label") or "")
        self.unit_divisor = float(c["unit_divisor"]) if c.get("unit_divisor") else None
        self.require_any = _kw_regex(list(c.get("require_any") or []))
        self.require_all = [_kw_regex(list(g or [])) for g in (c.get("require_all") or []) if g]
        self.has_require = bool(c.get("require_any") or self.require_all)
        self.reject = _kw_regex(list(c.get("reject") or []))
        self.reject_title = _kw_regex(list(c.get("reject_title") or []))
        self.families = [(str(f["name"]), _kw_regex(list(f.get("any") or []))) for f in (c.get("families") or [])]
        rf = c.get("require_family", False)
        self.require_family = "flag" if str(rf).lower() == "flag" else bool(rf)
        self.model_regex = re.compile(c["model_regex"], re.I) if c.get("model_regex") else None
        self.lot_regex = re.compile(c["lot_regex"], re.I) if c.get("lot_regex") else re.compile(r"\blot de (\d{1,2})\b")
        self.attr_labels = dict(c.get("attr_labels") or {})

    def classify(self, title: str, description: str = "", condition_code: str = "") -> ModelInfo:
        t, d = norm(title), norm(description)
        full = f"{t} {d}".strip()
        info = ModelInfo(verdict="accept")
        if condition_code == "parts":
            info.verdict = "reject"; info.reasons.append("dead"); return info
        m = _first_unnegated(self.reject_title, t) or _first_unnegated(self.reject, full)
        if m:
            info.verdict = "reject"; info.reasons.append(f"reject:{m.group(0)}"); return info
        if self.has_require and not self.require_any.search(full) and not (
                self.require_all and all(g.search(full) for g in self.require_all)):
            info.verdict = "reject"; info.reasons.append("no_match"); return info
        for name, rx in self.families:
            if rx.search(full):
                info.family = name
                break
        if self.model_regex:
            mm = self.model_regex.search(title) or self.model_regex.search(description)
            if mm:
                info.model = mm.group(0).strip()
        if not info.family and self.require_family == "flag":
            info.flags.append("family_unknown")
        elif not info.family and self.require_family:
            info.verdict = "reject"; info.reasons.append("family_unknown"); return info
        if not info.family and not info.model:
            info.flags.append("model_unknown")
        lm = self.lot_regex.search(t)
        if lm:
            try:
                q = int(lm.group(1))
                if 2 <= q <= 50:
                    info.quantity = q
                    info.flags.append("lot")
            except (IndexError, ValueError):
                pass
        return info
