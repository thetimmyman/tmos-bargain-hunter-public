"""Laptop / motherboard rescue evaluator.

Identifies the exact CPU SKU and model family, checks hard requirements
(cores, RAM ceiling, slots, excluded defects), then scores. Provenance is
explicit on every finding: a SKU parsed from the title is a seller claim; its
core count from a verified catalog entry is a verified fact; a SKU guessed
from "Ryzen 7 PRO" plus the model's CPU options is inferred.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from bargain_hunter.evaluators.base import FormField, SearchSpec
from bargain_hunter.evaluators.hardware import damage
from bargain_hunter.evaluators.hardware.catalog import Catalog, CpuSpec, ModelSpec, cpu_keys, default_catalog
from bargain_hunter.models import Evaluation, Finding, Listing
from bargain_hunter.scoring import clamp, combine, value_score

_BOARD_RE = re.compile(r"\b(mother ?board|main ?board|system ?board|logic ?board|mainboard)\b", re.I)
_FAMILY_RE = re.compile(r"\b(ryzen\s*[3579](?:\s*pro)?|r[3579](?:\s*pro)?|core\s*i[3579]|i[3579])\b", re.I)
_PROCESSOR_ASPECTS = ("Processor", "Processor Model", "CPU", "Processor Type")
_RAM_ASPECTS = ("RAM Size", "RAM", "Memory", "Memory Size")
_RAM_ASPECT_RE = re.compile(r"(\d{1,3})\s*GB", re.I)
# Title RAM needs a RAM word next to it, so "512GB SSD" is never read as memory.
_RAM_TITLE_RE = re.compile(r"\b(\d{1,3})\s?GB\s*(?:DDR\d\w*\s*)?(?:RAM|memory|DDR\d)", re.I)
# Soldered memory said outright, or a bare board listed with a memory size: boards with slots are
# sold without RAM, so a size in the title is memory on the board. A GPU or fitted-module mention
# makes the size ambiguous, so those titles are left alone.
_SOLDERED_RE = re.compile(r"\b(LPDDR\d\w*|soldered|on-?board (?:ram|memory)|(?:ram|memory) on-?board|integrated (?:ram|memory))\b", re.I)
_BOARD_GB_RE = re.compile(r"(?<![\w.])(4|8|12|16|24|32|64)\s?GB\b(?!\s*(?:ssd|emmc|hdd|nvme|storage|rom|flash))", re.I)
_GPU_RE = re.compile(r"(?:rtx|gtx|mx)\s?\d{3,4}|\b(?:nvidia|geforce|quadro|radeon|gpu|vram|gddr\d|graphics)\b|\b\d{4}\s?ti\b"
                     r"|\brx\s?\d{3,4}m?\b|\bt\d{3,4}\b|\ba\d{4}\b", re.I)
_FITTED_RE = re.compile(r"\b(with|w/|incl\w*|plus|so-?dimm|ddr\d\w*)(?![\w])|\+", re.I)
_MEMORY_TYPE_ASPECTS = ("Memory Type", "RAM Type", "Type of Memory")


@dataclass
class CpuResolution:
    cpu: CpuSpec | None
    sku_source: str  # title | aspect | description | inferred | none
    candidates: list[CpuSpec]
    unknown_keys: list[str]
    conflict: str | None = None


def _aspect(listing: Listing, names: tuple[str, ...]) -> str:
    for n in names:
        for k, v in listing.aspects.items():
            if k.lower() == n.lower() and v:
                return " ".join(v)
    return ""


def installed_ram_gb(listing: Listing) -> tuple[int, str] | None:
    """Installed RAM as the seller states it: (GB, where it was stated)."""
    m = _RAM_ASPECT_RE.search(_aspect(listing, _RAM_ASPECTS))
    if m:
        return int(m.group(1)), "item specifics"
    m = _RAM_TITLE_RE.search(listing.title)
    return (int(m.group(1)), "title") if m else None


def soldered_hint(title: str, extra: str = "") -> str | None:
    """Why the listing's memory looks soldered, or None. Inferred: a catalog slot count wins."""
    if m := _SOLDERED_RE.search(f"{title} {extra}"):
        return f"listing says {m.group(1)}"
    if _BOARD_RE.search(title) and not _GPU_RE.search(title) and not _FITTED_RE.search(title):
        if m := _BOARD_GB_RE.search(title):
            return f"board listed with {m.group(1)} GB on it"
    return None


