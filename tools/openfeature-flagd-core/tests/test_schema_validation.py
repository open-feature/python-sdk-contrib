import copy
import json
import logging
from pathlib import Path
from types import MappingProxyType

import pytest

from openfeature.contrib.tools.flagd.core import FlagdCore
from openfeature.contrib.tools.flagd.core.schema import (
    _format_json_path,
    _normalize_mappings,
    validate_flag_configuration,
)
from openfeature.flag_evaluation import Reason

SCHEMAS_SUBMODULE = (
    Path(__file__).parents[3]
    / "providers/openfeature-provider-flagd/openfeature/schemas/json"
)

requires_submodule = pytest.mark.skipif(
    not SCHEMAS_SUBMODULE.exists(), reason="schemas submodule is not checked out"
)

VALID_CONFIG = {
    "flags": {
        "my-flag": {
            "state": "ENABLED",
            "variants": {"on": True, "off": False},
            "defaultVariant": "on",
        }
    }
}

# Parses fine, so it is applied, but variants of mixed types break the schema.
INVALID_CONFIG = {
    "flags": {
        "mixed-flag": {
            "state": "ENABLED",
            "variants": {"on": True, "off": "no"},
            "defaultVariant": "on",
        }
    }
}

CONFIG_WITH_EVALUATORS = {
    "$evaluators": {
        "is-admin": {"in": ["admin", {"var": "role"}]},
    },
    "flags": {
        "targeted-flag": {
            "state": "ENABLED",
            "variants": {"on": True, "off": False},
            "defaultVariant": "off",
            "targeting": {"if": [{"$ref": "is-admin"}, "on", "off"]},
        }
    },
}


def _fixtures(kind: str) -> list[Path]:
    """Fixtures from the schemas repo that target flags.json.

    Each fixture names its schema in "$schema"; some target the flagd daemon
    schema (flagd.json) instead, which flagd-core does not validate against.
    """
    if not SCHEMAS_SUBMODULE.exists():
        return []
    return [
        path
        for path in sorted((SCHEMAS_SUBMODULE / "test/flags" / kind).glob("*.json"))
        if json.loads(path.read_text(encoding="utf-8"))
        .get("$schema", "")
        .endswith("/flags.json")
    ]


def _schema_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "flagd schema" in record.message
    ]


@requires_submodule
@pytest.mark.parametrize("path", _fixtures("positive"), ids=lambda path: path.name)
def test_valid_schema_fixtures_pass(path: Path) -> None:
    assert (
        validate_flag_configuration(json.loads(path.read_text(encoding="utf-8"))) == []
    )


@requires_submodule
@pytest.mark.parametrize("path", _fixtures("negative"), ids=lambda path: path.name)
def test_invalid_schema_fixtures_fail(path: Path) -> None:
    assert (
        validate_flag_configuration(json.loads(path.read_text(encoding="utf-8"))) != []
    )


def test_errors_point_to_the_invalid_field() -> None:
    errors = validate_flag_configuration(INVALID_CONFIG)

    assert errors
    assert all(error.startswith("$.flags['mixed-flag']") for error in errors)


def test_errors_do_not_include_flag_values() -> None:
    config = {
        "flags": {
            "secret-flag": {
                "state": "ENABLED",
                "variants": {"on": True, "off": "secret-variant-value"},
                "defaultVariant": "on",
                "targeting": {"in": [{"var": "email"}, ["secret@example.com"]]},
            }
        }
    }

    errors = validate_flag_configuration(config)

    assert errors
    assert not any("secret-variant-value" in error for error in errors)
    assert not any("secret@example.com" in error for error in errors)


def test_valid_config_does_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        FlagdCore().set_flags(json.dumps(VALID_CONFIG))

    assert _schema_warnings(caplog) == []


def test_evaluator_refs_are_resolved_before_validation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    core = FlagdCore()
    with caplog.at_level(logging.WARNING):
        core.set_flags(json.dumps(CONFIG_WITH_EVALUATORS))

    assert _schema_warnings(caplog) == []


def test_invalid_config_warns_and_is_still_applied(
    caplog: pytest.LogCaptureFixture,
) -> None:
    core = FlagdCore()
    with caplog.at_level(logging.WARNING):
        core.set_flags(json.dumps(INVALID_CONFIG))

    warnings = _schema_warnings(caplog)
    assert len(warnings) == 1
    assert "$.flags['mixed-flag']" in warnings[0].message

    result = core.resolve_boolean_value("mixed-flag", False)
    assert result.value is True
    assert result.reason == Reason.STATIC


