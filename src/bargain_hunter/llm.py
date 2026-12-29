"""Optional local-model listing review (OpenAI-compatible endpoint: Ollama,
llama-server or compatible services). Runs after the deterministic alert, one request at a
time, rate-limited; its numbers are labelled AI-inferred heuristics."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

log = logging.getLogger(__name__)

SCHEMA_HINT = {
    "board_functional_probability": "0..1, your estimate that the motherboard works",
    "hardware_id_confidence": "0..1, confidence the CPU/model identification is right",
    "identified_cpu": "exact SKU if the text states it, else null",
    "missing_components": ["list of parts the listing says or implies are missing"],
    "expected_additional_costs": [{"item": "part", "usd": 0}],
    "motherboard_only_suitability": "good | fair | poor | unknown",
    "concerns": ["specific reasons for concern, quoting the listing"],
    "summary": "one sentence",
}

SYSTEM = (
    "You review used-hardware marketplace listings for a buyer who wants working laptop motherboards to run headless "
    "as Linux/k3s worker nodes. Screens, keyboards, batteries and chassis do not matter; the board, CPU, cooling and "
    "power input do. Use only the listing text given. Do not invent specifications. If the text does not say, use null "
    "or 'unknown'. Reply with one JSON object only."
)


def build_prompt(listing: dict[str, Any], deterministic: dict[str, Any]) -> str:
    facts = {
        "title": listing["title"],
        "condition": listing.get("condition"),
        "condition_description": listing.get("condition_description"),
        "item_specifics": listing.get("aspects") or {},
        "description": (listing.get("description") or "")[:4000],
        "price_delivered_usd": listing.get("delivered"),
        "deterministic_findings": [
            {k: f[k] for k in ("label", "value", "provenance")} for f in deterministic.get("findings", [])
        ],
    }
    return (
        "Listing:\n" + json.dumps(facts, default=str, indent=1)
        + "\n\nReturn JSON with exactly these keys:\n" + json.dumps(SCHEMA_HINT, indent=1)
    )


def parse_reply(text: str) -> dict[str, Any]:
    text = re.sub(r"(?s)<think>.*?</think>", "", text).strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON object in model reply")
    data = json.loads(m.group(0))
    for k in ("board_functional_probability", "hardware_id_confidence"):
        v = data.get(k)
        if v is not None:
            try:
                data[k] = max(0.0, min(1.0, float(v)))
            except (TypeError, ValueError):
                data[k] = None
    data["provenance"] = "ai-inferred"
    return data

def deterministic_probability(evaluation: dict[str, Any] | None) -> float | None:
    """What the deterministic pass claimed the board works at, if it claimed."""
    for f in (evaluation or {}).get("findings") or []:
        if f.get("key") == "success_p":
            try:
                return float(str(f["value"]).rstrip("%")) / 100
            except (TypeError, ValueError):
                return None
    return None

async def analyse(cfg: dict[str, Any], listing: dict[str, Any], deterministic: dict[str, Any],
                  http: httpx.AsyncClient | None = None) -> dict[str, Any]:
    own = http is None
    http = http or httpx.AsyncClient(timeout=float(cfg.get("timeout_s", 180)))
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": build_prompt(listing, deterministic)}]
    base = cfg["base_url"].rstrip("/")
    try:
        if cfg.get("transport", "ollama") == "ollama":
            # Ollama's own endpoint, because its `think` switch is the only one
            # that actually stops the model reasoning out loud: the same listing
            # costs ~270 generated tokens with it off and ~4,400 with it on, on a
            # single model slot everything else on the box shares. The
            # OpenAI-compatible route accepts a think flag and ignores it.
            root = base[:-3].rstrip("/") if base.endswith("/v1") else base
            r = await http.post(root + "/api/chat", json={
                "model": cfg["model"], "messages": messages, "stream": False,
                "think": bool(cfg.get("thinking", False)), "format": "json",
                "options": {"temperature": 0.1}})
            r.raise_for_status()
            content = r.json()["message"]["content"]
        else:
            r = await http.post(base + "/chat/completions", json={
                "model": cfg["model"], "messages": messages, "temperature": 0.1,
                "response_format": {"type": "json_object"}})
            r.raise_for_status()
            content = r.json()["choices"][0]["message"]["content"]
        return parse_reply(content)
    finally:
        if own:
            await http.aclose()