def resolve_cpu(listing: Listing, catalog: Catalog, model: ModelSpec | None) -> CpuResolution:
    title = listing.title
    aspect = _aspect(listing, _PROCESSOR_ASPECTS)
    sources = [("title", title, cpu_keys(title)), ("aspect", aspect, cpu_keys(aspect))]
    title_keys, aspect_keys = sources[0][2], sources[1][2]
    conflict = None
    if title_keys and aspect_keys and not set(title_keys) & set(aspect_keys):
        conflict = f"title says {', '.join(title_keys)} but item specifics say {', '.join(aspect_keys)}"
    if len(title_keys) > 1:
        conflict = f"title names several CPUs ({', '.join(title_keys)})"
    for src, text, keys in sources:
        if not keys:
            continue
        found = [c for k in keys if (c := catalog.resolve_cpu(k, text))]
        unknown = [k for k in keys if not catalog.resolve_cpu(k, text)]
        if len(keys) == 1:
            return CpuResolution(found[0] if found else None, src, found, unknown, conflict)
        return CpuResolution(None, src, found, unknown, conflict)
    desc_keys = cpu_keys(listing.description or "")
    if len(desc_keys) == 1 and (c := catalog.resolve_cpu(desc_keys[0], listing.description or "")):
        return CpuResolution(c, "description", [c], [], conflict)
    # No SKU anywhere: narrow by marketing family within the model's options.
    if model and model.cpu_options:
        options = [c for s in model.cpu_options if (c := catalog.cpu(s))]
        fam = _FAMILY_RE.search(f"{title} {aspect}")
        if fam:
            digit = re.search(r"[3579]", fam.group(1)).group(0)
            wants_pro = "pro" in fam.group(1).lower()
            options = [c for c in options if re.search(rf"\b(ryzen|i){digit}\b|ryzen {digit}|i{digit}-", c.sku.lower())
                       and (c.is_pro == wants_pro or not any(o.is_pro for o in options))]
        if len(options) == 1:
            return CpuResolution(options[0], "inferred", options, [], conflict)
        return CpuResolution(None, "none", options, [], conflict)
    return CpuResolution(None, "none", [], desc_keys, conflict)


