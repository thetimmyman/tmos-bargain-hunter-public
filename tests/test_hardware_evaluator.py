"""The default "High-Core Laptop Rescue — Under $100" profile, end to end
through the deterministic evaluator."""

from dataclasses import replace
from decimal import Decimal

import pytest

from bargain_hunter.evaluators.base import generic_filter
from bargain_hunter.evaluators.hardware.catalog import Catalog, default_catalog
from bargain_hunter.evaluators.hardware.evaluator import HardwareEvaluator

from helpers import hw_search, listing, settings

hw = HardwareEvaluator()
S = settings()


def evaluate(l, search=None):
    search = search or hw_search()
    reason = generic_filter(l, search)
    if reason:
        return "filtered", reason
    quick = hw.quick(l, search, S)
    if quick:
        return "quick", quick
    return "full", hw.evaluate(l, search, S)


def find(ev, key):
    return next((f for f in ev.findings if f.key == key), None)


def test_eight_core_with_cracked_screen_is_a_deal_with_verified_specs():
    l = listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U cracked screen for parts", 55, 12,
                description="Powers on and boots to BIOS. Cracked LCD. No SSD, no charger.", details_fetched=True)
    stage, ev = evaluate(l)
    assert stage == "full" and ev.decision == "match", ev.flags
    assert ev.tier in ("strong", "exceptional")
    cores = find(ev, "cpu_cores")
    assert cores.value == "8C/16T" and cores.provenance == "verified"
    assert find(ev, "cpu_sku").provenance == "seller"
    assert find(ev, "ram_slots").value == 2 and find(ev, "ram_max").value == "64 GB"
    assert ev.max_offer is not None and ev.max_offer > 0
    assert {f["key"] for f in ev.score_factors} == {"value", "compute", "repair_risk", "cluster", "confidence"}


def test_verified_four_core_cpu_is_rejected_early():
    stage, ev = evaluate(listing("HP ProBook 445 G7 Ryzen 3 4300U for parts", 40, 10))
    assert stage == "quick" and ev.decision == "reject" and "cores" in ev.reject_reason


def test_liquid_damage_is_rejected():
    l = listing("ThinkPad L14 Gen 2 AMD Ryzen 5 PRO 5650U", 50, 10,
                description="Liquid damage on keyboard, does not power on.", details_fetched=True)
    _, ev = evaluate(l)
    assert ev.decision == "reject" and "liquid" in ev.reject_reason.lower()


def test_untested_goes_to_review_queue():
    l = listing("Lenovo ThinkPad L14 Gen 1 AMD Ryzen 7 PRO 4750U untested", 60, 10,
                description="Untested, sold as-is.", details_fetched=True)
    _, ev = evaluate(l)
    assert ev.decision == "review" and ev.tier == "review"
    assert any("functionality" in f for f in ev.flags)


def test_cpu_inferred_from_model_is_never_labelled_verified():
    l = listing("HP EliteBook 845 G8 AMD Ryzen 7 laptop for parts", 60, 10,
                description="Powers on.", details_fetched=True)
    _, ev = evaluate(l)
    assert ev.decision == "review"
    cpu = find(ev, "cpu_sku")
    cores = find(ev, "cpu_cores")
    assert cpu.provenance in ("inferred", "unknown")
    assert cores is None or cores.provenance != "verified"


def test_over_budget_fixed_price_is_filtered():
    stage, reason = evaluate(listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U", 95, 15))
    assert stage == "filtered" and "delivered" in reason


def test_best_offer_slightly_over_cap_goes_to_review():
    l = listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U powers on", 99, 10,
                buying_options=["FIXED_PRICE", "BEST_OFFER"], description="Powers on, boots.", details_fetched=True)
    _, ev = evaluate(l)
    assert ev.decision == "review" and any("Best Offer" in f for f in ev.flags)


def test_part_listing_is_rejected():
    stage, ev = evaluate(listing("Keyboard for HP EliteBook 845 G8", 20, 5))
    assert stage == "quick" and ev.decision == "reject"


