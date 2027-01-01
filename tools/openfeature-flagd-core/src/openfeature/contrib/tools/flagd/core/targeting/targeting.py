from __future__ import annotations

import math
import time
import typing

from json_logic import builtins, jsonLogic
from json_logic.types import JsonValue

from openfeature.evaluation_context import EvaluationContext
from openfeature.exception import ParseError

from .custom_ops import (
    divide,
    ends_with,
    fractional,
    modulo,
    resolve,
    sem_ver,
    starts_with,
)

OPERATORS = {
    **builtins.BUILTINS,
    "fractional": fractional,
    "starts_with": starts_with,
    "ends_with": ends_with,
    "sem_ver": sem_ver,
    "resolve": resolve,
    "/": divide,
    "%": modulo,
}


def targeting(
    key: str,
    targeting: dict,
    evaluation_context: EvaluationContext | None = None,
) -> JsonValue:
    if not isinstance(targeting, dict):
        raise ParseError(f"Invalid 'targeting' value in flag: {targeting}")

    json_logic_context: dict[str, typing.Any] = (
        dict(evaluation_context.attributes) if evaluation_context else {}
    )
    json_logic_context["$flagd"] = {"flagKey": key, "timestamp": int(time.time())}
    json_logic_context["targetingKey"] = (
        evaluation_context.targeting_key if evaluation_context else None
    )
    result = jsonLogic(targeting, json_logic_context, OPERATORS)
    # flagd can't encode Infinity or NaN, so neither names a variant
    if isinstance(result, float) and not math.isfinite(result):
        raise ParseError(f"Targeting result is not a finite number: {result}")
    return result
