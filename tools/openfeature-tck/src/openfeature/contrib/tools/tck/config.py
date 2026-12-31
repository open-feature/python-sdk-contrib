"""The contract a provider author implements to run the suite."""

from __future__ import annotations

import typing
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field

from openfeature.provider import FeatureProvider

from .canonical import canonical_capabilities
from .capability import (
    INEXPRESSIBLE_CAPABILITIES,
    Capability,
    capability_for_tag,
)
from .control import BackendControl

__all__ = ["KnownDeviation", "ProviderFactory", "TckConfig"]

ProviderFactory = Callable[[], FeatureProvider]
"""Creates the provider under test.

A factory rather than a single instance because each scenario gets its own
provider, and because a provider often cannot be configured before the suite
starts -- a container stack's host ports do not exist until it is up.
"""

DEFAULT_EVENT_TIMEOUT = 12.0
DEFAULT_READY_TIMEOUT = 30.0


@dataclass(frozen=True)
class KnownDeviation:
    """A defect the provider is known to have, shown beside the results.

    It explains one of two things, and names which: the capability the defect
    keeps **unclaimed**, or the **basic** scenario it makes fail. It never changes
    a result: a failing basic scenario still fails the run. It is not for a
    design choice, which leaving the capability unclaimed reports on its own.
    Naming a claimed capability, or a scenario that is not a basic, is refused.

    A basic scenario that passes although a deviation names it is warned about,
    naming the entry to remove.

    Build one with :meth:`tracked` or :meth:`untracked` rather than by calling
    the constructor, so that which of the two a deviation is stays a decision
    someone made rather than a field someone forgot.
    """

    summary: str
    """What is wrong, for a person reading a comparison page.

    Required. A deviation with no summary records that something is wrong without
    saying what, which is worth less than the bare skip or failure it
    accompanies.
    """

    issue: str | None = None
    """Where the gap is tracked, or ``None`` when it is tracked nowhere yet.

    Prefer :meth:`tracked` as soon as there is an issue to point at.
    """

    capability: Capability | None = None
    """The capability the defect keeps unclaimed, or ``None`` for a basic scenario."""

    scenario: str | None = None
    """The basic scenario the defect makes fail, by the name the feature file
    gives it, or ``None`` when it concerns a capability."""

    @classmethod
    def tracked(
        cls,
        summary: str,
        issue: str,
        capability: Capability | None = None,
        *,
        scenario: str | None = None,
    ) -> KnownDeviation:
        """Record a deviation that is tracked somewhere.

        :param summary: what the gap is.
        :param issue: a URI where it is tracked.
        :param capability: the capability the defect keeps unclaimed.
        :param scenario: the basic scenario it makes fail, instead.
        """
        return cls(
            summary=summary, issue=issue, capability=capability, scenario=scenario
        )

    @classmethod
    def untracked(
        cls,
        summary: str,
        capability: Capability | None = None,
        *,
        scenario: str | None = None,
    ) -> KnownDeviation:
        """Record a deviation that is not tracked anywhere yet.

        Worth declaring even so: naming the defect is what separates it from a
        capability the provider chose not to support. Prefer :meth:`tracked` as
        soon as there is an issue to point at.

        :param summary: what the gap is.
        :param capability: the capability the defect keeps unclaimed.
        :param scenario: the basic scenario it makes fail, instead.
        """
        return cls(summary=summary, capability=capability, scenario=scenario)

    @property
    def is_tracked(self) -> bool:
        """Whether this deviation points at somewhere the gap is tracked."""
        return bool(self.issue)

    def as_json(self) -> dict[str, typing.Any]:
        document: dict[str, typing.Any] = {"summary": self.summary}
        # Omitted rather than null: the schema's `issue` is a uri-formatted
        # string when present, so an untracked deviation leaves the key out.
        if self.issue is not None:
            document["issue"] = self.issue
        if self.capability is not None:
            document["capability"] = self.capability.tag
        if self.scenario is not None:
            document["scenario"] = self.scenario
        return document


