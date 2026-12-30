"""The canonical scenario set, and which of it a run did not execute.

A conformance suite that goes green on scenarios it did not run is worse than no
suite. The capability gate rules out the loud version of that -- an undeclared
capability is reported as skipped, with its reason, never as passed -- but it
says nothing about the quiet version, where the scenarios were never asked for in
the first place. A ``-k`` expression, a ``-m`` filter, a ``--deselect``, a skip
marker of one's own, a test module that stopped calling ``scenarios()`` on the
canonical path: each of those runs less of the suite and none of them is an
error.

So the run is checked against what this distribution *ships* rather than against
what it was asked to run. The expectation is read from the packaged feature files
with pytest-bdd's own parser, one entry per Scenario Outline row, which is the
granularity the runner generates. :mod:`~.completeness` compares a session
against it.
"""

from __future__ import annotations

import functools
import os
import typing

from pytest_bdd.feature import get_feature

from .capability import Capability, capability_for_marker
from .extensions import canonical_root, uri_for

__all__ = [
    "PARTIAL_ENV",
    "ScenarioKey",
    "canonical_capabilities",
    "canonical_scenarios",
    "describe",
    "missing_canonical",
    "partial_run_allowed",
]

ScenarioKey = tuple[str, str, tuple[tuple[str, str], ...]]
"""A scenario's feature uri, its name, and its Examples row by column header."""

PARTIAL_ENV = "TCK_PARTIAL"
"""Set to acknowledge that a run is deliberately not a conformance run.

For working on one scenario with ``-k`` without the check failing the run. The
Java TCK spells the same escape hatch the same way.
"""

_TRUTHY = {"1", "true", "yes", "on"}


def partial_run_allowed(environment: typing.Mapping[str, str] | None = None) -> bool:
    """Whether the run has declared itself partial."""
    source = os.environ if environment is None else environment
    return source.get(PARTIAL_ENV, "").strip().lower() in _TRUTHY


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


def missing_canonical(executed: typing.Iterable[ScenarioKey]) -> list[ScenarioKey]:
    """The canonical scenarios not among ``executed``, in reporting order."""
    return sorted(canonical_scenarios() - set(executed))


def describe(key: ScenarioKey) -> str:
    """One missing scenario, named the way a failure message should name it."""
    uri, name, row = key
    if not row:
        return f"{uri}: {name}"
    cells = " ".join(f"{header}={cell}" for header, cell in row)
    return f"{uri}: {name} [{cells}]"