def test_unknown_shipping_is_flagged_not_assumed_free():
    l = listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U powers on", 60, None, description="Powers on.", details_fetched=True)
    _, ev = evaluate(l)
    assert any("shipping" in f for f in ev.flags)


def test_ram_ceiling_requirement_rejects_verified_16gb_model():
    l = listing("HP ProBook 445 G7 Ryzen 7 4700U powers on", 60, 10, description="Powers on.", details_fetched=True)
    _, ev = evaluate(l)
    assert ev.decision == "reject" and "16 GB" in ev.reject_reason


def test_dell_latitude_ram_ceiling_is_verified_from_catalog():
    l = listing("Dell Latitude 5511 i7-10850H 15.6 laptop no SSD", 70, 15,
                description="Powers on, boots to BIOS. Cracked screen.", details_fetched=True)
    _, ev = evaluate(l)
    assert ev.decision == "match", (ev.reject_reason, ev.flags)
    assert find(ev, "ram_max").value == "64 GB" and find(ev, "ram_max").provenance == "verified"
    assert find(ev, "cpu_cores").value == "6C/12T"


def test_hp_845_g7_memory_is_verified_from_approved_manufacturer_documents():
    _, ev = evaluate(listing("HP EliteBook 845 G7 Ryzen 7 PRO 4750U laptop", 60, 10,
                             description="Powers on, boots to BIOS. Cracked screen.", details_fetched=True))
    assert ev.decision == "match", (ev.reject_reason, ev.flags)
    slots, ceiling = find(ev, "ram_slots"), find(ev, "ram_max")
    assert slots.value == 2 and slots.provenance == "verified"
    assert ceiling.value == "64 GB" and ceiling.provenance == "verified"


@pytest.mark.parametrize("source_url", [
    "https://example.invalid/hp-authored-mirror.pdf",
    "https://www.hp.com/ctg/Manual/not-a-reviewed-source.pdf",
])
def test_source_url_alone_cannot_verify_unreviewed_model_memory(source_url):
    cat = default_catalog()
    model = replace(cat.match_model("HP EliteBook 845 G7"), verification="unverified", source_url=source_url)
    evaluator = HardwareEvaluator(Catalog(cat.cpus, [model]))
    ev = evaluator.evaluate(
        listing("HP EliteBook 845 G7 Ryzen 7 PRO 4750U laptop", 60, 10,
                description="Powers on, boots to BIOS.", details_fetched=True),
        hw_search(requirements={"min_max_ram_gb": 128}), S)
    assert find(ev, "ram_slots").provenance == find(ev, "ram_max").provenance == "inferred"
    assert ev.decision == "review" and any("unverified" in flag for flag in ev.flags)


def test_verified_hp_845_g7_model_does_not_verify_an_inferred_cpu():
    _, ev = evaluate(listing("HP EliteBook 845 G7 AMD Ryzen 7 PRO laptop", 60, 10,
                             description="Powers on, boots to BIOS.", details_fetched=True))
    assert ev.decision == "review"
    assert find(ev, "cpu_sku").provenance == find(ev, "cpu_cores").provenance == "inferred"


SOLDERED = dict(description="Powers on, boots to BIOS. Cracked screen.", details_fetched=True)


def test_soldered_only_model_rejects_when_installed_ram_is_below_ceiling_requirement():
    # Latitude 7410 memory is all on the board: the catalog's 32 GB max is only a build option.
    l = listing("Dell Latitude 7410 i7-10810U laptop", 60, 10, aspects={"RAM Size": ["16 GB"]}, **SOLDERED)
    _, ev = evaluate(l)
    assert ev.decision == "reject" and "soldered" in ev.reject_reason and "16 GB" in ev.reject_reason
    assert find(ev, "ram_installed").value == "16 GB" and find(ev, "ram_installed").provenance == "seller"


def test_soldered_only_model_with_enough_installed_ram_passes():
    _, ev = evaluate(listing("Dell Latitude 7410 i7-10810U 32GB RAM laptop", 60, 10, **SOLDERED))
    assert ev.decision == "match", (ev.reject_reason, ev.flags)
    assert find(ev, "ram_installed").value == "32 GB"


