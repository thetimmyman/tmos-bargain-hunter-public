"""Deterministic defect and functionality evidence from listing text.

Each defect is a set of phrase patterns plus negations ("no liquid damage").
Matches are seller claims, never verified facts. Unknown functionality is its
own state, distinct from both working and broken.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# key -> (label, severity, patterns). Severity: critical defects are excluded by
# default; acceptable ones are expected on a rescue board; risk ones lower the
# score without excluding.
DEFECTS: dict[str, tuple[str, str, list[str]]] = {
    "liquid_damage": ("Liquid damage", "critical", [
        r"liquid[\s-]*(damage|damaged|spill|spilled|exposure|contact)", r"water[\s-]*(damage|damaged|spill|spilled)",
        r"(coffee|soda|drink|tea|beer|wine)[\s-]*(spill|spilled|damage)", r"\bspilled\b", r"corrosion", r"corroded",
    ]),
    "no_post": ("No POST / no display output", "critical", [
        r"\bno[\s-]*post\b", r"(does ?n[o']?t|wo ?n'?t|will not|doesnt|wont|fails to|not)\s*(post|boot)\b",
        r"no\s*(boot|display|video|image)\b", r"black screen", r"blank screen", r"boot ?loop",
    ]),
    "no_power": ("No power", "critical", [
        r"(does ?n[o']?t|wo ?n'?t|will not|doesnt|wont|not|never)\s*(power|turn|switch)\s*on",
        r"\bno[\s-]*power\b", r"\b(completely|totally|unit is|laptop is|it'?s|board is)\s*dead\b", r"no\s*(lights|led)\b", r"not\s*powering",
    ]),
    "motherboard_failure": ("Motherboard failure", "critical", [
        r"(bad|faulty|dead|failed|broken|shorted|damaged)\s*(mother ?board|main ?board|system ?board|logic ?board|board)\b",
        r"(mother ?board|main ?board|system ?board)\s*(issue|problem|fault|failure|is bad|not working)",
        r"\bshort(ed)?\s*circuit\b",
    ]),
    "cpu_power_damage": ("CPU or power-circuit damage", "critical", [
        r"(burn(t|ed)?|burnt|scorched|melted)\s*(mark|component|chip|board|port)?",
        r"(charging|dc[\s-]*in|usb[\s-]*c)\s*(port|circuit|ic)\s*(damaged|broken|bad|not working|issue)",
        r"\bwon'?t\s*charge\b", r"(does ?n[o']?t|will not|not)\s*charg(e|ing)\b",
    ]),
    "bios_locked": ("BIOS / admin password", "critical", [
        r"bios\s*(is\s*)?(locked|lock|password|pw|pass)\b", r"(admin|supervisor|setup|power[\s-]*on)\s*(password|pw)\b",
        r"password\s*(locked|protected)", r"locked\s*bios",
    ]),
    "management_locked": ("Device-management / activation lock", "critical", [
        r"computrace", r"absolute\s*(persistence|lock|software)", r"\bmdm\b", r"\bintune\b", r"autopilot",
        r"(remote|enterprise|corporate)\s*(managed|management|lock(ed)?)", r"managed by (your|an|the) organi[sz]ation",
        r"activation\s*lock", r"\blo[ck]+ed\s*(by|to)\s*(company|organization|school)",
    ]),
    "intermittent": ("Intermittent shutdowns / instability", "critical", [
        r"(randomly|random|intermittent(ly)?|keeps)\s*(shut(s|ting)?\s*(off|down)|restart(s|ing)?|reboot(s|ing)?|crash(es|ing)?)",
        r"shuts?\s*(off|down)\s*(randomly|after|when)", r"overheat(s|ing)?\s*(and|then)?\s*(shut|turn)",
        r"reboots?\s*(on\s+(its|their)\s+own|by\s+itself|itself)", r"(reboots?|restarts?)\s+(constantly|repeatedly|endlessly|in\s+a\s+loop)",
    ]),
    "missing_board": ("Motherboard / CPU missing", "critical", [
        r"\bno\s*(mother ?board|main ?board|system ?board|logic ?board|cpu|processor)\b",
        r"(mother ?board|cpu|processor)\s*(removed|missing|not included)", r"(shell|chassis|housing)\s*only",
    ]),
    "missing_cooling": ("Cooling assembly missing", "risk", [
        r"\bno\s*(fan|heat ?sink|cooler|cooling)\b", r"(fan|heat ?sink|cooler|cooling)\s*(assembly\s*)?(removed|missing|not included)",
        r"(fan|heat ?sink)\s*(broken|bad|noisy|not working|grinding)",
    ]),
    "broken_screen": ("Broken / missing LCD", "acceptable", [
        r"(cracked|broken|damaged|smashed|shattered|bad|dead)\s*(lcd|screen|display|panel)", r"\bno\s*(lcd|screen|display panel)\b",
        r"(lcd|screen|display)\s*(cracked|broken|damaged|missing|removed|not included|lines|bleed)",
    ]),
    "damaged_hinge": ("Damaged hinges", "acceptable", [
        r"(broken|damaged|loose|cracked|bad)\s*hinges?", r"hinges?\s*(broken|damaged|loose|cracked|bad)",
    ]),
    "chassis_damage": ("Bent / cracked / scratched chassis", "acceptable", [
        r"(bent|dented|cracked|broken|damaged)\s*(chassis|case|housing|bezel|lid|palm ?rest|bottom|corner)",
        r"(chassis|case|housing|bezel|lid|palm ?rest)\s*(bent|dented|cracked|broken|damaged)",
    ]),
    "keyboard_broken": ("Broken keyboard / trackpad", "acceptable", [
        r"(missing|broken)\s*keys?\b", r"keyboard\s*(broken|damaged|not working|missing|issue)",
        r"(trackpad|touchpad|track pad|touch pad)\s*(broken|damaged|not working|missing|issue)",
        r"(broken|bad|damaged)\s*(keyboard|trackpad|touchpad)",
    ]),
    "battery_issue": ("Failed / missing battery", "acceptable", [
        r"\bno\s*battery\b", r"battery\s*(missing|removed|not included|dead|bad|swollen|needs replac\w*|does not hold|won'?t hold)",
        r"(dead|bad|swollen)\s*battery", r"battery\s*(will not|won'?t|does ?n'?t|doesnt|not)\s*(hold|charge)",
    ]),
    "missing_ram": ("RAM missing", "acceptable", [
        r"\bno\s*(ram|memory)\b", r"(ram|memory)\s*(removed|missing|not included)", r"without\s*(ram|memory)",
    ]),
    "missing_ssd": ("SSD / storage missing", "acceptable", [
        r"\bno\s*(ssd|hdd|hard ?drive|storage|drive|nvme|os)\b", r"(ssd|hdd|hard ?drive|storage|drive)\s*(removed|missing|not included)",
        r"without\s*(ssd|hard ?drive|storage|drive)", r"\bmissing\b[^.;]{0,25}\b(ssd|hdd|hard ?drive|storage)\b",
    ]),
    "missing_charger": ("Charger missing", "acceptable", [
        r"\bno\s*(charger|power ?adapter|ac ?adapter|power ?cord|power ?supply)\b",
        r"(charger|power ?adapter|ac ?adapter)\s*(not included|missing)", r"without\s*(a\s*)?(charger|adapter)",
        r"\bmissing\b[^.;]{0,25}\b(charger|power ?adapter|ac ?adapter)\b",
    ]),
    "cosmetic": ("Cosmetic damage", "acceptable", [
        r"scratch(es|ed)?", r"\bscuff(s|ed)?\b", r"cosmetic\s*(damage|wear|issues?)", r"\bdents?\b",
    ]),
}

DEFAULT_ACCEPTED = [k for k, (_, sev, _) in DEFECTS.items() if sev == "acceptable"]
DEFAULT_EXCLUDED = [k for k, (_, sev, _) in DEFECTS.items() if sev == "critical"]

# Phrases that mean "this is not a whole machine or board" -- reject early.
PART_ONLY = [
    r"\b(lcd|screen|display)\s*(assembly|panel|only|replacement)\b", r"\b(keyboard|palm ?rest|bottom ?(case|cover)|top ?cover|bezel|hinges?)\s*(only|replacement|assembly)?\s*(for|fits)\b",
    r"\b(heat ?sinks?|fans?|coolers?|batter(y|ies)|chargers?|adapters?|ssds?|ram|memory)"
    r"\s*(and\s+(heat ?sink|fan|cooler)s?)?\s*(for|fits|compatible)\b(?!\s*(parts|repair))",
    r"\breplacement\s*part\b", r"\bbox\s*only\b", r"\buser\s*manual\b",
]

# Positive functional evidence.
WORKING = [
    r"(powers?|turns?)\s*on\b(?!\s*(but\s*)?(no|with no))", r"boots?\s*(to|into|up)\s*(bios|windows|linux|os|desktop|uefi)",
    r"(posts|passes post|post screen)", r"tested\s*(and\s*)?(working|works|good|ok|fine)", r"fully\s*(functional|working)",
    r"works\s*(great|perfectly|fine|well)", r"(bios|uefi)\s*(screen|accessible|unlocked|opens)", r"\bboots?\b(?!\s*loop)",
]
UNTESTED = [
    r"\buntested\b", r"\bnot\s*tested\b", r"\bunable\s*to\s*test\b", r"\bcan'?t\s*test\b", r"\bsold\s*as[\s-]*is\b",
    r"\bas[\s-]*is\b", r"\bfor\s*parts\b", r"\bparts\s*only\b", r"\bunknown\s*(condition|working|status)\b", r"\bno\s*charger\s*to\s*test\b",
]

# A negation shortly before a match cancels it ("no liquid damage", "never been
# dropped", "free of corrosion"). Phrases that are themselves negative ("does
# not power on") carry the negation inside the pattern, so they are exempt.
_NEGATION = re.compile(r"\b(no|not|never|without|free of|zero|none|n't)\b[^.;!?\n]{0,18}$", re.I)
_SELF_NEGATING = {"no_post", "no_power", "missing_board", "missing_cooling", "missing_ram", "missing_ssd", "missing_charger",
                  "battery_issue", "broken_screen", "cpu_power_damage"}


@dataclass
class Evidence:
    defects: dict[str, str]  # key -> matched phrase
    working: list[str]
    untested: list[str]
    part_only: str | None

    @property
    def functionality(self) -> str:
        """claimed_working | claimed_broken | unknown"""
        if any(DEFECTS[k][1] == "critical" for k in self.defects):
            return "claimed_broken"
        if self.working and not self.untested:
            return "claimed_working"
        if self.working:
            # "for parts, powers on and boots to BIOS" is common and useful.
            return "claimed_working"
        return "unknown"


def _find(patterns: list[str], text: str, *, negatable: bool) -> str | None:
    for p in patterns:
        for m in re.finditer(p, text, re.I):
            if negatable and _NEGATION.search(text[max(0, m.start() - 24):m.start()]):
                continue
            return m.group(0)
    return None


def scan(text: str, *, title: str = "") -> Evidence:
    # Line breaks become sentence breaks so a negation in one field ("For parts
    # or not working") cannot cancel a defect named in the next one.
    t = " ".join(re.sub(r"\s*\n\s*", " . ", text).split())
    defects: dict[str, str] = {}
    for key, (_, _, pats) in DEFECTS.items():
        hit = _find(pats, t, negatable=key not in _SELF_NEGATING)
        if hit:
            defects[key] = hit
    # "no RAM, no SSD, powers on" must not read as a no-power claim.
    working = [w for p in WORKING if (w := _find([p], t, negatable=True))]
    untested = [u for p in UNTESTED if (u := _find([p], t, negatable=True))]
    part = _find(PART_ONLY, title, negatable=False) if title else None
    return Evidence(defects=defects, working=working, untested=untested, part_only=part)


def label(key: str) -> str:
    return DEFECTS[key][0] if key in DEFECTS else key
