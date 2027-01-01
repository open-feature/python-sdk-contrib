"""``/`` and ``%`` with a zero divisor, matching flagd's evaluator."""

import json
import math

import pytest

from openfeature.contrib.tools.flagd.core import FlagdCore
from openfeature.contrib.tools.flagd.core.targeting.targeting import targeting
from openfeature.exception import ParseError
from openfeature.flag_evaluation import FlagResolutionDetails, Reason

BUCKETS = [f"v{i}" for i in range(64)]


def evaluate(rule: dict, context: dict | None = None) -> FlagResolutionDetails:
    variants = {name: name for name in ["on", "off", "other", *BUCKETS]}
    # names that a non-finite result must not select
    variants.update({name: name for name in ["inf", "-inf", "nan"]})
    core = FlagdCore()
    core.set_flags(
        json.dumps(
            {
                "flags": {
                    "f": {
                        "state": "ENABLED",
                        "variants": variants,
                        "defaultVariant": "off",
                        "targeting": rule,
                    }
                }
            }
        )
    )
    return core.resolve_string_value("f", "fallback")


ZERO_DIVISIONS = [
    pytest.param("/", 1, 0, math.inf, id="1/0"),
    pytest.param("/", -1, 0, -math.inf, id="-1/0"),
    pytest.param("/", 0, 0, math.nan, id="0/0"),
    pytest.param("/", 1.5, 0.0, math.inf, id="1.5/0.0"),
    pytest.param("/", -1.5, 0, -math.inf, id="-1.5/0"),
    pytest.param("/", 0.0, 0.0, math.nan, id="0.0/0.0"),
    pytest.param("/", 1, -0.0, -math.inf, id="1/-0.0"),
    pytest.param("/", -1, -0.0, math.inf, id="-1/-0.0"),
    pytest.param("/", 1, "0", math.inf, id="1/'0'"),
    pytest.param("/", "-1", 0, -math.inf, id="'-1'/0"),
    pytest.param("/", "abc", 0, math.nan, id="'abc'/0"),
    pytest.param("%", 1, 0, math.nan, id="1%0"),
    pytest.param("%", -1, 0, math.nan, id="-1%0"),
    pytest.param("%", 0, 0, math.nan, id="0%0"),
    pytest.param("%", 1.5, 0.0, math.nan, id="1.5%0.0"),
    pytest.param("%", 1, -0.0, math.nan, id="1%-0.0"),
    pytest.param("%", 1, "0", math.nan, id="1%'0'"),
]


@pytest.mark.parametrize(
    ("operator", "dividend", "divisor", "expected"), ZERO_DIVISIONS
)
def test_plain_result_is_a_parse_error(operator, dividend, divisor, expected) -> None:
    with pytest.raises(ParseError):
        evaluate({operator: [dividend, divisor]})


@pytest.mark.parametrize(
    ("operator", "dividend", "divisor", "expected"), ZERO_DIVISIONS
)
def test_resolve_metadata_falls_back_to_default_variant(
    operator, dividend, divisor, expected
) -> None:
    quotient = {operator: [dividend, divisor]}
    result = evaluate({"resolve": ["on", "SPLIT", [["share", quotient]]]})
    assert (result.variant, result.reason) == ("off", Reason.DEFAULT)
    assert "share" not in result.flag_metadata


@pytest.mark.parametrize(
    ("operator", "dividend", "divisor", "expected"), ZERO_DIVISIONS
)
def test_comparison_sees_infinity_or_nan(operator, dividend, divisor, expected) -> None:
    quotient = {operator: [dividend, divisor]}
    for comparison, holds in ((">", expected > 0), ("<", expected < 0)):
        rule = {"if": [{comparison: [quotient, 0]}, "on", "other"]}
        assert evaluate(rule).variant == ("on" if holds else "other")


# 0/0 and x%0 are NaN, which is falsy here and in the Java provider, but truthy in flagd
@pytest.mark.parametrize(("dividend", "variant"), [(1, "on"), (-1, "on"), (0, "other")])
def test_quotient_as_condition(dividend, variant) -> None:
    rule = {"if": [{"/": [dividend, 0]}, "on", "other"]}
    assert evaluate(rule).variant == variant


@pytest.mark.parametrize("dividend", [1, -1, 0])
@pytest.mark.parametrize(
    "rule",
    [
        pytest.param(lambda q: {"resolve": [q]}, id="resolve variant"),
        pytest.param(lambda q: {"resolve": ["on", q]}, id="resolve reason"),
        pytest.param(
            lambda q: {"resolve": ["on", None, [[q, 1]]]}, id="resolve metadata key"
        ),
        pytest.param(
            lambda q: {"fractional": ["key", ["on", q], ["other", 1]]},
            id="fractional weight",
        ),
        pytest.param(
            lambda q: {
                "fractional": [
                    "key",
                    [{"resolve": ["on", None, [["share", q]]]}, 1],
                ]
            },
            id="resolve in fractional bucket",
        ),
    ],
)
def test_falls_back_to_default_variant(rule, dividend) -> None:
    result = evaluate(rule({"/": [dividend, 0]}))
    assert (result.variant, result.reason) == ("off", Reason.DEFAULT)


@pytest.mark.parametrize("dividend", [1, -1, 0])
def test_quotient_selected_as_fractional_variant_is_a_parse_error(dividend) -> None:
    with pytest.raises(ParseError):
        evaluate({"fractional": ["key", [{"/": [dividend, 0]}, 1]]})


def test_quotient_not_selected_by_fractional_is_ignored() -> None:
    rule = {"fractional": ["key", [{"/": [1, 0]}, 0], ["on", 1]]}
    assert evaluate(rule).variant == "on"


# the buckets flagd picks for the CBOR encodings of +Inf, -Inf and NaN
@pytest.mark.parametrize(("dividend", "variant"), [(1, "v48"), (-1, "v43"), (0, "v63")])
def test_fractional_buckets_by_quotient_like_flagd(dividend, variant) -> None:
    buckets = [[name, 1] for name in BUCKETS]
    rule = {"fractional": [{"/": [dividend, 0]}, *buckets]}
    assert evaluate(rule).variant == variant


@pytest.mark.parametrize(
    ("operator", "expected"), [("/", 3.5), ("%", 1)], ids=["/", "%"]
)
def test_non_zero_divisor_is_unchanged(operator, expected) -> None:
    assert targeting("f", {operator: [7, 2]}) == expected


# open question in open-feature/flagd-testbed#474, so left as the JsonLogic library does it
@pytest.mark.parametrize("operator", ["/", "%"])
@pytest.mark.parametrize(
    ("dividend", "divisor"),
    [
        pytest.param(1, None, id="null divisor"),
        pytest.param(1, {"var": "missing"}, id="missing divisor"),
        pytest.param(None, 0, id="null dividend"),
        pytest.param({"var": "missing"}, 0, id="missing dividend"),
        pytest.param(1, False, id="boolean divisor"),
        pytest.param(1, [[]], id="array divisor"),
    ],
)
def test_other_operands_are_unchanged(operator, dividend, divisor) -> None:
    with pytest.raises(ZeroDivisionError):
        targeting("f", {operator: [dividend, divisor]})
