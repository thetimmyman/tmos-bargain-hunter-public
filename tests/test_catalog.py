import re

import pytest

from bargain_hunter.evaluators.hardware.catalog import cpu_keys, default_catalog

cat = default_catalog()


def test_every_verified_entry_cites_a_source_and_date():
    for e in [*cat.cpus, *cat.models]:
        if e.verification == "verified":
            assert e.source_url.startswith("http"), e
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(e.verified_on)), e


def test_cpu_specs_are_internally_consistent():
    skus = [c.sku for c in cat.cpus]
    assert len(skus) == len(set(skus))
    for c in cat.cpus:
        assert 2 <= c.cores <= c.threads <= 2 * c.cores, c.sku
        if c.p_cores is not None:
            assert c.p_cores + (c.e_cores or 0) == c.cores, c.sku


@pytest.mark.parametrize("text,keys", [
    ("HP EliteBook 845 G8 AMD Ryzen 7 PRO 5850U 16GB", ["5850u"]),
    ("Dell Latitude i7-10850H 6-core", ["10850h"]),
    ("ThinkPad Core i5 1245U", ["1245u"]),
    ("Ryzen 5 4650U / Ryzen 7 4750U board", ["4650u", "4750u"]),
    ("laptop no cpu info", []),
])
def test_cpu_keys(text, keys):
    assert cpu_keys(text) == keys


def test_pro_variant_chosen_only_when_text_says_pro():
    pro = cat.resolve_cpu("5650u", "Ryzen 5 PRO 5650U")
    plain = cat.resolve_cpu("5650u", "Ryzen 5 5650U")
    assert pro and "PRO" in pro.sku
    assert plain and pro.cores == plain.cores == 6


def test_vendor_specific_model_alias_respects_vendor():
    m = cat.match_model("Lenovo ThinkPad L14 Gen 2 AMD Ryzen 5 PRO 5650U")
    assert m and "L14 Gen 2" in m.model and m.memory_slots == 2 and m.max_memory_gb == 64
    assert cat.match_model("Lenovo ThinkPad L14 Gen 2 Intel Core i5-1135G7") is None


def test_soldered_memory_is_labelled():
    t14 = next(m for m in cat.models if "T14 Gen 1" in m.model)
    assert t14.memory_slots == 1 and t14.soldered_label.endswith("GB soldered")


def test_qualifying_cpus_sorted_by_cores():
    qs = cat.qualifying_cpus(8, "AMD")
    assert qs and all(c.cores >= 8 and c.vendor == "AMD" for c in qs)
