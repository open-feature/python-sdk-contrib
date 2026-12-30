"""The pytest half of the conformance report: turning a run into the two documents.

Kept apart from :mod:`report`, which knows what an envelope *is*, and from
:mod:`messages`, which knows what a Cucumber Messages stream is; neither knows
anything about pytest. Everything here is translation -- a pytest node into a
scenario, a :class:`pytest.TestReport` into a step status, the end of a session
into a pair of files on disk.

Two translations matter.

**Skips.** pytest reports a skip honestly, unlike some runners, and Cucumber's
``SKIPPED`` says the same thing, so a capability-gated scenario reaches the
stream as skipped without anything having to be decided. What the stream does not
say is *why* -- and it does not need to, because the envelope carries the
provider's declaration and the stream carries the scenario's tags, so the reason
for the skip follows from the two. The skip message is carried anyway, on the
setup hook's result, because a person reading the stream should not have to
perform that derivation.

**Expected failures.** A scenario marked ``xfail`` is one pytest reports as
skipped and finishes green on. The provider still did not satisfy it, so the
stream reports it as failed. The acknowledgement belongs in the envelope's
``knownDeviations``, where it is a claim about the provider rather than a
softening of the result.
"""

from __future__ import annotations

import json
import os
import time
import typing
from pathlib import Path

import pytest

from .config import KnownDeviation, TckConfig
from .extensions import CANONICAL_DIRECTORY, uri_for
from .messages import (
    FeatureCatalog,
    ScenarioIdentity,
    ScenarioRun,
    Status,
    StepRun,
    feature_uri,
    worse,
    write_stream,
)
from .report import (
    REPORT_DIR_ENV,
    TCK_DISTRIBUTION,
    TCK_IMPLEMENTATION,
    PhaseOutcome,
    Results,
    SuiteReport,
    distribution_version,
    envelope_file_name,
    normalise_tags,
    stream_file_name,
    write_envelope,
)

__all__ = [
    "ReportEmitter",
    "classify_phase",
    "scenario_identity",
    "scenario_run",
]

EMITTER_KEY: pytest.StashKey[ReportEmitter] = pytest.StashKey()
"""Where the session's emitter lives, so a fixture can reach it from a request."""

_EXAMPLE_PARAM = "_pytest_bdd_example"
"""The parameter pytest-bdd renders a Scenario Outline over.

An implementation detail of pytest-bdd, named here rather than spelled inline so
that a version bump that renames it fails in one place. The alternative -- asking
the scenario template for its examples -- would have to work out which row *this*
node is, which is the question the callspec already answers.
"""

_MAX_REASON = 500
"""How much of a failure message the stream carries.

A message is for a person reading a comparison page, not for debugging: whoever
ran the suite has the traceback. Whole tracebacks in a published document also
leak local paths.
"""

_SKIPPED = pytest.skip.Exception
"""What ``pytest.skip`` raises, named so a step hook can recognise it."""


def scenario_identity(node: pytest.Item) -> ScenarioIdentity | None:
    """Describe a pytest node as a Gherkin scenario, or return ``None``.

    ``__scenario__`` is what pytest-bdd hangs on the function it generates, so
    its presence is also the test for "is this a TCK scenario at all" -- and it
    is readable at collection, without running a single fixture, which is what
    lets a scenario skipped before its first step still be accounted for.
    """
    scenario = getattr(getattr(node, "function", None), "__scenario__", None)
    if scenario is None:
        return None

    feature = getattr(scenario, "feature", None)
    tags: set[str] = set(getattr(scenario, "tags", None) or ())
    tags |= set(getattr(feature, "tags", None) or ())
    rule = getattr(scenario, "rule", None)
    if rule is not None:
        tags |= set(getattr(rule, "tags", None) or ())
    tags |= _examples_tags(node, scenario)

    filename = str(getattr(feature, "filename", ""))
    path = Path(filename)
    relative = str(getattr(feature, "rel_filename", "") or path.name)

    return ScenarioIdentity(
        # Derived from where the file is, falling back to what pytest-bdd called
        # it. pytest-bdd names a feature by its parent directory joined to its
        # own name, which two files can share: an extension at
        # extensions/gherkin/errors.feature arrives under exactly the uri
        # the canonical errors.feature already occupies, and the payload carries
        # one source per uri.
        uri=uri_for(path) or feature_uri(relative),
        path=path,
        name=str(getattr(scenario, "name", "")),
        example=_example_of(node),
        tags=normalise_tags(tags),
    )