@dataclass(frozen=True)
class TckConfig:
    """Everything the TCK needs to test one provider.

    An adopting module supplies this through a session-scoped ``tck_config``
    fixture; the TCK owns everything else -- registering the provider, awaiting
    events, resetting the backend between scenarios, tearing down. If you find
    yourself writing test infrastructure, that is a defect in this package
    rather than something for you to work around.
    """

    name: str
    """Identifies the suite in test output, and scopes the OpenFeature domain
    the TCK registers providers under so two suites in the same session do not
    observe each other's providers.

    One per configuration: two ``tck_config`` fixtures using the same name fail
    the run.

    Use something that reads well in a failure message: ``"flagd-rpc"``,
    ``"in-memory"``.
    """

    control: BackendControl
    """The seam through which the TCK manipulates the backend.

    See :class:`~.control.BackendControl` for which implementation is right for
    your provider. The short version: a provider with a real backend drives it
    over the HTTP control API; a provider with no backend at all may control it
    in-process.
    """

    new_provider: ProviderFactory
    """Creates the provider under test, against a backend that is already
    running and seeded with the canonical flag set. Called once per scenario.

    Return a configured but uninitialised provider; the TCK initialises it.
    """

    new_unavailable_provider: ProviderFactory | None = None
    """Creates a provider pointed at a backend that does not exist.

    Point it at a closed port on localhost. Do not point it at the backend under
    test -- that must stay up, and simulated outages belong to :attr:`control`.
    Configure a short connection deadline: the scenario allows a bounded time
    for the error, and a provider with a 30-second connect timeout will not make
    it.

    Required only if :attr:`capabilities` includes
    :attr:`Capability.UNAVAILABLE_INIT`. Leaving both out is the honest
    configuration for a provider with no backend, and those scenarios are then
    skipped with the reason reported.
    """

    capabilities: Collection[Capability] = field(default=frozenset())
    """The optional parts of the provider contract this provider claims.

    **Nothing is claimed by default.** A canonical scenario tagged with a
    capability runs only if all its capabilities are claimed, and is otherwise
    reported as skipped, not claimed. Claim what the provider supports, written
    out: the basics, the untagged scenarios, run whatever is claimed.

    Typed as a ``Collection`` so that a set literal, a list or a generator all
    behave identically -- it is normalised to a frozenset on construction.

    Refused at construction: a reserved capability, one this language's SDK
    cannot express, and a claim no canonical scenario can test without another
    -- ``@events`` alone, whose scenarios all need ``@stale`` or
    ``@configuration-change`` as well.
    """

    include_tags: Collection[str] = ()
    """Adopter tags an extension scenario must carry to run, or empty for all.

    **A filter rather than a hint.** While this is non-empty, an extension
    scenario carrying none of these tags is skipped -- *including one carrying
    no tags at all*, which is the case the two readings disagree about. An
    adoption whose extensions cover two provider modes names the mode's tag here
    and runs the suite twice, and a scenario it forgot to tag is skipped in both
    runs rather than run in both.

    **Only an adopter's own tags.** :attr:`capabilities` is what gates a
    capability, and naming a capability tag here is refused: a capability skip
    carries the declaration that produced it, where this gate would record
    nothing about why the scenario did not run.

    Canonical scenarios ignore this entirely -- the specification's scenarios are
    not an adopter's to select. See
    :func:`~.plugin.not_included_skip_reason`.
    """

    exclude_tags: Collection[str] = ()
    """Adopter tags whose extension scenarios are skipped.

    For a scenario an adoption keeps but cannot run yet: a rule behind a backend
    version it has not deployed, a mode the provider has not grown. The skip
    names the tag, so the run says which selection held the scenario back rather
    than leaving it absent.

    **Wins over :attr:`include_tags`**, so a scenario carrying both an included
    and an excluded tag is skipped. Otherwise the narrower statement -- "not
    this one" -- would be overridden by the broader one.

    Like :attr:`include_tags`: adopter tags only, and canonical scenarios are
    exempt. Naming one tag in both options is refused at construction.
    """

    known_deviations: Sequence[KnownDeviation] = ()
    """Gaps this provider is known to have, with each one tracked somewhere.

    An acknowledgement, not an excuse: it changes no result. Each is printed
    beside the results, explaining an unclaimed capability or a failing basic
    scenario. See :class:`KnownDeviation`.
    """

    event_timeout: float = DEFAULT_EVENT_TIMEOUT
    """Seconds to wait for a provider event.

    The single most important knob for a provider author, because providers
    observe backend changes on wildly different timescales. A streaming provider
    sees a configuration change in milliseconds; one polling every 30 seconds
    may need most of a poll interval. Set it to comfortably exceed your
    worst-case detection latency, or the suite reports timeouts that are really
    just impatience.

    Scenarios can tighten this with the explicit ``within {int}ms`` step, which
    always wins over this value.
    """

    ready_timeout: float = DEFAULT_READY_TIMEOUT
    """Seconds to wait for a provider to reach ``READY`` during initialisation.

    Also how long ``the client should be in … state`` waits for the state it
    names.

    Also the longest the suite waits on a direct ``shutdown`` or ``initialize``
    call before giving up on it and recording the wait as a failure, so that a
    provider whose shutdown hangs on a backend that is gone fails its scenario
    with a message rather than hanging the session. And the longest it waits,
    with a warning rather than a failure, for the provider to shut down when it
    is replaced at the end of a scenario.
    """

    def __post_init__(self) -> None:
        problems: list[str] = []

        if not self.name:
            problems.append(
                "name is required: it scopes the OpenFeature domain and identifies "
                "the suite in test output"
            )
        if self.control is None:
            problems.append(
                "control is required: see BackendControl for which implementation "
                "fits your provider"
            )
        if self.new_provider is None:
            problems.append(
                "new_provider is required: the TCK has nothing to test without it"
            )

        # Normalise whatever iterable the caller passed into a frozenset, so a
        # set literal, a list or a generator all behave the same.
        object.__setattr__(self, "capabilities", frozenset(self.capabilities))

        unknown = [c for c in self.capabilities if not isinstance(c, Capability)]
        if unknown:
            problems.append(
                f"unknown capabilities {unknown!r}: capabilities are the members of "
                f"the Capability enum"
            )

        # Normalised the same way, and for the same reason: a list, a set or a
        # generator of tags all arrive as one frozenset, so the gate and the skip
        # reasons cannot depend on how the adoption spelled them. A single string
        # is caught first, because a frozenset of one is one character at a time.
        for option in ("include_tags", "exclude_tags"):
            written = getattr(self, option)
            if isinstance(written, str):
                problems.append(
                    f"{option} is the single string {written!r}: it takes a "
                    f"collection of tags, and a bare string would be read one "
                    f"character at a time. Write ({written!r},)"
                )
                written = ()
            object.__setattr__(self, option, frozenset(written))

        object.__setattr__(self, "known_deviations", tuple(self.known_deviations))

        problems.extend(reserved_problems(self.capabilities))
        problems.extend(inexpressible_problems(self.capabilities))
        problems.extend(untestable_problems(self.capabilities))
        problems.extend(deviation_problems(self.known_deviations, self.capabilities))
        problems.extend(tag_selection_problems(self.include_tags, self.exclude_tags))

        if (
            Capability.UNAVAILABLE_INIT in self.capabilities
            and self.new_unavailable_provider is None
        ):
            problems.append(
                "capabilities declares Capability.UNAVAILABLE_INIT but "
                "new_unavailable_provider is None: the @unavailable scenarios need a "
                "provider pointed at a backend that does not exist. Supply one, or "
                "remove the capability so those scenarios are skipped with a reason"
            )

        if problems:
            joined = "\n  - ".join(problems)
            msg = f"invalid TckConfig:\n  - {joined}"
            raise ValueError(msg)

    @property
    def domain(self) -> str:
        """The OpenFeature domain this suite registers its providers under.

        Suite-scoped rather than scenario-scoped: registering a new provider in
        the same domain replaces the previous one, where a fresh domain per
        scenario would leave every provider of the suite registered and, for a
        provider holding a network connection, leak one connection per scenario.
        """
        return f"tck/{self.name}"

    def declares(self, capability: Capability) -> bool:
        return capability in self.capabilities

    @property
    def sorted_capabilities(self) -> list[str]:
        return sorted(c.tag for c in self.capabilities)


