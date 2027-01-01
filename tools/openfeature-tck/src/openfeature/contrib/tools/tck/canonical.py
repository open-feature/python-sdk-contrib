"""The canonical scenario set, as this distribution ships it.

A run is checked against what is *shipped* rather than against what it was asked
to run: a ``-k`` expression, a ``--deselect``, a skip marker of one's own or a
module that stopped calling ``scenarios()`` on the canonical path each run less
of the suite, and none of them is an error to pytest. The set is read from the
packaged feature files with pytest-bdd's own parser, one entry per Scenario
Outline row, which is the granularity the runner generates.
:mod:`~.results` judges a session against it.
"""

from __future__ import annotations

import functools
import typing

from pytest_bdd.feature import get_feature

from .capability import Capability, capability_for_marker
from .extensions import canonical_root, uri_for

__all__ = [
    "ScenarioKey",
    "canonical_capabilities",
    "canonical_scenarios",
    "describe",
]

ScenarioKey = tuple[str, str, tuple[tuple[str, str], ...]]
"""A scenario's feature uri, its name, and its Examples row by column header."""


@functools.cache
def canonical_capabilities() -> typing.Mapping[ScenarioKey, frozenset[Capability]]:
    """Every scenario the packaged feature files define, row by row, with the
    capabilities that gate it.

    Read with the runner's own parser, so a tag on an Examples block or a rule
    counts exactly as the runner counts it. Empty when the assets are not
    reachable as files, which a caller has to read as "cannot tell" rather than
    as a set with nothing in it.
    """
    root = canonical_root()
    if root is None or not root.is_dir():
        return {}

    scenarios: dict[ScenarioKey, frozenset[Capability]] = {}
    for path in sorted(root.rglob("*.feature")):
        uri = uri_for(path)
        if uri is None:  # pragma: no cover - every file under the root has one
            continue
        feature = get_feature(str(path.parent), path.name)
        for name, template in feature.scenarios.items():
            tags = feature.tags | template.tags
            if template.rule is not None:
                tags |= template.rule.tags
            rows = [
                (context, tags | examples.tags)
                for examples in template.examples
                for context in examples.as_contexts()
            ]
            for row, row_tags in rows or [({}, tags)]:
                scenarios[(uri, name, tuple(row.items()))] = frozenset(
                    capability
                    for tag in row_tags
                    if (capability := capability_for_marker(tag)) is not None
                )
    return scenarios


def canonical_scenarios() -> frozenset[ScenarioKey]:
    """Every scenario the packaged feature files define, row by row."""
    return frozenset(canonical_capabilities())


def describe(key: ScenarioKey) -> str:
    """One scenario, named the way a failure message should name it."""
    uri, name, row = key
    if not row:
        return f"{uri}: {name}"
    cells = " ".join(f"{header}={cell}" for header, cell in row)
    return f"{uri}: {name} [{cells}]"