def _examples_tags(node: pytest.Item, scenario: object) -> set[str]:
    """The tags of the Examples block *this row* came from.

    Gherkin allows an Examples block to carry its own tags, so two rows of one
    Scenario Outline can differ in which capability gates them. Those tags are
    not on the scenario, the feature or the rule, so a stream built from those
    three alone would show a row the capability gate skipped as carrying no
    capability at all -- and the envelope's declaration would then not explain
    the skip, which is the one derivation the format asks a consumer to make.

    Resolved by intersecting the tags the scenario's Examples blocks declare with
    the markers pytest actually put on this node: pytest-bdd attaches an Examples
    block's tags as marks on that block's parameter sets, so the intersection
    names this row's blocks without having to work out which block a row came
    from, and admits nothing that is not a Gherkin tag of this scenario.

    No canonical feature file uses per-Examples tags today, so this is latent --
    but it is latent in the direction of under-reporting a skip, which is the one
    failure mode the format exists to rule out.
    """
    declared: set[str] = set()
    for examples in getattr(scenario, "examples", None) or ():
        declared |= set(getattr(examples, "tags", None) or ())
    if not declared:
        return set()
    return declared & {marker.name for marker in node.iter_markers()}


def _example_of(node: pytest.Item) -> tuple[tuple[str, str], ...]:
    """The Examples row this node came from, keyed by column header.

    No longer reported -- Cucumber Messages identifies an outline row by the AST
    node id of the table row a pickle was compiled from, which is exact and which
    every runner that emits Messages already carries. This survives as the *join
    key*: it is the one description of a row that both a pytest-bdd node and a
    Gherkin pickle can produce independently, so it is how a node is matched to
    its pickle. Matching on the pickle's name would not work, because the
    compiler interpolates the row's parameters into it and pytest-bdd does not.

    pytest-bdd renders an outline by parametrizing the generated test over one
    dict per row, keyed by the Examples column header, and pytest hangs it on the
    node's callspec. A scenario that is not an outline is not parametrized and
    has no callspec at all, which is why the empty tuple is the answer for one --
    and it matches the empty row of a pickle with a single AST node id.

    Values are passed through as the parser produced them: Gherkin cells are
    strings, and both sides of the join have to agree on ``"1"`` rather than one
    of them guessing it was meant as a number.
    """
    params = getattr(getattr(node, "callspec", None), "params", None)
    if not isinstance(params, dict):
        return ()
    row = params.get(_EXAMPLE_PARAM)
    if not isinstance(row, dict):
        return ()
    # Column order, as the feature file wrote it, because dicts preserve
    # insertion order and pytest-bdd builds this one from the header row.
    # pytest-bdd doubles every backslash of a cell in the parameter, and the
    # pickle it has to match holds the cell as written.
    return tuple(
        (str(header), str(cell).replace("\\\\", "\\")) for header, cell in row.items()
    )


