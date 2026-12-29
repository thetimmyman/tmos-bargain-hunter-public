import pytest

from bargain_hunter.evaluators.hardware import damage


@pytest.mark.parametrize("text,expected", [
    ("Cracked screen, powers on and boots to BIOS", {"broken_screen"}),
    ("liquid damage, does not power on", {"liquid_damage", "no_power"}),
    ("No liquid damage. Missing SSD and charger.", {"missing_ssd", "missing_charger"}),
    ("Broken hinge, battery will not hold a charge", {"damaged_hinge", "battery_issue"}),
    ("BIOS password locked", {"bios_locked"}),
    ("Excellent condition, works great", set()),
])
def test_defects(text, expected):
    assert set(damage.scan(text).defects) == expected


@pytest.mark.parametrize("text,func", [
    ("For parts. Powers on, boots to BIOS. Cracked screen.", "claimed_working"),
    ("Untested, sold as-is", "unknown"),
    ("Liquid damage, no power", "claimed_broken"),
    ("Dead battery but tested working on AC", "claimed_working"),
])
def test_functionality(text, func):
    assert damage.scan(text).functionality == func


def test_dead_battery_is_not_a_dead_board():
    ev = damage.scan("dead battery, otherwise tested working")
    assert "no_power" not in ev.defects and "battery_issue" in ev.defects


@pytest.mark.parametrize("title,part", [
    ("Keyboard for HP EliteBook 845 G8", True),
    ("LCD screen assembly HP 845 G7", True),
    ("Charger for Lenovo ThinkPad L14", True),
    ("HP EliteBook 845 G8 Ryzen 7 PRO 5850U for parts or repair", False),
    ("Lenovo ThinkPad L14 Gen 2 16GB RAM for parts", False),
])
def test_part_only_titles(title, part):
    assert (damage.scan("", title=title).part_only is not None) is part


@pytest.mark.parametrize("text,expected", [
    ("Reboots on its own, otherwise tested working", {"intermittent"}),
    ("Restarts constantly, sold as is", {"intermittent"}),
])
def test_self_reboot_is_an_intermittent_fault(text, expected):
    assert expected <= set(damage.scan(text).defects)


@pytest.mark.parametrize("title,part", [
    ("MSI Heatsink And Fans For R7 5800H DELTA 15 A5EFK-097US", True),
    ("Cooler fan and heatsink for Dell G15 5515", True),
    ("Replacement fans for HP EliteBook 845 G8", True),
    ("Lenovo ThinkPad T15 P15s i7-10875H 16GB RAM and 512GB SSD for parts", False),
])
def test_cooling_parts_are_not_machines(title, part):
    assert (damage.scan("", title=title).part_only is not None) is part
