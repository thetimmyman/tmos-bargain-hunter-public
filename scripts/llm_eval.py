"""Evaluate the optional AI damage review against real listings.

Runs the same prompt, model and parser the worker uses (``bargain_hunter.llm``)
over a stratified sample of listings already in the database, and prints what
the model said next to what the deterministic pipeline said. This is the
measurement behind "keep it on only if it adds signal": inference only, nothing
is stored as training data (eBay licence §9.10).

``--store`` writes the results into ``listing_analysis`` (kind ``llm_text``) the
way the worker would; it never sends a notification, because the alert path is
in the worker, not here. Without it the run is read-only apart from the model
call itself.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import time
from typing import Any

from bargain_hunter import db, llm
from bargain_hunter.settings import DEFAULTS, deep_merge

QUERY = """SELECT * FROM (
    -- everything the buyer gave feedback on, then alerted items, then a random
    -- spread of review-tier and rejected items for contrast
    SELECT l.id, m.search_id, m.decision, m.tier, m.score, m.feedback, m.evaluation,
           l.title, l.condition, l.condition_description, l.aspects, l.description,
           l.price, l.current_bid, l.shipping_cost, s.name AS search_name, s.id AS sid,
           o.decision AS outcome_decision, o.booted, o.linux_ok, o.actual_ram_gb
    FROM search_matches m
    JOIN listings l ON l.id = m.listing_id
    JOIN saved_searches s ON s.id = m.search_id
    LEFT JOIN outcomes o ON o.listing_id = l.id
    WHERE m.listing_id IN (SELECT listing_id FROM search_matches WHERE feedback IS NOT NULL)
    UNION
    SELECT l.id, m.search_id, m.decision, m.tier, m.score, m.feedback, m.evaluation,
           l.title, l.condition, l.condition_description, l.aspects, l.description,
           l.price, l.current_bid, l.shipping_cost, s.name AS search_name, s.id AS sid,
           o.decision, o.booted, o.linux_ok, o.actual_ram_gb
    FROM search_matches m
    JOIN listings l ON l.id = m.listing_id
    JOIN saved_searches s ON s.id = m.search_id
    LEFT JOIN outcomes o ON o.listing_id = l.id
    WHERE m.decision = 'match'
    UNION
    SELECT * FROM (
        SELECT l.id, m.search_id, m.decision, m.tier, m.score, m.feedback, m.evaluation,
               l.title, l.condition, l.condition_description, l.aspects, l.description,
               l.price, l.current_bid, l.shipping_cost, s.name AS search_name, s.id AS sid,
               o.decision, o.booted, o.linux_ok, o.actual_ram_gb
        FROM search_matches m
        JOIN listings l ON l.id = m.listing_id
        JOIN saved_searches s ON s.id = m.search_id
        LEFT JOIN outcomes o ON o.listing_id = l.id
        WHERE m.decision = 'review' AND m.listing_id NOT IN
              (SELECT listing_id FROM search_matches WHERE feedback IS NOT NULL)
        ORDER BY random() LIMIT %(n_review)s) r
    UNION
    SELECT * FROM (
        SELECT l.id, m.search_id, m.decision, m.tier, m.score, m.feedback, m.evaluation,
               l.title, l.condition, l.condition_description, l.aspects, l.description,
               l.price, l.current_bid, l.shipping_cost, s.name AS search_name, s.id AS sid,
               o.decision, o.booted, o.linux_ok, o.actual_ram_gb
        FROM search_matches m
        JOIN listings l ON l.id = m.listing_id
        JOIN saved_searches s ON s.id = m.search_id
        LEFT JOIN outcomes o ON o.listing_id = l.id
        WHERE m.decision = 'reject'
        ORDER BY random() LIMIT %(n_reject)s) j
)
ORDER BY decision, random()"""


det_probability = llm.deterministic_probability


def det_text(evaluation: dict[str, Any]) -> str:
    parts = [r for r in evaluation.get("risks") or []]
    parts += [f for f in evaluation.get("flags") or []]
    return " | ".join(str(p).lower() for p in parts)


def merge_llm_overrides(
    cfg: dict[str, Any],
    *,
    model: str | None = None,
    thinking: bool = False,
) -> dict[str, Any]:
    """Merge CLI overrides onto the llm config without clobbering sibling keys."""
    override: dict[str, Any] = {
        **({"model": model} if model else {}),
        **({"thinking": True} if thinking else {}),
    }
    return deep_merge({"llm": cfg}, {"llm": override})["llm"]


def latency_p90(latencies: list[float]) -> float:
    """Nearest-rank 90th percentile latency (handles small N without off-by-one)."""
    lat_s = sorted(latencies)
    idx = min(len(lat_s) - 1, max(0, math.ceil(len(lat_s) * 0.9) - 1))
    return lat_s[idx]


def classify(row: dict[str, Any], result: dict[str, Any]) -> tuple[str, list[str]]:
    """Classify whether the model adds signal, echoes deterministic logic, or is wrong."""
    ev = row.get("evaluation") or {}
    det = det_text(ev)
    det_reject = row["decision"] == "reject"
    positive_notes: list[str] = []
    wrong_notes: list[str] = []
    p_model = result.get("board_functional_probability")
    p_det = det_probability(ev)
    if p_det is not None and p_model is not None and abs(p_det - p_model) >= 0.25:
        positive_notes.append(f"probability {p_det:.0%} → {p_model:.0%}")
    new_concerns = [c for c in result.get("concerns") or []
                    if not any(w in det for w in str(c).lower().split()[:3] if len(w) > 4)]
    if new_concerns:
        positive_notes.append("new concerns: " + "; ".join(str(c)[:70] for c in new_concerns[:2]))
    if det_reject and p_model is not None and p_model >= 0.6:
        wrong_notes.append("model rates a rejected listing as likely working")
    if row.get("feedback") == "false_positive" and p_model is not None and p_model < 0.5:
        positive_notes.append("model agrees with the buyer's 'Not a deal'")
    if row.get("feedback") == "false_positive" and p_model is not None and p_model >= 0.7:
        wrong_notes.append("model missed the buyer's 'Not a deal'")
    notes = positive_notes + wrong_notes
    if wrong_notes:
        verdict = "wrong"
    elif positive_notes:
        verdict = "adds"
    else:
        verdict = "echo"
    return verdict, notes


async def run(args: argparse.Namespace) -> None:
    n_review = max(args.n // 2, 1)
    n_reject = max(args.n // 4, 1)
    async with db.make_pool() as pool, pool.connection() as conn:
        overrides = {r["key"]: r["value"] for r in await (await conn.execute("SELECT key, value FROM settings")).fetchall()}
        cfg = deep_merge(DEFAULTS, overrides)["llm"]
        cfg = merge_llm_overrides(cfg, model=args.model, thinking=args.thinking)
        print(f"llm.enabled in settings: {cfg['enabled']} · thinking: {cfg['thinking']}"
              f" · max_per_hour: {cfg['max_per_hour']}")
        cur = await conn.execute(QUERY, {"n_review": n_review, "n_reject": n_reject})
        rows = (await cur.fetchall())[: args.n]
        print(f"{len(rows)} listings · model {cfg['model']} @ {cfg['base_url']}\n")

        lat: list[float] = []
        verdicts: dict[str, int] = {"adds": 0, "echo": 0, "wrong": 0, "error": 0}
        for i, row in enumerate(rows, 1):
            listing = dict(row)
            listing["delivered"] = float((row["current_bid"] or row["price"] or 0) + (row["shipping_cost"] or 0))
            t0 = time.monotonic()
            try:
                result = await llm.analyse(cfg, listing, row["evaluation"])
                err = None
            except Exception as e:  # noqa: BLE001
                result, err = None, f"{type(e).__name__}: {str(e)[:120]}"
            dt = time.monotonic() - t0
            lat.append(dt)
            ev = row["evaluation"] or {}
            print(f"[{i:>2}] {row['id']} {row['decision']:<6} {row['tier'] or '-':<11} "
                  f"score {row['score'] or '-':>3} {dt:5.1f}s  {row['title'][:64]}")
            if err:
                print(f"     ✗ {err}")
                verdicts["error"] += 1
                continue
            verdict, notes = classify(row, result or {})
            verdicts[verdict] += 1
            p_m, p_d = result.get("board_functional_probability"), det_probability(ev)
            print(f"     board works: model {p_m if p_m is None else f'{p_m:.0%}'}"
                  f" vs deterministic {p_d if p_d is None else f'{p_d:.0%}'}"
                  f" · id-conf {result.get('hardware_id_confidence')}"
                  f" · cpu {result.get('identified_cpu')}"
                  f" · costs {sum(c.get('usd', 0) for c in result.get('expected_additional_costs') or [])}")
            for c in (result.get("concerns") or [])[:3]:
                print(f"     concern: {str(c)[:110]}")
            if row.get("feedback"):
                print(f"     buyer said: {row['feedback']}")
            for n in notes:
                print(f"     → {n}")
            if args.store:
                await conn.execute(
                    """INSERT INTO listing_analysis (listing_id, search_id, kind, status, model,
                                                    input_revision, result, finished_at)
                       VALUES (%s, %s, 'llm_text', 'done', %s, 1, %s::jsonb, now())
                       ON CONFLICT (listing_id, search_id, kind, input_revision)
                       DO UPDATE SET result = EXCLUDED.result, status = 'done', finished_at = now()""",
                    (row["id"], row["search_id"], cfg["model"], json.dumps(result)))

        print("\n--- summary ---")
        if lat:
            lat_s = sorted(lat)
            print(f"latency p50 {statistics.median(lat_s):.1f}s · p90 {latency_p90(lat_s):.1f}s"
                  f" · max {max(lat_s):.1f}s · total {sum(lat):.0f}s")
            print(f"at max_per_hour 30 the model is busy ~{statistics.median(lat_s) * 30 / 36:.0f}% of the hour")
        print(
            f"adds signal {verdicts['adds']} / {len(rows)}"
            f" · echoes {verdicts['echo']}"
            f" · wrong {verdicts['wrong']}"
            f" · errors {verdicts['error']}"
        )
        if args.store:
            print("stored in listing_analysis (kind=llm_text)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=24, help="listings to review")
    ap.add_argument("--model", default=None, help="override settings.llm.model")
    ap.add_argument("--store", action="store_true", help="write results into listing_analysis")
    ap.add_argument("--thinking", action="store_true", help="force the model's reasoning on, for comparison")
    asyncio.run(run(ap.parse_args()))