def test_soldered_only_model_without_stated_ram_goes_to_review():
    _, ev = evaluate(listing("Dell Latitude 7410 i7-10810U laptop", 60, 10, **SOLDERED))
    assert ev.decision == "review"
    assert any("soldered" in f for f in ev.flags)


def test_dual_core_latitude_option_is_rejected_on_verified_cores():
    stage, ev = evaluate(listing("Dell Latitude 5410 i3-10110U laptop for parts", 40, 10))
    assert stage == "quick" and ev.decision == "reject" and "cores" in ev.reject_reason


# The "8+ core, two SO-DIMM slots" profile: stronger H/HX parts, often in gaming and workstation laptops.
def strong(category_ids=(), **req):
    return hw_search(name="Strong CPU, 2 slots", max_delivered_price=Decimal("200.00"), category_ids=list(category_ids),
                     requirements={"min_cores": 8, "preferred_cores": 12, "min_ram_slots": 2, **req})


WORKS = dict(description="Powers on, boots to BIOS. Cracked screen, no SSD.", details_fetched=True)


def test_eight_core_h_gaming_laptop_with_two_slots_matches_on_verified_specs():
    _, ev = evaluate(listing("Lenovo Legion 5 15ACH6H Ryzen 7 5800H RTX 3060 cracked screen", 150, 20, **WORKS), strong())
    assert ev.decision == "match", (ev.reject_reason, ev.flags)
    assert find(ev, "cpu_cores").value == "8C/16T" and find(ev, "cpu_cores").provenance == "verified"
    assert find(ev, "ram_slots").value == 2 and find(ev, "ram_slots").provenance == "verified"


def test_hybrid_intel_core_count_includes_efficiency_cores():
    _, ev = evaluate(listing("Dell Precision 3571 i7-12700H laptop no SSD", 180, 15, **WORKS), strong())
    assert ev.decision == "match", (ev.reject_reason, ev.flags)
    assert find(ev, "cpu_cores").value == "14C/20T"


def test_four_slot_workstation_meets_two_slot_requirement():
    _, ev = evaluate(listing("Dell Precision 7560 i9-11950H workstation no SSD", 190, 10, **WORKS), strong())
    assert ev.decision == "match", (ev.reject_reason, ev.flags)
    assert find(ev, "ram_slots").value == 4


def test_soldered_eight_core_model_is_rejected_by_slot_requirement():
    _, ev = evaluate(listing("Lenovo ThinkPad P14s Gen 3 AMD Ryzen 7 PRO 6850U 32GB RAM", 150, 10, **WORKS), strong())
    assert ev.decision == "reject" and "SO-DIMM slots" in ev.reject_reason


def test_six_core_cpu_is_rejected_by_eight_core_minimum():
    stage, ev = evaluate(listing("Dell Latitude 5521 i5-11400H laptop", 120, 10), strong())
    assert stage == "quick" and ev.decision == "reject" and "cores" in ev.reject_reason


def test_tested_memory_figure_is_not_treated_as_a_ram_ceiling():
    # PSREF's "Up to 16GB" for the 15ACH6 is what Lenovo tested, not a limit: no ceiling rejection.
    _, ev = evaluate(listing("Lenovo Legion 5 15ACH6 Ryzen 7 5800H laptop", 160, 15, **WORKS), strong())
    assert ev.decision != "reject", ev.reject_reason


def test_listing_outside_the_search_categories_is_filtered():
    # A part number such as "6800H" also names ball bearings; the category keeps them out on re-evaluation.
    bearing = listing("EZO 6800H-ZZ Ball Bearing 10mm", 20, 5, category_ids=["181750", "12576"])
    board = listing("Laptop Motherboard Ryzen 7 6800H", 90, 10, category_ids=["1244", "58058", "175673"])
    search = strong(category_ids=["58058"])
    assert evaluate(bearing, search) == ("filtered", "outside the search's categories")
    assert evaluate(board, search)[0] != "filtered"
    assert evaluate(bearing, strong())[0] != "filtered"  # no categories on the search: no check


