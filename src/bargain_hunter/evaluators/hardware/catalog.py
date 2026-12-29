"""Hardware specification catalog: exact CPU SKUs and laptop model families.

Entries are reviewed YAML in the repo. ``verification: verified`` means a
manufacturer document (``source_url``) was reviewed and states the value;
owner-approved mirror exceptions are documented in the entry note. Anything
else is shown as unverified. Matching seller text to a SKU is a seller
claim; the specs of that SKU come from here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import resources
from typing import Any

import yaml


@dataclass(frozen=True)
class CpuSpec:
    sku: str
    vendor: str
    cores: int
    threads: int
    family: str = ""
    generation: str = ""
    architecture: str = ""
    launch_year: int | None = None
    p_cores: int | None = None
    e_cores: int | None = None
    base_ghz: float | None = None
    boost_ghz: float | None = None
    tdp_w: float | None = None
    memory_types: tuple[str, ...] = ()
    max_memory_gb: int | None = None
    igpu: str = ""
    segment: str = ""
    aliases: tuple[str, ...] = ()
    source_url: str = ""
    verification: str = "unverified"
    verified_on: str = ""
    note: str = ""

    @property
    def verified(self) -> bool:
        return self.verification == "verified"

    @property
    def key(self) -> str:
        return cpu_key(self.sku) or self.sku.lower()

    @property
    def is_pro(self) -> bool:
        return " pro " in f" {self.sku.lower()} "


@dataclass(frozen=True)
class ModelSpec:
    model: str
    vendor: str
    aliases: tuple[str, ...] = ()
    cpu_options: tuple[str, ...] = ()
    memory_slots: int | None = None
    soldered_memory_gb: tuple[int, ...] = ()  # soldered sizes offered, e.g. (8, 16)
    memory_type: str = ""
    max_memory_gb: int | None = None
    storage: str = ""
    ethernet: str = ""
    charger: str = ""
    cooling_note: str = ""
    source_url: str = ""
    verification: str = "unverified"
    verified_on: str = ""
    note: str = ""

    @property
    def verified(self) -> bool:
        return self.verification == "verified"

    @property
    def soldered_label(self) -> str:
        return "/".join(str(x) for x in self.soldered_memory_gb) + " GB soldered" if self.soldered_memory_gb else ""

    @property
    def cpu_vendor(self) -> str | None:
        vendors = {("AMD" if "ryzen" in c.lower() else "Intel") for c in self.cpu_options}
        return vendors.pop() if len(vendors) == 1 else None


# "Ryzen 7 PRO 5850U", "R7 5850U", "5850U" -> "5850u"; "i7-10810U" -> "10810u";
# "i5-1145G7" -> "1145g7". The key is the model number plus suffix; PRO-ness is
# resolved separately because the same number exists with and without PRO.
_AMD_RE = re.compile(r"(?<![\w.])([2-9]\d{3})\s?(u|h|hs|hx)(?![a-z0-9])", re.I)
_INTEL_RE = re.compile(r"(?<![\w.])i[3579]\s?-?\s?(\d{4,5}(?:u|h|hk|hx|p|g[147]|y)\d?)(?![a-z0-9])", re.I)
_INTEL_BARE_RE = re.compile(r"(?<![\w.-])(1[0-4]\d{2,3}(?:u|h|hx|p|g[147]))(?![a-z0-9])", re.I)


def cpu_key(text: str) -> str | None:
    keys = cpu_keys(text)
    return keys[0] if keys else None


def cpu_keys(text: str) -> list[str]:
    """All distinct CPU model keys mentioned in ``text``, in order."""
    out: list[str] = []
    t = text.replace("‑", "-")
    for m in _INTEL_RE.finditer(t):
        out.append(m.group(1).lower())
    for m in _AMD_RE.finditer(t):
        k = (m.group(1) + m.group(2)).lower()
        # "1165G7"-style numbers are Intel; AMD keys are 4 digits + suffix.
        out.append(k)
    for m in _INTEL_BARE_RE.finditer(t):
        out.append(m.group(1).lower())
    seen: list[str] = []
    for k in out:
        if k not in seen:
            seen.append(k)
    return seen


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


class Catalog:
    def __init__(self, cpus: list[CpuSpec], models: list[ModelSpec]):
        self.cpus = cpus
        self.models = models
        self._by_key: dict[str, list[CpuSpec]] = {}
        for c in cpus:
            self._by_key.setdefault(c.key, []).append(c)
        self._by_sku = {c.sku.lower(): c for c in cpus}
        # Longest alias first so "L14 Gen 2" beats "L14".
        self._model_aliases = sorted(
            ((_norm(a), m) for m in models for a in (m.model, *m.aliases)),
            key=lambda p: -len(p[0]),
        )

    def cpu(self, sku: str) -> CpuSpec | None:
        return self._by_sku.get(sku.lower())

    def resolve_cpu(self, key: str, context: str = "") -> CpuSpec | None:
        """The SKU for a model key. When both PRO and non-PRO variants exist,
        PRO is chosen only if the surrounding text says PRO; core counts are
        the same either way for the parts we track."""
        options = self._by_key.get(key.lower())
        if not options:
            return None
        if len(options) == 1:
            return options[0]
        wants_pro = bool(re.search(r"\bpro\b", context, re.I))
        for c in options:
            if c.is_pro == wants_pro:
                return c
        return options[0]

    def match_model(self, text: str) -> ModelSpec | None:
        """The most specific model family whose alias appears in ``text``.
        A model that names a CPU vendor (e.g. "L14 Gen 2 AMD") is skipped
        when the text clearly says the other vendor."""
        t = f" {_norm(text)} "
        says_amd = " amd " in t or " ryzen " in t
        says_intel = " intel " in t or re.search(r" i[3579] ", t) is not None
        for alias, m in self._model_aliases:
            if f" {alias} " not in t:
                continue
            v = m.cpu_vendor
            if v == "AMD" and says_intel and not says_amd:
                continue
            if v == "Intel" and says_amd and not says_intel:
                continue
            return m
        return None

    def qualifying_cpus(self, min_cores: int = 0, vendor: str | None = None) -> list[CpuSpec]:
        return sorted(
            (c for c in self.cpus if c.cores >= min_cores and (vendor is None or c.vendor == vendor)),
            key=lambda c: (-c.cores, c.sku),
        )

    def search(self, q: str) -> tuple[list[CpuSpec], list[ModelSpec]]:
        n = _norm(q)
        cpus = [c for c in self.cpus if not n or n in _norm(" ".join((c.sku, c.family, c.generation, c.architecture, *c.aliases)))]
        models = [m for m in self.models if not n or n in _norm(" ".join((m.model, *m.aliases, *m.cpu_options)))]
        return cpus, models


def _tuple(v: Any) -> tuple:
    if v is None:
        return ()
    return tuple(v) if isinstance(v, list | tuple) else (v,)


def _build(cls: type, row: dict[str, Any]) -> Any:
    fields = cls.__dataclass_fields__
    kw = {}
    for k, v in row.items():
        if k not in fields or v is None:  # null in YAML means "use the default"
            continue
        if fields[k].type.startswith("tuple"):
            v = _tuple(v)
        kw[k] = v
    return cls(**kw)


def load_catalog(cpus_yaml: str, models_yaml: str) -> Catalog:
    cpus = [_build(CpuSpec, r) for r in yaml.safe_load(cpus_yaml) or []]
    models = [_build(ModelSpec, r) for r in yaml.safe_load(models_yaml) or []]
    return Catalog(cpus, models)


@lru_cache(maxsize=1)
def default_catalog() -> Catalog:
    root = resources.files("bargain_hunter").joinpath("catalog")
    return load_catalog(root.joinpath("cpus.yaml").read_text(), root.joinpath("models.yaml").read_text())