class HardwareEvaluator:
    name = "hardware"
    label = "Laptop / motherboard rescue"

    def __init__(self, catalog: Catalog | None = None):
        self._catalog = catalog

    @property
    def catalog(self) -> Catalog:
        return self._catalog or default_catalog()

    def default_requirements(self) -> dict[str, Any]:
        return {
            "min_cores": 6,
            "preferred_cores": 8,
            "cpu_vendors": [],
            "min_max_ram_gb": 32,
            "preferred_max_ram_gb": 64,
            "min_ram_slots": 0,
            "preferred_ram_slots": 2,
            "ssd": "preferred",
            "charger": "preferred",
            "cooling": "strongly_preferred",
            "accepted_defects": list(damage.DEFAULT_ACCEPTED),
            "excluded_defects": list(damage.DEFAULT_EXCLUDED),
            "unknown_condition": "review",
            "unknown_cpu": "review",
            "allow_bare_board": True,
            "priority_models": [],
            "best_offer_headroom_pct": 20,
        }

    def form_fields(self) -> list[FormField]:
        defect_opts = [{"value": k, "label": v[0]} for k, v in damage.DEFECTS.items()]
        model_opts = [{"value": m.model, "label": m.model} for m in self.catalog.models]
        return [
            {"key": "min_cores", "label": "Minimum physical CPU cores", "type": "int",
             "help": "Checked against the exact SKU's verified spec, never a marketing label."},
            {"key": "preferred_cores", "label": "Preferred cores", "type": "int"},
            {"key": "cpu_vendors", "label": "CPU vendors (empty = any)", "type": "multiselect",
             "options": [{"value": "AMD", "label": "AMD"}, {"value": "Intel", "label": "Intel"}]},
            {"key": "min_max_ram_gb", "label": "Minimum supported RAM ceiling (GB)", "type": "int"},
            {"key": "preferred_max_ram_gb", "label": "Preferred RAM ceiling (GB)", "type": "int", "advanced": True},
            {"key": "min_ram_slots", "label": "Required SO-DIMM slots", "type": "int", "advanced": True},
            {"key": "preferred_ram_slots", "label": "Preferred SO-DIMM slots", "type": "int", "advanced": True},
            {"key": "ssd", "label": "SSD", "type": "select",
             "options": [{"value": v, "label": v} for v in ("any", "preferred", "required")]},
            {"key": "charger", "label": "Charger", "type": "select",
             "options": [{"value": v, "label": v} for v in ("any", "preferred", "required")], "advanced": True},
            {"key": "cooling", "label": "Cooling assembly", "type": "select",
             "options": [{"value": v, "label": v} for v in ("any", "strongly_preferred", "required")], "advanced": True},
            {"key": "accepted_defects", "label": "Acceptable damage", "type": "multiselect", "options": defect_opts},
            {"key": "excluded_defects", "label": "Excluded (reject) defects", "type": "multiselect", "options": defect_opts},
            {"key": "unknown_condition", "label": "Untested / unknown condition", "type": "select",
             "options": [{"value": v, "label": v} for v in ("review", "reject", "accept")]},
            {"key": "unknown_cpu", "label": "CPU not identified exactly", "type": "select",
             "options": [{"value": v, "label": v} for v in ("review", "reject")], "advanced": True},
            {"key": "allow_bare_board", "label": "Allow bare motherboards", "type": "bool", "advanced": True},
            {"key": "priority_models", "label": "Priority models", "type": "multiselect", "options": model_opts},
            {"key": "best_offer_headroom_pct", "label": "Best Offer headroom over max price (%)", "type": "int",
             "advanced": True, "help": "Best Offer listings up to this much over the cap go to review with an offer suggestion."},
        ]

    def _req(self, search: SearchSpec) -> dict[str, Any]:
        return {**self.default_requirements(), **search.requirements}

    def quick(self, listing: Listing, search: SearchSpec, settings: dict[str, Any]) -> Evaluation | None:
        req = self._req(search)
        ev = damage.scan(listing.title, title=listing.title)
        if ev.part_only and not _BOARD_RE.search(listing.title):
            return Evaluation(decision="reject", reject_reason=f"part, not a machine ('{ev.part_only}')")
        if _BOARD_RE.search(listing.title) and not req.get("allow_bare_board", True):
            return Evaluation(decision="reject", reject_reason="bare motherboard not wanted")
        excluded = [k for k in ev.defects if k in req["excluded_defects"]]
        if excluded:
            return Evaluation(decision="reject", reject_reason=f"title reports {damage.label(excluded[0]).lower()}")
        model = self.catalog.match_model(listing.title)
        if req.get("min_ram_slots", 0) > 0 and (model is None or model.memory_slots is None) \
                and (hint := soldered_hint(listing.title)):
            return Evaluation(decision="reject", reject_reason=f"memory looks soldered ({hint}); {req['min_ram_slots']} SO-DIMM slots required")
        res = resolve_cpu(listing, self.catalog, model)
        if res.cpu and res.cpu.verified and res.sku_source != "inferred" and res.cpu.cores < req["min_cores"]:
            return Evaluation(decision="reject",
                              reject_reason=f"{res.cpu.sku} has {res.cpu.cores} cores (verified), below {req['min_cores']}")
        if res.candidates and not res.cpu and all(c.verified and c.cores < req["min_cores"] for c in res.candidates):
            return Evaluation(decision="reject", reject_reason=f"every CPU named has fewer than {req['min_cores']} cores")
        vendors = req.get("cpu_vendors") or []
        if res.cpu and vendors and res.cpu.vendor not in vendors:
            return Evaluation(decision="reject", reject_reason=f"{res.cpu.vendor} CPU not wanted")
        return None

    def wants_details(self, listing: Listing, search: SearchSpec) -> bool:
        return not listing.details_fetched

    def evaluate(self, listing: Listing, search: SearchSpec, settings: dict[str, Any]) -> Evaluation:
        req = self._req(search)
        val = settings["hardware"]["valuation"]
        cat = self.catalog
        quick = self.quick(listing, search, settings)
        if quick:
            return combine(quick, settings, delivered=None)

        text = "\n".join(filter(None, [listing.title, listing.condition or "", listing.condition_description or "",
                                       listing.description or ""]))
        model = cat.match_model(listing.title) or cat.match_model(_aspect(listing, ("Model", "Product Line")) + " " + listing.title)
        res = resolve_cpu(listing, cat, model)
        evidence = damage.scan(text, title=listing.title)
        is_board = bool(_BOARD_RE.search(listing.title))
        ram = installed_ram_gb(listing)
        # Memory that is all on the board cannot be upgraded: what is installed is the ceiling.
        soldered_only = model is not None and model.memory_slots == 0
        ceiling = (ram[0] if ram else None) if soldered_only else (model.max_memory_gb if model else None)

        out = Evaluation(decision="match")
        f = out.findings
        delivered = float(listing.delivered_price) if listing.delivered_price is not None else None

        # --- identification -------------------------------------------------
        cpu = res.cpu
        if cpu:
            prov = "inferred" if res.sku_source == "inferred" else "seller"
            f.append(Finding("cpu_sku", "CPU", cpu.sku, prov,
                             {"title": "named in title", "aspect": "item specifics", "description": "description",
                              "inferred": "inferred from model + family; not stated by seller"}[res.sku_source]))
            spec_prov = "verified" if cpu.verified and prov != "inferred" else "inferred"
            f.append(Finding("cpu_cores", "Physical cores / threads", f"{cpu.cores}C/{cpu.threads}T", spec_prov,
                             cpu.source_url if cpu.verified else (cpu.note or "catalog entry not yet verified")))
            if cpu.architecture:
                f.append(Finding("cpu_arch", "Architecture", f"{cpu.generation} · {cpu.architecture}".strip(" ·"), spec_prov))
            if cpu.tdp_w:
                f.append(Finding("cpu_tdp", "TDP", f"{cpu.tdp_w:g} W", spec_prov))
        else:
            detail = ", ".join(c.sku for c in res.candidates) if res.candidates else ""
            unknown = ", ".join(res.unknown_keys)
            f.append(Finding("cpu_sku", "CPU", None, "unknown",
                             (f"possible: {detail}" if detail else "") + (f" not in catalog: {unknown}" if unknown else "")))
        if res.conflict:
            out.flags.append(res.conflict)
        if model:
            f.append(Finding("model", "Model", model.model, "seller", "matched from title"))
            mprov = "verified" if model.verified else "inferred"
            if model.memory_slots is not None:
                f.append(Finding("ram_slots", "SO-DIMM slots", model.memory_slots, mprov,
                                 model.soldered_label or (model.source_url if model.verified else "catalog entry not verified")))
            if model.max_memory_gb:
                f.append(Finding("ram_max", "Max RAM", f"{model.max_memory_gb} GB", mprov,
                                 "soldered: only as built, not upgradeable" if soldered_only else model.memory_type))
            if ram:
                f.append(Finding("ram_installed", "Installed RAM", f"{ram[0]} GB", "seller", ram[1]))
            if model.storage:
                f.append(Finding("storage", "Storage interface", model.storage, mprov))
            if model.ethernet:
                f.append(Finding("ethernet", "Ethernet", model.ethernet, mprov))
            if model.charger:
                f.append(Finding("charger_type", "Power adapter", model.charger, mprov))
        else:
            f.append(Finding("model", "Model", None, "unknown", "no catalog model matched"))
        if is_board:
            f.append(Finding("kind", "Listing kind", "bare motherboard", "seller"))
        func = evidence.functionality
        f.append(Finding("functionality", "Functionality", func.replace("_", " "), "seller" if func != "unknown" else "unknown",
                         "; ".join(evidence.working[:2] + evidence.untested[:2])))
        for k, phrase in evidence.defects.items():
            f.append(Finding(f"defect_{k}", damage.label(k), phrase, "seller"))

        # --- hard requirements ----------------------------------------------
        def reject(reason: str) -> Evaluation:
            out.decision, out.reject_reason = "reject", reason
            return out

        review: list[str] = []
        exact = cpu is not None and res.sku_source != "inferred"
        if cpu and cpu.cores < req["min_cores"]:
            if exact and cpu.verified:
                return combine(reject(f"{cpu.sku}: {cpu.cores} cores (verified) < {req['min_cores']}"), settings, delivered=delivered)
            review.append(f"{cpu.sku} likely has {cpu.cores} cores (not verified)")
        if not exact:
            if req["unknown_cpu"] == "reject":
                return combine(reject("CPU not identified by exact SKU"), settings, delivered=delivered)
            review.append("CPU not identified by exact SKU" + (" (inferred from model)" if cpu else ""))
        elif not cpu.verified:
            review.append(f"{cpu.sku} specs not yet verified in catalog")
        if res.conflict:
            review.append(res.conflict)
        excluded = [k for k in evidence.defects if k in req["excluded_defects"]]
        if excluded:
            return combine(reject(f"seller reports {damage.label(excluded[0]).lower()}"), settings, delivered=delivered)
        unaccepted = [k for k in evidence.defects if k not in req["accepted_defects"] and k not in req["excluded_defects"]]
        for k in unaccepted:
            out.risks.append(f"{damage.label(k)} ({evidence.defects[k]})")
        if func == "unknown":
            policy = req["unknown_condition"]
            if policy == "reject":
                return combine(reject("functionality unverified"), settings, delivered=delivered)
            if policy == "review":
                review.append("functionality not stated (untested / as-is)")
        hint = None if model and model.memory_slots is not None else soldered_hint(
            listing.title, " ".join([listing.condition_description or "", _aspect(listing, _MEMORY_TYPE_ASPECTS)]))
        if hint:
            f.append(Finding("ram_slots", "SO-DIMM slots", 0, "inferred", f"memory looks soldered: {hint}"))
            if req.get("min_ram_slots", 0) > 0:
                return combine(reject(f"memory looks soldered ({hint}); {req['min_ram_slots']} SO-DIMM slots required"),
                               settings, delivered=delivered)
        if model:
            if model.memory_slots is not None and model.memory_slots < req.get("min_ram_slots", 0):
                if model.verified:
                    return combine(reject(f"{model.model} has {model.memory_slots} SO-DIMM slots"), settings, delivered=delivered)
                review.append("slot count below requirement (unverified)")
            if soldered_only and ceiling is None and req["min_max_ram_gb"]:
                review.append("RAM is soldered and the installed amount is not stated")
            elif ceiling and ceiling < req["min_max_ram_gb"]:
                why = (f"{model.model} has {ceiling} GB soldered RAM (not upgradeable)" if soldered_only
                       else f"{model.model} supports {ceiling} GB max")
                if model.verified:
                    return combine(reject(why), settings, delivered=delivered)
                review.append(f"RAM ceiling below requirement (unverified): {why}")
        elif req["min_max_ram_gb"]:
            review.append("RAM ceiling unknown (model not identified)")
        if req["ssd"] == "required" and "missing_ssd" in evidence.defects:
            return combine(reject("no SSD and SSD required"), settings, delivered=delivered)
        if req["charger"] == "required" and "missing_charger" in evidence.defects:
            return combine(reject("no charger and charger required"), settings, delivered=delivered)
        if req["cooling"] == "required" and "missing_cooling" in evidence.defects:
            return combine(reject("cooling assembly missing"), settings, delivered=delivered)
        if "missing_cooling" in evidence.defects:
            out.risks.append("cooling assembly missing: board cannot run without the right heatsink/fan")
        if not listing.shipping_known:
            out.flags.append("shipping not reported; delivered price may be higher")
        if "BEST_OFFER" in listing.buying_options and search.max_delivered_price is not None and delivered is not None \
                and delivered > float(search.max_delivered_price):
            review.append(f"over the cap; needs an accepted Best Offer of ≤ ${float(search.max_delivered_price):.2f} delivered")
        if review:
            out.decision = "review"
            out.flags = review + out.flags

        # --- valuation ------------------------------------------------------
        costs = val["extra_costs"]
        for k in ("missing_charger", "missing_ssd", "missing_cooling", "missing_ram", "battery_issue", "broken_screen"):
            if k in evidence.defects and costs.get(k):
                out.extra_costs[damage.label(k)] = float(costs[k])
        if req["charger"] != "any" and "missing_charger" not in evidence.defects and not re.search(r"charger|adapter", text, re.I):
            out.flags.append("charger not mentioned")
        p = float(val["success_probability"][func])
        p -= sum(float(val["defect_penalty"].get(k, 0)) for k in evidence.defects)
        p = max(0.05, min(0.95, p))
        cores = cpu.cores if cpu else (min(c.cores for c in res.candidates) if res.candidates else 4)
        threads = cpu.threads if cpu else cores
        mult = float(val["arch_multiplier"].get(cpu.architecture, 1.0)) if cpu else 0.9
        ev_worth = float(val["base_value"]) + cores * float(val["per_core"]) * mult + (float(val["smt_bonus"]) if threads > cores else 0)
        extra = sum(out.extra_costs.values())
        worth = max(0.0, p * ev_worth - extra)
        out.expected_value = round(worth, 2)
        margin = float(val["min_margin_pct"]) / 100
        cap = float(search.max_delivered_price) if search.max_delivered_price is not None else float("inf")
        out.max_offer = round(max(0.0, min(worth * (1 - margin), cap)), 2)
        f.append(Finding("success_p", "Est. probability board works", f"{p:.0%}", "inferred",
                         "heuristic from seller claims; not calibrated until outcomes are recorded"))

        # --- sub-scores -----------------------------------------------------
        s = out.scores
        s["value"] = value_score(delivered, worth) if delivered is not None else 40.0
        pref = req.get("preferred_cores") or req["min_cores"]
        comp = 25 + min(cores, 16) / max(pref, 1) * 60 + (5 if threads > cores else 0) + (mult - 1.0) * 30
        s["compute"] = clamp(comp if cpu else comp - 15)
        s["repair_risk"] = clamp(p * 100 - 5 * len(out.risks)
                                 - (10 if (listing.seller_feedback_pct is not None and listing.seller_feedback_pct < 98) else 0))
        cl = 10.0
        if model:
            cl += {0: 0, 1: 15, 2: 35}.get(model.memory_slots or 0, 35) if model.memory_slots is not None else 15
            mx = ceiling or 0
            cl += 30 if mx >= (req.get("preferred_max_ram_gb") or 64) else 20 if mx >= req["min_max_ram_gb"] else 5
            cl += 10 if "nvme" in model.storage.lower() else 0
            cl += 5 if model.ethernet.lower().startswith("yes") else 0
            if model.model in (req.get("priority_models") or []):
                cl += 10
        else:
            cl += 25
        if cpu and cpu.tdp_w and cpu.tdp_w <= 28:
            cl += 10
        s["cluster"] = clamp(cl)
        conf = 0.0
        conf += 30 if exact else 10 if cpu else 0
        conf += 20 if cpu and cpu.verified else 0
        conf += 15 if model else 0
        conf += 5 if model and model.verified else 0
        conf += 15 if listing.details_fetched else 0
        conf += 10 if listing.shipping_known else 0
        conf += 5 if not res.conflict else -15
        s["confidence"] = clamp(conf)

        name = model.model if model else listing.title[:60]
        out.headline = f"{name} — {cpu.sku} ({cpu.cores}C/{cpu.threads}T)" if cpu else name
        return combine(out, settings, delivered=delivered, auction=listing.is_auction)