class ReportEmitter:
    """Records what each scenario did, and writes a suite's report when told to.

    :class:`~.results.ResultsPlugin` judges the run and calls :meth:`publish`
    for every suite, so what a report says is what the run decided. This class
    only collects what the two files are made of.
    """

    def __init__(self, config: pytest.Config) -> None:
        self._config = config
        self.directory = os.environ.get(REPORT_DIR_ENV, "").strip()
        """Where reports go; empty when none was asked for."""
        self._suites: dict[str, SuiteReport] = {}
        self._identities: dict[str, ScenarioIdentity] = {}
        self._phases: dict[str, list[PhaseOutcome]] = {}
        self._steps: dict[str, list[StepRun]] = {}
        self._step_started: dict[str, int] = {}
        config.stash[EMITTER_KEY] = self

    def configure(self, config: TckConfig) -> None:
        """Note the configuration a suite runs with."""
        self._suites.setdefault(config.name, SuiteReport(config=config))

    def observe_provider_name(self, suite: str, name: str) -> None:
        if suite in self._suites:
            self._suites[suite].observe_provider_name(name)

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        for item in items:
            identity = scenario_identity(item)
            if identity is not None:
                self._identities[item.nodeid] = identity

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self._phases.setdefault(report.nodeid, []).append(_phase_outcome(report))

    # -- what each Gherkin step did ------------------------------------------
    #
    # pytest reports a scenario, not its steps. Cucumber Messages records a
    # result per step, and inventing one -- marking all eight steps failed
    # because the scenario failed -- would be saying something untrue about the
    # seven that passed and the ones that were never reached. pytest-bdd's step
    # hooks are the only place the truth is available.

    def pytest_bdd_before_step(
        self, request: pytest.FixtureRequest, step: object
    ) -> None:
        self._step_started[request.node.nodeid] = time.time_ns()

    def pytest_bdd_after_step(self, request: pytest.FixtureRequest) -> None:
        self._finish_step(request, Status.passed)

    def pytest_bdd_step_error(
        self, request: pytest.FixtureRequest, exception: BaseException
    ) -> None:
        # A step that calls ``pytest.skip`` raises through the same hook as one
        # that failed, and the two are not the same result. Told apart by the
        # exception type rather than by the message, which is prose.
        if isinstance(exception, _SKIPPED):
            self._finish_step(request, Status.skipped, exception)
            return
        self._finish_step(request, Status.failed, exception)

    def pytest_bdd_step_func_lookup_error(
        self, request: pytest.FixtureRequest, exception: BaseException
    ) -> None:
        # UNDEFINED rather than FAILED: the step was never run, because nothing
        # claimed to know how to run it. That is a defect in an adoption rather
        # than a finding about the provider, and the stream says which.
        self._step_started.setdefault(request.node.nodeid, time.time_ns())
        self._finish_step(request, Status.undefined, exception)

    def _finish_step(
        self,
        request: pytest.FixtureRequest,
        status: Status,
        exception: BaseException | None = None,
    ) -> None:
        node_id = request.node.nodeid
        finished = time.time_ns()
        self._steps.setdefault(node_id, []).append(
            StepRun(
                status=status,
                message=_reason(str(exception)) if exception is not None else "",
                exception_type=type(exception).__name__
                if exception is not None
                else "",
                started_ns=self._step_started.pop(node_id, finished),
                finished_ns=finished,
            )
        )

    # -- writing --------------------------------------------------------------

    def publish(
        self,
        name: str,
        node_ids: typing.Iterable[str],
        conformance: str | None,
        outdated: typing.Sequence[KnownDeviation] = (),
    ) -> tuple[bool, str]:
        """Write a suite's report, or remove the one an earlier run left.

        :param conformance: ``None`` for a partial run or one with no result,
            which gets no report.
        :param outdated: known deviations to leave out of the report.
        :returns: whether all is well, and what to say about it, if anything.

        A run that asked for a report and did not get one it should have is how
        a publishing pipeline ends up serving a stale result, so that is a
        failure.
        """
        if not self.directory:
            return True, ""
        directory = Path(self.directory)
        try:
            self._remove(directory, name)
            suite = self._suites.get(name)
            # What a report is made of stays in the workers that ran it.
            if conformance is not None and self._config.pluginmanager.hasplugin(
                "dsession"
            ):
                return False, (
                    f"tck [{name}]: no report is written under pytest-xdist; run "
                    f"the suite without -n to get one"
                )
            if conformance is None or suite is None:
                return True, f"tck [{name}]: no report is written for this run"
            return self._write(directory, suite, node_ids, conformance, outdated)
        except OSError as error:
            return False, (
                f"tck [{name}]: could not write the conformance report to "
                f"{directory}: {error}"
            )

    def remove_all(self) -> None:
        """Remove every report this TCK left in the directory.

        For a run in which some suite was never configured: its report cannot be
        told by name, and an earlier one must not outlive it.
        """
        if not self.directory:
            return
        for path in Path(self.directory).glob("*.json"):
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
                implementation = document["tck"]["implementation"]
            except (OSError, ValueError, TypeError, KeyError):
                continue
            if implementation == TCK_IMPLEMENTATION:
                path.unlink()
                path.with_suffix(".ndjson").unlink(missing_ok=True)

    def _remove(self, directory: Path, name: str) -> None:
        (directory / envelope_file_name(name)).unlink(missing_ok=True)
        (directory / stream_file_name(name)).unlink(missing_ok=True)

    def _write(
        self,
        directory: Path,
        suite: SuiteReport,
        node_ids: typing.Iterable[str],
        conformance: str,
        outdated: typing.Sequence[KnownDeviation],
    ) -> tuple[bool, str]:
        name = suite.config.name
        catalog = FeatureCatalog()
        for node_id in node_ids:
            identity = self._identities.get(node_id)
            phases = self._phases.get(node_id)
            if identity is None or not phases:
                continue  # an own test that was deselected
            catalog.load(identity)
            if catalog.pickle_for(identity) is None:
                if not identity.uri.startswith(f"{CANONICAL_DIRECTORY}/"):
                    continue  # an own test is no part of the result
                return False, (
                    f"tck [{name}]: {identity.uri} scenario {identity.name!r}"
                    f"{_row(identity)} matched no Gherkin pickle, so no report is "
                    f"written"
                )
            suite.record(
                node_id,
                scenario_run(identity, phases, self._steps.get(node_id, [])),
            )

        # Both under temporary names first, so that no reader sees half a file.
        path = directory / envelope_file_name(name)
        stream_path = directory / stream_file_name(name)
        partial = [p.with_name(f".{p.name}.tmp") for p in (stream_path, path)]
        digest = write_stream(
            partial[0],
            catalog,
            suite.sorted_runs,
            implementation=TCK_IMPLEMENTATION,
            implementation_version=distribution_version(TCK_DISTRIBUTION),
        )
        envelope = suite.build(
            Results(location=stream_path.name, digest=digest),
            conformance,
            [d for d in suite.config.known_deviations if d not in outdated],
        )
        write_envelope(partial[1], envelope)
        partial[0].replace(stream_path)
        partial[1].replace(path)

        counts = ", ".join(
            f"{count} {status}" for status, count in sorted(suite.counts().items())
        )
        return True, (
            f"tck [{name}]: report written to {path} with results in "
            f"{stream_path.name} ({counts})"
        )