def reserved_problems(declared: Iterable[Capability]) -> list[str]:
    """Refuse a reserved capability named in a configuration.

    A reserved capability gates no scenario, so declaring it cannot be verified
    either way, and it would reach the report's declaration, which the schema
    forbids.

    Refused rather than dropped quietly or warned about: the adopter wrote it
    down and meant something by it, and construction is where their own code is
    still on the stack to say which line to fix.
    """
    reserved = sorted(
        capability.tag
        for capability in declared
        if isinstance(capability, Capability) and capability.reserved
    )
    if not reserved:
        return []
    claimable = " ".join(
        sorted(
            c.tag
            for c in Capability
            if not c.reserved and c not in INEXPRESSIBLE_CAPABILITIES
        )
    )
    return [
        f"reserved capabilities {' '.join(sorted(set(reserved)))} cannot be claimed: "
        f"no scenario carries them, so the claim cannot be verified, cannot produce a "
        f"skip, and would tell a reader of the report only that something was claimed "
        f"and nothing examined. The capabilities that can be claimed are {claimable}"
    ]


def untestable_problems(declared: Iterable[Capability]) -> list[str]:
    """Refuse a claim that no canonical scenario can test.

    A scenario runs only when all its capabilities are claimed, so a capability
    whose every scenario needs another one, unclaimed, is claimed and never
    examined. Derived from the packaged feature files, and each message names
    the smallest addition that would make it testable.
    """
    try:
        scenarios = set(canonical_capabilities().values())
    except Exception:  # an unreadable set of scenarios fails the run itself
        return []

    claimed = {c for c in declared if isinstance(c, Capability) and not c.reserved}
    problems: list[str] = []
    for capability in sorted(claimed, key=lambda c: c.tag):
        needed = [
            tags - claimed
            for tags in scenarios
            if capability in tags and not tags & set(INEXPRESSIBLE_CAPABILITIES)
        ]
        if not needed or frozenset() in needed:
            continue
        fewest = min(len(missing) for missing in needed)
        additions = sorted(
            {
                " and ".join(sorted(c.tag for c in missing))
                for missing in needed
                if len(missing) == fewest
            }
        )
        problems.append(
            f"{capability.tag} is claimed, and no canonical scenario can test it: "
            f"every scenario tagged with it needs a capability that is not claimed. "
            f"Claim {' or '.join(additions)} as well, or do not claim it"
        )
    return problems


