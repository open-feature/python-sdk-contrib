"""The pytest plugin: capability gating, scenario state, and the step vocabulary.

Registered through the ``pytest11`` entry point, so installing this package is
all it takes for the step definitions to be available. pytest-bdd resolves steps
through the fixture system and fixtures from an installed plugin are visible to
every test, which is what keeps an adoption down to one fixture and one call to
``scenarios(*feature_paths())`` -- and what makes the suite extensible, since a
step an adopter defines in their own ``conftest.py`` is resolved by the same
lookup. See :mod:`~.extensions`.

It is also where the things a run must refuse to do quietly are checked: see
:func:`unknown_tag_problem`, :func:`reserved_tag_problem` and
:mod:`~.results`.
"""

from __future__ import annotations

import typing
from collections.abc import Callable, Iterable
from pathlib import Path

import pytest
from pytest_bdd.parser import Feature, Step

from openfeature import api

from .capability import (
    Capability,
    capability_for_marker,
    expired_reservations,
    unknown_capabilities,
)
from .compose import ComposeBackend, RunningBackend, run_compose_backend
from .config import TckConfig
from .emitter import ReportEmitter, observe_provider_name
from .extensions import canonical_tags, is_canonical, uri_for
from .results import PLUGIN_NAME as RESULTS_PLUGIN
from .results import ResultsPlugin
from .state import TckState

_STEP_MODULES = f"{__package__}.steps."
"""Where the definitions of the canonical steps live."""

# The step modules are registered as plugins in their own right, not merely
# imported. pytest-bdd's decorators inject a generated fixture name into the
# *defining* module's namespace, so a step is only visible to pytest once the
# module defining it is a registered plugin -- importing it here would run the
# decorators but leave those fixtures where pytest never looks.
pytest_plugins = [
    "openfeature.contrib.tools.tck.steps.provider_steps",
    "openfeature.contrib.tools.tck.steps.flag_steps",
    "openfeature.contrib.tools.tck.steps.event_steps",
]