# Soldered memory on a model the catalog does not know: the listing itself gives it away.
def test_bare_board_sold_with_memory_is_rejected_by_slot_requirement():
    # A board listed with a RAM size carries that memory on the board (ZenBook 14 UM425Q: 16 GB LPDDR4X, no slots).
    l = listing("ASUS ZenBook UM425Q AMD RYZEN 7 5800HS Motherboard 16GB HQ3120GZ72000 as is", 75, 0,
                condition_description="Motherboard boots, battery connector is broken/missing.", details_fetched=True)
    stage, ev = evaluate(l, strong())
    assert ev.decision == "reject" and "soldered" in ev.reject_reason, (stage, ev.reject_reason, ev.flags)


def test_lpddr_in_title_is_rejected_by_slot_requirement():
    stage, ev = evaluate(listing("Laptop Motherboard Ryzen 7 6800H 32GB LPDDR5 tested", 120, 10), strong())
    assert stage == "quick" and ev.decision == "reject" and "LPDDR5" in ev.reject_reason


def test_soldered_hint_is_ignored_without_a_slot_requirement():
    _, ev = evaluate(listing("Laptop Motherboard Ryzen 7 5800H 16GB LPDDR4X tested", 60, 10))
    assert "soldered" not in (ev.reject_reason or ""), ev.reject_reason


def test_board_with_gpu_memory_or_installed_sodimm_is_not_read_as_soldered():
    for title in ("YD3W1 Dell Core i7-12700H RTX 3050 Ti 4GB Motherboard", "RAZER BLADE 15 RYZEN 9 6900HX RTX3060 6GB MOTHERBOARD",
                  "Asus G713QE AMD 9 5900HX Motherboard 3050TI 4GB AS IS", "DELL PRECISION 3561 MOTHERBOARD i7 11850H NVIDIA T600 4GB",
                  "Laptop Motherboard Ryzen 7 5800H with 16GB RAM installed",
                  "Laptop Motherboard Ryzen 7 5800H w/ 2x8GB DDR4 SODIMM"):
        stage, ev = evaluate(listing(title, 90, 10, description="Tested, boots to BIOS.", details_fetched=True), strong())
        assert "soldered" not in (ev.reject_reason or ""), (title, ev.reject_reason)


def test_catalog_slot_count_wins_over_the_listing_hint():
    # A known two-slot model sold with RAM fitted: the catalog says two slots, so no soldered rejection.
    l = listing("Dell Latitude 5521 Motherboard i7-11850H 16GB", 120, 10, description="Tested, boots.", details_fetched=True)
    _, ev = evaluate(l, strong())
    assert "soldered" not in (ev.reject_reason or ""), ev.reject_reason


def test_auction_at_its_opening_bid_never_claims_exceptional():
    """Both exceptional alerts of the 2026-10 window were $9.99 opening bids on
    week-long auctions, and both were marked "Not a deal"."""
    l = listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U cracked screen for parts", None, None,
                description="Powers on and boots to BIOS. Cracked LCD. No SSD, no charger.",
                buying_options=["AUCTION"], current_bid=Decimal("9.99"), bid_count=1)
    stage, ev = evaluate(l)
    assert stage == "full" and ev.decision == "match"
    assert ev.tier == "strong", ev.tier
    assert any("auction" in f for f in ev.flags)


def test_fixed_price_deal_is_untouched_by_the_auction_cap():
    l = listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U cracked screen for parts", 30, 0,
                description="Powers on and boots to BIOS. Cracked LCD.", details_fetched=True)
    stage, ev = evaluate(l)
    assert stage == "full" and ev.tier == "exceptional"
    assert not any("auction" in f for f in ev.flags)


def test_best_offer_cap_is_compared_in_cents():
    """99.99 + 20% headroom is 119.988 unrounded, which rejected a $119.99
    listing while reporting "delivered $119.99 exceeds $119.99"."""
    l = listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U for parts", 119.99, 0,
                buying_options=["FIXED_PRICE", "BEST_OFFER"])
    assert generic_filter(l, hw_search()) is None
    assert generic_filter(listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U for parts", 120.00, 0,
                                  buying_options=["FIXED_PRICE", "BEST_OFFER"]),
                          hw_search()) == "delivered $120.00 exceeds $119.99"
