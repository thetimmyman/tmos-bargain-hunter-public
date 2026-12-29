"""Evaluator plugins, looked up by the ``evaluator`` column of a saved search."""

from bargain_hunter.evaluators.base import Evaluator
from bargain_hunter.evaluators.generic import GenericEvaluator
from bargain_hunter.evaluators.hardware.evaluator import HardwareEvaluator

REGISTRY: dict[str, Evaluator] = {e.name: e for e in (GenericEvaluator(), HardwareEvaluator())}


def get(name: str) -> Evaluator:
    return REGISTRY.get(name) or REGISTRY["generic"]
