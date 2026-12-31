"""Validation of flag configurations against the bundled flagd JSON schema.

The schema files in ``schemas/`` are copies of ``json/flags.json`` and
``json/targeting.json`` from https://github.com/open-feature/schemas, which the
flagd provider already checks out as a git submodule. Run ``poe sync-schemas``
to refresh them after updating that submodule.
"""

import json
import re
import typing
from collections.abc import Callable, Mapping, Sequence
from functools import cache
from importlib.resources import files

import fastjsonschema

_SCHEMA_FILES = ("flags.json", "targeting.json")
_FLAGS_SCHEMA_ID = "https://flagd.dev/schema/v0/flags.json"
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@cache
def _validator() -> Callable[[typing.Any], typing.Any]:
    schema_dir = files(__package__).joinpath("schemas")
    schemas_by_id: dict[str, typing.Any] = {}
    for name in _SCHEMA_FILES:
        schema = json.loads(schema_dir.joinpath(name).read_text(encoding="utf-8"))
        schemas_by_id[schema["$id"]] = schema
    # flags.json references targeting.json by a relative "$ref", which resolves
    # against the "$id" of flags.json. flags.json also has a top-level "$ref",
    # and draft-07 ignores keywords next to "$ref", including "$id". So each
    # schema is registered under the "$id" read from the file, and validation
    # starts from a "$ref" to that URI, giving relative references a base.
    return fastjsonschema.compile(
        {"$ref": _FLAGS_SCHEMA_ID},
        handlers={"https": lambda uri: schemas_by_id[uri]},
        fast_fail=False,
    )


def _format_json_path(path: Sequence[str]) -> str:
    parts = ["$"]
    # fastjsonschema splits error.name on ".", "[", and "]" into strings,
    # prefixed with the root variable name "data".
    segments = path[1:] if path and path[0] == "data" else path
    for segment in segments:
        if segment.isascii() and segment.isdigit():
            parts.append(f"[{segment}]")
        elif _IDENTIFIER_RE.match(segment):
            parts.append(f".{segment}")
        else:
            parts.append(f"[{segment!r}]")
    return "".join(parts)


def _has_non_dict_mapping(root: typing.Any) -> bool:
    seen: set[int] = set()
    stack: list[typing.Any] = [root]
    while stack:
        current = stack.pop()
        obj_id = id(current)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        if isinstance(current, dict):
            stack.extend(
                v for v in current.values() if isinstance(v, (dict, list, Mapping))
            )
        elif isinstance(current, Mapping):
            return True
        elif isinstance(current, list):
            stack.extend(
                item for item in current if isinstance(item, (dict, list, Mapping))
            )
    return False


def _convert_child(
    value: typing.Any,
    converted: dict[int, typing.Any],
    stack: list[tuple[typing.Any, typing.Any]],
) -> typing.Any:
    val_id = id(value)
    if val_id in converted:
        return converted[val_id]
    if isinstance(value, Mapping):
        child: typing.Any = {}
    elif isinstance(value, list):
        child = []
    else:
        return value
    converted[val_id] = child
    stack.append((value, child))
    return child


def _normalize_mappings(root: typing.Any) -> typing.Any:
    # Iterative conversion so deeply nested non-dict mappings cannot trigger
    # RecursionError during normalization.
    root_copy: dict[typing.Any, typing.Any] = {}
    converted: dict[int, typing.Any] = {id(root): root_copy}
    stack: list[tuple[typing.Any, typing.Any]] = [(root, root_copy)]
    while stack:
        src, dst = stack.pop()
        if isinstance(src, Mapping):
            for key, value in src.items():
                dst[key] = _convert_child(value, converted, stack)
        else:
            dst.extend(_convert_child(item, converted, stack) for item in src)
    return root_copy


def validate_flag_configuration(configuration: Mapping[str, typing.Any]) -> list[str]:
    """Validate a flag configuration against the flagd JSON schema.

    Returns a description of every schema violation, or an empty list if the
    configuration is valid. Each description names the location and the failed
    schema keyword only: validator messages embed the offending instance, which
    could leak variant values or targeting literals into logs.
    """
    data: typing.Any = (
        _normalize_mappings(configuration)
        if isinstance(configuration, Mapping) and _has_non_dict_mapping(configuration)
        else configuration
    )
    try:
        _validator()(data)
    except fastjsonschema.JsonSchemaValuesException as error:
        pairs = sorted(
            {
                (_format_json_path(sub_error.path), sub_error.rule)
                for sub_error in error.errors
            },
            key=lambda item: (item[0], item[1] or ""),
        )
        return [
            f"{json_path}: does not match the schema ('{rule}')"
            for json_path, rule in pairs
        ]
    return []