def test_invalid_config_warns_when_getting_changed_keys(
    caplog: pytest.LogCaptureFixture,
) -> None:
    core = FlagdCore()
    with caplog.at_level(logging.WARNING):
        changed = core.set_flags_and_get_changed_keys(copy.deepcopy(INVALID_CONFIG))

    assert changed == ["mixed-flag"]
    assert len(_schema_warnings(caplog)) == 1


def test_invalid_flag_does_not_block_other_flags(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = copy.deepcopy(
        {"flags": {**VALID_CONFIG["flags"], **INVALID_CONFIG["flags"]}}
    )
    core = FlagdCore()
    with caplog.at_level(logging.WARNING):
        core.set_flags(config)

    assert len(_schema_warnings(caplog)) == 1
    assert core.resolve_boolean_value("my-flag", False).value is True


def test_deeply_nested_config_is_still_applied(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rule: dict = {"var": "role"}
    for _ in range(200):
        rule = {"!": [rule]}
    config = {
        "flags": {
            "nested-flag": {
                "state": "ENABLED",
                "variants": {"on": True, "off": False},
                "defaultVariant": "off",
                "targeting": {"if": [rule, "on", "off"]},
            }
        }
    }
    core = FlagdCore()
    with caplog.at_level(logging.WARNING):
        core.set_flags(json.dumps(config))

    assert len(_schema_warnings(caplog)) == 1
    assert core.resolve_boolean_value("nested-flag", True).value is False


def test_valid_mapping_input_passes() -> None:
    nested = MappingProxyType(
        {
            "flags": MappingProxyType(
                {
                    "my-flag": MappingProxyType(
                        {
                            "state": "ENABLED",
                            "variants": MappingProxyType({"on": True, "off": False}),
                            "defaultVariant": "on",
                        }
                    )
                }
            )
        }
    )
    assert validate_flag_configuration(nested) == []


def test_non_mapping_input_reports_type_error() -> None:
    assert validate_flag_configuration([]) == ["$: does not match the schema ('type')"]  # type: ignore[arg-type]
    assert validate_flag_configuration(None) == [  # type: ignore[arg-type]
        "$: does not match the schema ('type')"
    ]


def test_format_json_path_variants() -> None:
    assert _format_json_path(["data"]) == "$"
    assert _format_json_path(["data", "flags", "my_flag"]) == "$.flags.my_flag"
    assert _format_json_path(["data", "flags", "my-flag"]) == "$.flags['my-flag']"
    assert _format_json_path(["data", "flags", "items", "0", "name"]) == (
        "$.flags.items[0].name"
    )


def test_dict_with_nested_mapping_proxy_passes() -> None:
    config = {
        "flags": {
            "my-flag": MappingProxyType(
                {
                    "state": "ENABLED",
                    "variants": {"on": True, "off": False},
                    "defaultVariant": "on",
                    "targeting": {"in": ["a", MappingProxyType({"var": "x"})]},
                }
            )
        }
    }
    assert validate_flag_configuration(config) == []


def test_deeply_nested_mapping_normalizes_without_recursion_error() -> None:
    rule: MappingProxyType = MappingProxyType({"var": "role"})
    for _ in range(1200):
        rule = MappingProxyType({"!": [rule]})
    config = {
        "flags": {
            "nested-flag": {
                "state": "ENABLED",
                "variants": {"on": True, "off": False},
                "defaultVariant": "off",
                "targeting": {"if": [rule, "on", "off"]},
            }
        }
    }
    normalized = _normalize_mappings(config)
    assert isinstance(normalized["flags"]["nested-flag"]["targeting"]["if"][0], dict)


def test_multiple_invalid_flags_are_all_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = {
        "flags": {
            "z-broken": {
                "state": "ENABLED",
                "variants": {"on": True, "off": "no"},
                "defaultVariant": "on",
            },
            "valid-flag": {
                "state": "ENABLED",
                "variants": {"on": True, "off": False},
                "defaultVariant": "on",
            },
            "a-broken": {
                "state": "ENABLED",
                "variants": {"on": 1, "off": "two"},
                "defaultVariant": "on",
            },
        }
    }

    errors = validate_flag_configuration(config)

    assert len(errors) == 2
    assert errors[0].startswith("$.flags['a-broken']")
    assert errors[1].startswith("$.flags['z-broken']")

    core = FlagdCore()
    with caplog.at_level(logging.WARNING):
        core.set_flags(config)

    warnings = _schema_warnings(caplog)
    assert len(warnings) == 1
    assert "$.flags['a-broken']" in warnings[0].message
    assert "$.flags['z-broken']" in warnings[0].message
    assert core.resolve_boolean_value("valid-flag", False).value is True