def inexpressible_problems(declared: Iterable[Capability]) -> list[str]:
    """Refuse a capability this language's SDK cannot put the question for.

    Refused here rather than left to adopters, because otherwise every adopter in
    the language has to know a fact about their language and remember to act on
    it, and a single wrong one puts a claim in a report that no scenario could
    have verified.

    **The message names the property of the SDK, not the rule.** An adopter who
    reaches this has done nothing wrong, so the error has to tell them something
    they could not have known.

    Separate from :func:`reserved_problems` even though both end in a refusal. A
    reserved capability is global and temporary; an inexpressible one is this
    language's and permanent. Collapsing them would make the two
    indistinguishable at the only moment anybody is looking.
    """
    refused = [
        capability
        for capability in declared
        if isinstance(capability, Capability) and capability.inexpressible
    ]
    if not refused:
        return []
    return [
        f"{capability.tag} cannot be declared in this language: {reason}. No "
        f"provider in this SDK can be asked the question its scenarios put, so a "
        f"declaration could not be verified either way, and its absence from a "
        f"report says nothing about your provider. Its scenarios are skipped with "
        f"that reason. This is not a reservation -- the scenarios exist and other "
        f"languages run them -- and there is nothing for you to fix; it changes "
        f"when the SDK does"
        for capability in sorted(refused, key=lambda c: c.tag)
        if (reason := capability.inexpressible_reason) is not None
    ]


def deviation_problems(
    deviations: Sequence[KnownDeviation], claimed: Collection[Capability] = ()
) -> list[str]:
    """Refuse a deviation that says nothing a consumer can use, or too much.

    A deviation is prose written for a human comparing providers, and no suite can
    check prose. What it can check is that the prose is there, and that what it
    explains can be explained: an unclaimed capability, or a basic scenario.
    """
    problems: list[str] = []

    for index, deviation in enumerate(deviations):
        entry = f"known_deviations[{index}]"
        if not deviation.summary or not deviation.summary.strip():
            problems.append(
                f"{entry} has no summary: a deviation exists to say what the gap "
                f"is, and one that does not say it leaves a consumer no better off "
                f"than the bare skip or failure it accompanies. It is the one field "
                f"the report schema requires"
            )

        capability, scenario = deviation.capability, deviation.scenario
        if (capability is None) == (scenario is None):
            problems.append(
                f"{entry} must name either the capability its defect keeps "
                f"unclaimed or the basic scenario it makes fail, and not both"
            )
        elif capability is not None:
            problems.extend(_capability_deviation_problems(entry, capability, claimed))
        elif scenario is not None:
            problems.extend(_scenario_deviation_problems(entry, scenario))

    return problems


def _capability_deviation_problems(
    entry: str, capability: Capability, claimed: Collection[Capability]
) -> list[str]:
    if not isinstance(capability, Capability):
        return [
            f"{entry} names unknown capability {capability!r}: capabilities are "
            f"the members of the Capability enum"
        ]
    if capability.reserved:
        return [
            f"{entry} names the reserved capability {capability.tag}: no scenario "
            f"carries that tag, so nothing was failed or skipped for this "
            f"deviation to explain. Remove it, or name the capability whose "
            f"scenarios the gap actually affects"
        ]
    if capability.inexpressible:
        return [
            f"{entry} names {capability.tag}, which cannot be expressed in this "
            f"language: {capability.inexpressible_reason}. No provider in this SDK "
            f"can attempt its scenarios, so the entry would attribute to your "
            f"provider a gap that belongs to the language"
        ]
    if capability in claimed:
        return [
            f"{entry} names {capability.tag}, which is claimed. A deviation "
            f"explains why a capability is not claimed and never excuses a "
            f"failure: do not claim {capability.tag}, or remove the entry"
        ]
    return []