def _row(identity: ScenarioIdentity) -> str:
    if not identity.example:
        return ""
    row = " ".join(f"{header}={cell}" for header, cell in identity.example)
    return f" [{row}]"


def _phase_outcome(report: pytest.TestReport) -> PhaseOutcome:
    """Reduce a pytest phase report to what the conformance report needs."""
    xfail_reason: str | None = getattr(report, "wasxfail", None)
    message = _skip_reason(report) if report.skipped else _failure_reason(report)
    return PhaseOutcome(
        when=report.when or "",
        outcome=report.outcome,
        xfail_reason=xfail_reason,
        message=message,
        start=getattr(report, "start", 0.0),
        stop=getattr(report, "stop", 0.0),
    )


def scenario_run(
    identity: ScenarioIdentity,
    phases: list[PhaseOutcome],
    steps: list[StepRun],
) -> ScenarioRun:
    """Assemble one scenario's execution from what pytest reported about it.

    The scenario's own status is the most serious of its phases', so a scenario
    whose steps passed and whose teardown then blew up is a failed scenario: the
    phase that reports last must not be the one that decides.
    """
    starts = [phase.start for phase in phases if phase.start]
    stops = [phase.stop for phase in phases if phase.stop]
    run = ScenarioRun(
        identity=identity,
        steps=list(steps),
        started_ns=int(min(starts, default=0.0) * 1_000_000_000),
        finished_ns=int(max(stops, default=0.0) * 1_000_000_000),
    )
    for phase in phases:
        status, message = classify_phase(phase)
        result = StepRun(
            status=status,
            message=message,
            started_ns=int(phase.start * 1_000_000_000),
            finished_ns=int(phase.stop * 1_000_000_000),
        )
        if phase.when == "setup":
            run.setup = result
        elif phase.when == "teardown":
            run.teardown = result
        upgraded = worse(run.status, status)
        if upgraded is not run.status:
            # The message belongs to whichever phase decided the verdict, so a
            # teardown failure does not inherit the reason a passing call gave.
            run.message = message
        run.status = upgraded
    return run


def classify_phase(phase: PhaseOutcome) -> tuple[Status, str]:
    """Map one pytest phase onto a Cucumber status.

    The one decision that is not a rename: an expected failure is still a
    failure. pytest reports an ``xfail`` as skipped and exits zero; the provider
    did not satisfy the scenario, and a stream calling it anything else would
    hide exactly the deviation the marker was added to keep visible. The
    acknowledgement goes in the envelope's ``knownDeviations`` instead, which is
    where a claim about the provider belongs.
    """
    if phase.outcome == "skipped" and phase.xfail_reason is not None:
        return Status.failed, _reason(f"expected failure: {phase.xfail_reason}")
    if phase.outcome == "failed":
        return Status.failed, phase.message or "failed"
    if phase.outcome == "skipped":
        return Status.skipped, phase.message or "skipped"
    return Status.passed, ""


def _skip_reason(report: pytest.TestReport) -> str:
    longrepr = report.longrepr
    if isinstance(longrepr, tuple) and len(longrepr) == 3:
        return _reason(str(longrepr[2]).removeprefix("Skipped: "))
    return _reason(str(longrepr)) if longrepr else ""


def _failure_reason(report: pytest.TestReport) -> str:
    message = getattr(getattr(report.longrepr, "reprcrash", None), "message", "")
    if not message:
        message = str(report.longrepr) if report.longrepr else ""
    return _reason(message)


def _reason(message: str) -> str:
    collapsed = " ".join(message.split())
    if len(collapsed) <= _MAX_REASON:
        return collapsed
    return collapsed[: _MAX_REASON - 1].rstrip() + "…"


def observe_provider_name(
    config: pytest.Config, tck_config: TckConfig, provider_name: str | None
) -> None:
    """Record what the provider called itself, for the suite the run is in.

    The provider's own metadata name rather than the suite name, because the two
    answer different questions: the suite name is chosen to read well in a
    failure message, which makes it the configuration and it is reported as one.
    """
    emitter: ReportEmitter | None = config.stash.get(EMITTER_KEY, None)
    if emitter is not None and provider_name:
        emitter.observe_provider_name(tck_config.name, provider_name)