def pytest_configure(config: pytest.Config) -> None:
    """Register the capability tags as markers, and the results plugin.

    pytest-bdd turns every Gherkin tag into a marker with
    ``getattr(pytest.mark, tag)`` without registering it, which raises
    ``PytestUnknownMarkWarning`` for each one -- noise at best, and a hard
    failure in a project configured with ``-W error``.
    """
    for capability in Capability:
        config.addinivalue_line(
            "markers",
            f"{capability.value}: OpenFeature provider TCK capability {capability.tag}",
        )
    emitter = ReportEmitter(config)
    config.pluginmanager.register(emitter, "openfeature-tck-report")
    config.pluginmanager.register(ResultsPlugin(config, emitter), RESULTS_PLUGIN)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Fail the run over a tag this package holds shut, or has never heard of.

    See :func:`unknown_tag_problem` and :func:`reserved_tag_problem`. The
    unknown-tag check goes first: a vocabulary that does not know what a tag
    means has a worse problem than one holding a known tag shut.

    Both checks wait for a canonical scenario, which nothing but
    :func:`~.extensions.feature_paths` produces. This package is a ``pytest11``
    plugin, so the hook fires for every pytest run in an environment that merely
    has it installed, and an unrelated test suite has no business failing over
    the contents of these feature files.
    """
    running = False
    carried: set[str] = set()
    for item in items:
        feature = _suite_feature(item)
        if feature is None:
            continue
        running = running or is_canonical(feature)
        carried.update(f"@{marker.name}" for marker in item.iter_markers())

    if not running:
        return

    canonical = canonical_tags()
    for problem in (
        unknown_tag_problem(canonical),
        reserved_tag_problem(carried | canonical),
        idle_capability_problem(canonical),
    ):
        if problem is not None:
            raise pytest.UsageError(problem)


def pytest_bdd_before_step_call(
    feature: Feature, step: Step, step_func: Callable[..., object]
) -> None:
    """Refuse a canonical step that resolved to a definition other than the TCK's.

    pytest-bdd takes the matching definition closest to the test, so one in an
    adopter's ``conftest.py`` silently replaces the canonical one, and the run
    still looks canonical while asking something else. An extension scenario may
    define whatever it likes.

    Raised from this hook, before the step is called, so that it is reported as
    that step's failure.
    """
    if not is_canonical(Path(feature.filename)):
        return
    module = step_func.__module__
    if module.startswith(_STEP_MODULES):
        return
    msg = (
        f"the canonical step {step.keyword} {step.name!r} resolved to "
        f"{module}.{step_func.__qualname__} instead of the TCK's own definition. "
        f"A step of yours matches the same text, and pytest-bdd takes the "
        f"definition closest to the test. Give yours different wording: the "
        f"canonical steps are not an adopter's to redefine"
    )
    raise AssertionError(msg)


def unknown_tag_problem(canonical: Iterable[str]) -> str | None:
    """Refuse a canonical tag :class:`~.capability.Capability` cannot resolve.

    An unknown tag gates nothing, so its scenarios stay mandatory -- the message
    below says what that costs. Refused rather than warned about because the
    remedy is always upstream of a run.

    **Canonical tags only.** A tag that resolves to nothing is a problem exactly
    where every tag is meant to be a capability, and the canonical assets are the
    only such source; an adopter's extension tags its scenarios for its own
    purposes, so reading those here would turn every extension into a failing
    run. The reserved check *does* read them, because "is this one of my reserved
    names" is answerable about any tag and "is this a capability I do not know"
    is not.
    """
    unknown = unknown_capabilities(canonical)
    if not unknown:
        return None

    return (
        f"the canonical conformance assets carry {' '.join(unknown)}, which "
        f"name no capability this package knows. An unknown tag gates nothing, "
        f"so every scenario carrying one is mandatory for every adopter -- a "
        f"provider that cannot satisfy the capability fails those scenarios and "
        f"the report gives no reason. The assets are ahead of the vocabulary: "
        f"add the capability to the Capability enum, against Appendix F's "
        f"capability table, and nothing else here has to change. If the tag is "
        f"not a capability at all, it does not belong on a canonical scenario "
        f"and the specification is where that is fixed."
    )


def idle_capability_problem(canonical: Iterable[str]) -> str | None:
    """Refuse a capability that can be claimed and gates no canonical scenario.

    Either the assets are not the ones this package thinks it shipped, or a
    capability has outlived its scenarios. Silent for assets that cannot be
    read, which fails the run elsewhere.
    """
    carried = set(canonical)
    if not carried:
        return None
    idle = sorted(
        c.tag
        for c in Capability
        if not c.reserved and not c.inexpressible and c.tag not in carried
    )
    if not idle:
        return None
    return (
        f"{' '.join(idle)} can be claimed and no canonical scenario carries it, "
        f"so a provider claiming it would be told nothing. The packaged assets "
        f"and the Capability enum disagree"
    )


def reserved_tag_problem(carried: Iterable[str]) -> str | None:
    """Refuse a reserved tag carried by a scenario this run collected.

    The mirror of :func:`unknown_tag_problem`: there the vocabulary is behind the
    assets, here it is ahead of them. The check does not tell the two possible
    mistakes apart, because the consequence is identical and the message below
    names both remedies.

    **The two halves have different sources, and only one of them is
    collected.** The canonical tags are read off the packaged files, so a ``-k``
    or a ``--deselect`` cannot narrow a run past the specification's half. An
    extension's tags have no such source -- the directory is found from the
    adopter's own test module -- so they come from what was collected. This hook
    is in practice handed the whole collection before anything is deselected, but
    that is pytest's hook order rather than a promise, and the half that must not
    be narrowable does not lean on it.
    """
    expired = expired_reservations(carried)
    if not expired:
        return None

    named = " ".join(capability.tag for capability in expired)
    return (
        f"reserved capabilities {named} are carried by scenarios this run "
        f"collected, and a reserved capability cannot be declared -- so every "
        f"scenario carrying one is skipped for a capability nobody is allowed "
        f"to claim, and the report shows a gap the provider may not have. "
        f"Either they came with the canonical feature files, and the scenarios "
        f"they were held open for now exist: remove them from "
        f"RESERVED_CAPABILITIES, so an adoption can declare them and be held "
        f"to them. Or they came from a feature file of your own under "
        f"extensions/, in which case pick tags of your own: a reserved tag "
        f"gates nothing and can never be declared."
    )


def _suite_feature(item: pytest.Item) -> Path | None:
    """The feature file behind a collected node, when this suite is what runs it.

    ``__scenario__`` is what pytest-bdd hangs on the function it generates, and
    it is readable at collection without running a fixture. ``None`` for a node
    that is not a scenario at all, and for a pytest-bdd scenario belonging to
    some other suite that happens to share the session.

    Which scenarios are this suite's is decided by
    :func:`~.extensions.uri_for`, the same derivation a report identifies a
    scenario by, so what is checked and what is recorded cannot disagree about
    what the run consisted of.
    """
    scenario = getattr(getattr(item, "function", None), "__scenario__", None)
    filename = getattr(getattr(scenario, "feature", None), "filename", None)
    if not filename:
        return None
    feature = Path(str(filename))
    return feature if uri_for(feature) is not None else None


@pytest.fixture(scope="session")
def tck_backend(compose_backend: ComposeBackend) -> typing.Iterator[RunningBackend]:
    """The Compose stack under test, started once for the whole session.

    Depends on an adopter-supplied ``compose_backend`` fixture returning a
    :class:`~.compose.ComposeBackend`, and yields the started stack's control
    and endpoint. An adoption then reads::

        @pytest.fixture(scope="session")
        def compose_backend() -> ComposeBackend:
            return ComposeBackend(
                compose_file="tests/tck/docker-compose.yaml",
                backend_ports=[8013],
            )

        @pytest.fixture(scope="session")
        def tck_config(tck_backend: RunningBackend) -> TckConfig:
            ...

    Session-scoped rather than module-scoped: two suites that drive the same
    backend must share one stack *and* one control, because the control
    remembers whether a disconnect left the backend down and two instances would
    each hold half of that knowledge.

    Lazy, like every fixture: a provider with no backend never requests it,
    never defines ``compose_backend``, and never needs Docker or the ``compose``
    extra installed. See :mod:`~.compose`.
    """
    yield from run_compose_backend(compose_backend)


@pytest.fixture
def tck_state(
    request: pytest.FixtureRequest, tck_config: TckConfig
) -> typing.Iterator[TckState]:
    """Per-scenario state, carried between step definitions."""
    # Resetting here rather than in an autouse fixture ties the reset to the
    # scenarios that actually use the TCK, and guarantees it happens after the
    # capability gate has had its say -- a skipped scenario never touches the
    # backend.
    tck_config.control.prepare_scenario()
    state = TckState(config=tck_config)
    yield state
    # The provider is identified in the report by what it called itself, and the
    # only thing that ever holds an instance is the scenario that made one.
    observe_provider_name(request.config, tck_config, state.provider_name)
    state.teardown()


@pytest.fixture(autouse=True)
def _tck_suite_binding(request: pytest.FixtureRequest) -> None:
    """Note which suite this scenario's module belongs to, before any gate.

    A ``tck_config`` that cannot be had -- it, or anything it depends on, being
    missing, failing or skipping -- leaves the run without a result.
    """
    feature = _suite_feature(request.node)
    if feature is None:
        return
    try:
        config: TckConfig = request.getfixturevalue("tck_config")
    except pytest.FixtureLookupError as missing:
        # An extensions folder of some other suite has no tck_config to miss.
        if missing.argname == "tck_config" and not is_canonical(feature):
            return
        _results(request).without_config(
            request.node.nodeid, f"there is no {missing.argname!r} fixture"
        )
        return
    except BaseException as error:  # a skip too: the run never got going
        _results(request).without_config(
            request.node.nodeid,
            f"tck_config could not be set up: {' '.join(str(error).split())[:300]}",
        )
        raise
    _results(request).bind(request.node.nodeid, config)


def _results(request: pytest.FixtureRequest) -> ResultsPlugin:
    return typing.cast(
        "ResultsPlugin",
        request.config.pluginmanager.get_plugin(RESULTS_PLUGIN),
    )


@pytest.fixture(autouse=True)
def _tck_scenario_gate(
    request: pytest.FixtureRequest, _tck_suite_binding: None
) -> None:
    """Autouse wrapper around the two gates a scenario passes before it runs.

    Plain functions behind a one-line fixture, so the decisions they make can be
    put under test without reaching inside a fixture object for the callable
    pytest wrapped -- which is private, and has moved between pytest versions.

    The order lives in :func:`apply_scenario_gates` for the same reason: it is
    a decision, and one a test should be able to make without a session.

    A skip raised here is the one kind :mod:`~.results` lets a canonical
    scenario be skipped by.
    """
    try:
        apply_scenario_gates(request)
    except pytest.skip.Exception as skipped:
        _results(request).gate_skipped(request.node.nodeid, str(skipped))
        raise


def apply_scenario_gates(request: pytest.FixtureRequest) -> None:
    """The gates a scenario passes before it runs, in the order they decide.

    Three tiers, narrowing from what holds for every provider in this language
    to what this one provider said, and the same order the Go and Java suites
    gate in:

    0. The vocabulary itself, at collection rather than here: a reserved tag
       fails the run outright, so no selection can bury it.
    1. :func:`inexpressible_gate` -- this SDK cannot put the question at all.
    2. :func:`adopter_tag_gate` -- this adoption did not select the scenario.
    3. :func:`capability_gate` -- this provider did not declare the capability.

    **Selection outranks the declaration.** A scenario an adoption deselected is
    not a capability the provider withheld, and gating the declaration first
    reports it as one -- a report then shows a provider declining something it
    was never asked.

    **It does not outrank the language-wide reason**, which is the tier Java has
    no equivalent of. That reason is permanent, says in as many words that
    nothing about the provider under test follows from it, and so misleads
    nobody about the provider; losing it to a local tag selection would trade a
    fact about this language for a fact about one adoption's options.
    """
    inexpressible_gate(request)
    adopter_tag_gate(request)
    capability_gate(request)


def _gated_capabilities(request: pytest.FixtureRequest) -> list[Capability]:
    """The capabilities this node's tags gate it on, in marker order.

    pytest-bdd names a marker after the tag with the at-sign stripped, and a tag
    carried by the feature or the rule reaches the node as a marker too.
    """
    return [
        capability
        for marker in request.node.iter_markers()
        if (capability := capability_for_marker(marker.name)) is not None
    ]


def inexpressible_gate(request: pytest.FixtureRequest) -> None:
    """Skip a scenario this SDK cannot express, whatever anyone declares.

    The one gate no adoption can change the answer to: it reads no
    ``tck_config``, and holds for every provider in this language. Empty in
    Python today -- see :data:`~.capability.INEXPRESSIBLE_CAPABILITIES`, where
    that is a measurement rather than an omission -- which is why the ordering
    is pinned by a test instead of left to be noticed.

    Also called by :func:`capability_gate`, so that gate stays complete on its
    own; reaching it twice costs an exhausted marker iterator, because the first
    call skipped if it had anything to say.
    """
    gated = _gated_capabilities(request)
    if not gated:
        return

    inexpressible = inexpressible_skip_reason(gated)
    if inexpressible is not None:
        pytest.skip(inexpressible)


def capability_gate(request: pytest.FixtureRequest) -> None:
    """Skip a scenario whose capability the provider did not declare.

    ``pytest.skip`` reports the scenario as skipped **with the reason**, and
    nothing about it can be mistaken for a pass.

    The gate keys off the node's markers rather than its requested fixtures.
    pytest-bdd resolves a step's fixtures lazily, as each step runs, so
    ``tck_config`` is not in ``request.fixturenames`` when this autouse fixture
    is set up -- guarding on that silently disabled the gate. Checking markers
    first also means the gate costs nothing for tests that are not TCK
    scenarios.

    **A capability this SDK cannot express is skipped first, and says so**, by
    :func:`inexpressible_gate`. Its scenarios would be skipped anyway, but with
    the wrong reason: "the provider does not declare it" reads as a decision the
    provider made, and no provider in this language had one to make. Checked
    before the declaration loop so that a scenario gated by both kinds reports
    the permanent, language-wide reason rather than whichever tag came first off
    the marker iterator.
    """
    inexpressible_gate(request)

    gated = _gated_capabilities(request)
    if not gated:
        return

    try:
        config: TckConfig = request.getfixturevalue("tck_config")
    except pytest.FixtureLookupError:
        return

    undeclared = undeclared_skip_reason(gated, config)
    if undeclared is not None:
        pytest.skip(undeclared)


def inexpressible_skip_reason(gated: Iterable[Capability]) -> str | None:
    """Why these scenarios cannot be run in this language at all, or ``None``.

    Says nothing about the provider, and says so, because the alternative
    reading is the one a reader will reach for: a capability missing from a
    report usually means the provider declined.

    Deterministic when more than one applies: the tags are sorted, so the
    message does not depend on the order markers come off a node.
    """
    for capability in sorted(gated, key=lambda c: c.tag):
        reason = capability.inexpressible_reason
        if reason is not None:
            return (
                f"not expressible in Python: {capability.tag} cannot be expressed "
                f"by this SDK, so no provider in this language can be asked: "
                f"{reason}. Nothing about the provider under test follows from "
                f"this skip"
            )
    return None


def undeclared_skip_reason(
    gated: Iterable[Capability], config: TckConfig
) -> str | None:
    """Why this provider is not being asked these scenarios, or ``None``.

    The other half of the pair, and the one that *is* about the provider: it did
    not claim what the scenario needs. Every capability missing is named, sorted,
    since pytest-bdd applies a scenario's tags from a set and the markers come
    off a node in a different order from run to run.
    """
    missing = sorted({c.tag for c in gated if not config.declares(c)})
    if not missing:
        return None
    return (
        f"not claimed: {' '.join(missing)}. "
        f"Claimed: {' '.join(config.sorted_capabilities) or '(none)'}"
    )


def adopter_tag_gate(request: pytest.FixtureRequest) -> None:
    """Skip an extension scenario this adoption's tag selection leaves out.

    The other gate on the same seam, and deliberately beside
    :func:`capability_gate` rather than anywhere else: both decide whether a
    scenario runs, both answer with ``pytest.skip`` so the scenario is reported
    as skipped **with the reason**, and a second mechanism for the same decision
    is how one of them comes to be bypassed.

    Not a runner-level ``--tags`` filter, which would be the obvious reach and
    cannot express this: a filter narrows the whole run, canonical scenarios
    included, and ``not @slow`` leaves an untagged scenario running where
    :attr:`~.config.TckConfig.include_tags` must skip it.

    **Canonical scenarios are exempt**, decided by
    :func:`~.extensions.is_canonical` -- the same derivation that tells a
    report's reader which half a scenario came from. The specification's
    scenarios are not an adopter's to select, and they carry only capability
    tags anyway, which this gate may not name.

    The tags come off the node's markers, exactly as the capability gate reads
    them, so a tag carried by the feature or the rule counts for selection too;
    pytest-bdd names a marker after the tag with the at-sign stripped.
    """
    feature = _suite_feature(request.node)
    if feature is None or is_canonical(feature):
        return

    try:
        config: TckConfig = request.getfixturevalue("tck_config")
    except pytest.FixtureLookupError:  # pragma: no cover - no adoption here
        return
    if not config.include_tags and not config.exclude_tags:
        return

    carried = {f"@{marker.name}" for marker in request.node.iter_markers()}
    # Exclude first: the narrower statement wins over the broader one.
    for reason in (
        excluded_skip_reason(carried, config),
        not_included_skip_reason(carried, config),
    ):
        if reason is not None:
            pytest.skip(reason)


def excluded_skip_reason(carried: Iterable[str], config: TckConfig) -> str | None:
    """Why this adoption excluded the scenario, or ``None``.

    **Names the tag that caused it**, not merely the option: an adoption
    excluding several tags otherwise has to guess which one matched, and the
    whole point of a skip over an absence is that it says what happened.
    """
    matched = sorted(set(carried) & set(config.exclude_tags))
    if not matched:
        return None
    return (
        f"scenario carries {' '.join(matched)}, which this adoption excludes. "
        f"Excluded: {' '.join(sorted(config.exclude_tags))}"
    )


def not_included_skip_reason(carried: Iterable[str], config: TckConfig) -> str | None:
    """Why this adoption's include set does not select the scenario, or ``None``.

    **Reached by an untagged scenario too**, which is the case that decides what
    ``include_tags`` means. Read as a hint, an option naming ``@rpc`` would run
    everything that is not about some other mode; read as a filter, it runs the
    scenarios saying they are about this one. It is a filter: a scenario the
    adopter forgot to tag is then skipped in every mode's run and says so,
    rather than running in all of them.
    """
    included = sorted(config.include_tags)
    if not included or set(carried) & set(included):
        return None
    return (
        f"scenario carries none of the tags this adoption includes. "
        f"Included: {' '.join(included)}"
    )


@pytest.fixture(scope="session", autouse=True)
def _tck_release_providers() -> typing.Iterator[None]:
    """Shut down whatever the suite registered once it is over."""
    yield
    api.shutdown()
    api.clear_providers()