def _scenario_deviation_problems(entry: str, scenario: str) -> list[str]:
    try:
        scenarios = canonical_capabilities()
    except Exception:  # an unreadable set of scenarios fails the run itself
        return []
    if not scenarios:
        return []
    tags = [tags for (_, name, _), tags in scenarios.items() if name == scenario]
    if not tags:
        return [
            f"{entry} names the scenario {scenario!r}, and no canonical scenario "
            f"is called that. Name a basic scenario as its feature file does"
        ]
    if not any(not gated for gated in tags):
        return [
            f"{entry} names the scenario {scenario!r}, which is not a basic one: "
            f"it is gated by {' '.join(sorted({c.tag for c in tags[0]}))}. Leave "
            f"that capability unclaimed and name it instead"
        ]
    return []


def tag_selection_problems(
    include_tags: Iterable[str], exclude_tags: Iterable[str]
) -> list[str]:
    """Refuse a tag selection that cannot mean what it says.

    Three refusals, and the reason each is a refusal rather than a quiet
    correction is the same: the gate silently matches nothing where the adopter
    wrote something, which reads in a report exactly like a selection that was
    satisfied.

    * A **malformed tag** -- no at-sign, nothing after it, surrounding
      whitespace -- matches no scenario, because a Gherkin tag is what a
      scenario carries and that is the spelling it carries.
    * A **capability tag** belongs to :attr:`TckConfig.capabilities`, whose skip
      carries the declaration that produced it. Selecting on it here would skip
      the same scenarios while recording nothing about why, and would let this
      gate contradict a declaration the adoption made.
    * A tag named in **both options** has no reading at all: exclude wins, so
      including it says nothing, and an option that says nothing is a sentence
      somebody wrote believing it did.

    Checked at construction, which for the session-scoped ``tck_config`` fixture
    is once at suite start: a misconfiguration fails the run cleanly, with the
    adopter's own code on the stack to say which line to fix, rather than once
    per scenario or not until the scenario a wrong tag was meant to select
    silently does not appear.
    """
    problems: list[str] = []
    named: list[frozenset[str]] = []

    for option, tags in (
        ("include_tags", include_tags),
        ("exclude_tags", exclude_tags),
    ):
        collected = frozenset(tags)
        named.append(collected)

        # A Capability member is itself a str whose value carries no at-sign, so
        # it would read as malformed; it is the likeliest form of the mistake
        # below in Python, and the message for that one is the one that helps.
        capability_named = {
            tag
            for tag in collected
            if isinstance(tag, Capability)
            or (isinstance(tag, str) and capability_for_tag(tag) is not None)
        }
        malformed = sorted(
            repr(tag)
            for tag in collected - capability_named
            if not isinstance(tag, str)
            or len(tag) < 2
            or not tag.startswith("@")
            or tag.strip() != tag
        )
        if malformed:
            problems.append(
                f"{option} names {', '.join(malformed)}: a tag is the Gherkin "
                f"spelling a scenario carries, so it starts with '@', has "
                f"something after the '@', and carries no surrounding "
                f"whitespace. Anything else matches no scenario, which reads "
                f"like a selection that was satisfied"
            )

        capabilities = sorted(
            tag.tag if isinstance(tag, Capability) else tag for tag in capability_named
        )
        if capabilities:
            problems.append(
                f"{option} names the TCK capability tags "
                f"{' '.join(capabilities)}: gate them through capabilities "
                f"instead, which skips their scenarios with the declaration "
                f"that produced the skip. Selecting on them here would skip the "
                f"same scenarios while recording nothing about why, and could "
                f"contradict the declaration this configuration makes. This "
                f"option is for tags of your own"
            )

    both = sorted(named[0] & named[1], key=repr)
    if both:
        problems.append(
            f"{' '.join(str(tag) for tag in both)} named by both include_tags "
            f"and exclude_tags: a tag is one or the other. An excluded tag "
            f"wins, so including it as well says nothing"
        )

    return problems


def capabilities_of(values: Iterable[Capability]) -> frozenset[Capability]:
    """Convenience for building a capability set from any iterable."""
    return frozenset(values)
