# OpenFeature TCK (Python)

A conformance suite any OpenFeature Python provider can adopt to check that it implements the
provider contract of the specification.

It is the Python implementation of [Appendix F][appendix-f], which defines the Gherkin scenarios, the
canonical flag set and the control API every language's TCK runs, and carries the reasoning behind
all of it. **This README documents the Python binding and nothing else**; where a question is not
Python's, it links there.

Tracking issue: [open-feature/spec#417][tracking]. **Status: proof of concept**, so expect breaking
changes. The one known gap that is this package's rather than the suite's: no multi-provider suite,
because the Python SDK has no multi-provider.

## Quick start

Two fixtures and one call.

```bash
pip install 'openfeature-tck[compose]'
```

```python
import pytest
from pytest_bdd import scenarios

from openfeature.contrib.tools.tck import (
    Capability,
    ComposeBackend,
    RunningBackend,
    TckConfig,
    feature_paths,
)


@pytest.fixture(scope="session")
def compose_backend():
    return ComposeBackend(
        compose_file="tests/tck/docker-compose.yaml",
        backend_ports=[8013],
    )


@pytest.fixture(scope="session")
def tck_config(tck_backend: RunningBackend):
    return TckConfig(
        name="my-provider",
        control=tck_backend.control,
        new_provider=lambda: MyProvider(
            host=tck_backend.endpoint.host,
            port=tck_backend.endpoint.port(8013),
        ),
        capabilities={Capability.OBJECT, Capability.VARIANTS},
    )


scenarios(*feature_paths())
```

That is the whole adoption. **There is no `conftest.py` to write and nothing to import for the
steps** — they arrive through this package's pytest plugin, registered via a `pytest11` entry point —
and the assets ship in the distribution, so **adopting needs no git submodule**. The runner is
**pytest-bdd**, which the flagd provider and testkit already use, so an adopting package gains no new
test framework, and one test is generated per scenario and per Scenario Outline row.

The suite owns the container stack and the provider lifecycle: starting Compose, discovering the
mapped host ports, building the HTTP control, registering the provider, awaiting events, resetting
the backend between scenarios, tearing down. **If you find yourself writing test infrastructure,
that is a defect here rather than something for you to work around.**

### A provider with no backend

An in-memory, environment-variable or file-based provider supplies a `BackendControl` of its own,
where flag operations are direct manipulations of the provider's state. No Compose file and no
container tooling: `testcontainers` is the optional `compose` extra, imported lazily.

```python
@pytest.fixture(scope="session")
def tck_config():
    control = InProcessControl()
    return TckConfig(
        name="my-provider",
        control=control,
        new_provider=control.new_provider,
        capabilities={Capability.OBJECT, Capability.VARIANTS},
    )
```

It is a narrow allowance — **a provider with an external backend must drive it over the HTTP control
API**, for which `HttpControl` is the client, built on `urllib.request` alone so the TCK gains no
HTTP dependency; `control_api_spec()` returns the document a backend under test implements. Both
controls shipped here state which path they took through a `backend_type` property typed
`BackendType` — `Literal["http", "in-process", "custom"]`. It is optional rather than a member of
`BackendControl`, because Python has no optional protocol member; read it with `backend_type_of()`,
which resolves an absent one to `"custom"` and never infers one from the concrete type. So a custom
control that says nothing reports the weakest honest claim instead of a normative path it may not
have taken. A backend-less one does not implement `ConnectionControl`, so `STALE` and
`UNAVAILABLE_INIT` go unclaimed and their scenarios skip.

## The options

### `TckConfig`

| field | required | default | meaning |
| --- | --- | --- | --- |
| `name` | yes | — | names the suite in test output and reports, and scopes its OpenFeature domain. Unique per configuration: modules sharing one `tck_config` are one suite, and two fixtures using the same name fail the run. A shared `tck_config` must return the same configuration to every module |
| `control` | yes | — | the `BackendControl` the scenarios drive the backend through |
| `new_provider` | yes | — | builds the provider under test, configured but uninitialised. Called **once per scenario**, because the mapped ports do not exist until the stack is up |
| `new_unavailable_provider` | no | `None` | builds a provider pointed at a closed port, for the initialisation-failure scenarios. Needed only if `capabilities` includes `UNAVAILABLE_INIT`; give it a short connection deadline. The suite does not wait for it at registration, so the scenario's `within` bound measures the failure; await the error event before evaluating |
| `capabilities` | no | none | the optional parts of the contract this provider claims; see [Claiming capabilities](#claiming-capabilities) |
| `include_tags` | no | `()` | adopter tags an **extension** scenario must carry to run. A filter: while it is set, an untagged extension scenario is skipped too |
| `exclude_tags` | no | `()` | adopter tags whose **extension** scenarios are skipped, naming the tag in the reason. Wins over `include_tags` |
| `known_deviations` | no | `()` | gaps the provider is known to have |
| `event_timeout` | no | `12.0` | seconds to wait for a provider event |
| `ready_timeout` | no | `30.0` | seconds to wait for `READY`, and the longest a direct `shutdown`/`initialize` is given before the wait is recorded as a failure. Also how long `the client should be in … state` waits for that state, and how long the end of a scenario waits for the replaced provider to shut down, warning if it does not |

`event_timeout` is the knob that matters: set it comfortably above your provider's worst-case
detection latency — a poller may need most of a poll interval — or the suite reports timeouts that
are really just impatience.

### `ComposeBackend`

| field | required | default | meaning |
| --- | --- | --- | --- |
| `compose_file` | yes | — | path to the Compose file, resolved relative to the package directory |
| `backend_ports` | yes | — | container-internal ports the **provider** connects to. The control port is exposed automatically and must not be listed here |
| `backend_service` | no | `"backend"` | the Compose service hosting both the control API and the backend |
| `control_port` | no | `8080` | container-internal port of the control API |
| `additional_ports` | no | `{}` | extra service to ports, for a stack with more than one service. Resolved through the endpoint by service name |
| `backend_configuration` | no | `"default"` | the configuration name passed to `POST /start` |
| `startup_timeout` | no | `60.0` | seconds to bring the stack up: `docker compose up --wait`, the declared ports and the control API together. Missing images are pulled, and `build:` sections built, first and outside this limit |

These names and defaults are fixed across all four languages' TCKs, so a provider shipped in two of
them writes one Compose file and two declarations against it.

`tck_backend` is a session-scoped fixture the plugin builds from your `compose_backend` fixture,
yielding `.control` — the `HttpControl`, already awaited ready, and one per stack, since it remembers
whether a disconnect left the backend down — and `.endpoint`, with `host`, `port(internal)` and
`port(internal, service=...)`. The host is one to connect to: a port published on `0.0.0.0` or `::`
is reported at the Docker host's address: `TC_HOST` if set, and `localhost` where testcontainers
cannot reach a daemon by itself, as with a `docker context`. Your Compose file must **not pin host ports**; declaring
`backend_ports` is what lets the harness say "the Compose file does not publish 8013" at startup
rather than three scenarios later. For a different fixture name or scope:

```python
@pytest.fixture(scope="session")
def tck_backend():
    yield from run_compose_backend(ComposeBackend(...))
```

## Claiming capabilities

Each scenario exercising an optional part of the contract carries a Gherkin tag, pytest-bdd turns it
into a marker, and a provider claims what it supports. **Nothing is claimed by default**, and there is
no helper that claims everything: write the list out. A scenario runs only if all its capabilities are
claimed; **the others are reported as skipped, not claimed, naming the capability — never as passed:**

```
SKIPPED not claimed: @stale. Claimed: @events @configuration-change @object
```

| Capability | Tag | Meaning |
| --- | --- | --- |
| `Capability.LIFECYCLE` | `@lifecycle` | reaches its backend during initialisation, observably |
| `Capability.EVENTS` | `@events` | emits lifecycle events at all |
| `Capability.STALE` | `@stale` | enters `STALE` and emits `PROVIDER_STALE` on backend loss |
| `Capability.CONFIGURATION_CHANGE` | `@configuration-change` | emits `PROVIDER_CONFIGURATION_CHANGED` on a configuration change |
| `Capability.OBJECT` | `@object` | supports structured flag values |
| `Capability.VARIANTS` | `@variants` | names the variant it resolved |
| `Capability.DISABLED_FLAGS` | `@disabled-flags` | resolves a disabled flag to the code default |
| `Capability.UNAVAILABLE_INIT` | `@unavailable` | errors rather than hangs against a dead backend |
| `Capability.NUMERIC_COERCION` | `@numeric-coercion` | coerces int/float only when lossless, else `TYPE_MISMATCH` |
| `Capability.STRING_TYPING` | `@string-typing` | reports `TYPE_MISMATCH` for a boolean or integer flag asked for as a string |
| `Capability.FULLY_TYPED_VALUES` | `@fully-typed-values` | records a native type for float and structured values too |
| `Capability.LARGE_INTEGERS` | `@large-integers` | resolves integers up to 2^53 − 1 exactly |
| `Capability.REINITIALIZATION` | `@reinitialization` | can be initialised again after `shutdown` |
| `Capability.TARGETING` | `@targeting` | resolves differently for a matching evaluation context |
| `Capability.STANDARD_REASONS` | `@standard-reasons` | uses the standard resolution reasons with their standard meanings |
| `Capability.CACHING` | `@caching` | reserved; **cannot be claimed** — no scenarios yet |

Untagged scenarios are the **basics**: they always run, whatever is claimed. Tags compose, so
`@reinitialization` needs the `@lifecycle` its feature carries, and `@fully-typed-values` needs
`@string-typing`. A claim no canonical scenario can test is refused before the run, naming what to add:
`@events` alone runs nothing, since its scenarios also need `@stale` or `@configuration-change`.
**Claim what the provider supports, all of it**, decided by running the suite rather than by reading the
provider's source; [Appendix F][appendix-f] has the rules, and the adoptions here cite them.

`TckConfig` also refuses, at construction, a **reserved** capability, which no scenario carries, and
one this language's SDK **cannot express**, whose scenarios are reported as not expressible in Python
rather than as not claimed. A scenario arriving with a reserved tag fails the run, and so does a
capability that no canonical scenario carries. So does a canonical scenario carrying a tag this table does not have: an unknown
tag gates nothing, so its scenarios stay mandatory for every adopter, and the suite would go on
demanding a behaviour the specification has just made optional.
`INEXPRESSIBLE_CAPABILITIES` is **empty in Python**, measured rather than assumed:
`int` is arbitrary-precision and the integer and float accessors reach separate provider methods, so
both tags can be claimed here.

### Known deviations

`known_deviations` records a defect, so a reader can tell it from a choice. An entry names either the
capability the defect keeps **unclaimed**, or the **basic** scenario it makes fail. It explains and
never changes a result: a failing basic scenario still fails the run.

```python
TckConfig(
    # ...
    known_deviations=(
        KnownDeviation.tracked(
            summary="what is wrong, for someone comparing providers",
            issue="https://github.com/open-feature/flagd/issues/1996",
            capability=Capability.NUMERIC_COERCION,  # left out of `capabilities`
        ),
        KnownDeviation.untracked(
            summary="what is wrong",
            scenario="Requesting the wrong type returns the code default",
        ),
    ),
)
```

Refused before the run: no summary, naming both or neither, a claimed, reserved or inexpressible
capability, and a scenario that is not a basic one. A basic scenario that passes although an entry
still names it gives a warning naming the entry to remove; the run does not fail for it.

## When a run passes

The rule is [Appendix F][appendix-f]'s. A run has three parts: the **basics**, the untagged canonical
scenarios, which always run; the **capability** scenarios, which run when all their capabilities are
claimed and are otherwise skipped as not claimed; and your **own tests**, the extension scenarios. It
gives two results, and the command fails when either does:

| Result | Fails when |
| --- | --- |
| **conformance** | a basic scenario, or one whose capabilities are all claimed, failed or did not run; or a claimed capability had no canonical scenario that ran |
| **own tests** | an extension scenario failed or has an undefined step, an extension file does not load or has no scenarios, or none of them ran and the capability gate skipped none |

Own tests of which none ran are never shown as passed. Where the capability gate skipped any of them,
they are shown as `NOT RUN` and listed, and do not fail the run. Where it skipped none — a filter or tag
selection, a skip marker, `xfail(run=False)` or a `pytest.skip` of your own left every one out, or `-x`
stopped the run first — they fail.

The results are printed for every suite, passing or not, with the backend control and the
capabilities claimed, not claimed — marking those with a `MUST` of the specification behind them — and
not expressible in Python:

```
tck [flagd-rpc]
  conformance: PASSED
  own tests: PASSED
  backend control: http
  claimed: @events @object @stale
  not claimed: @configuration-change, @disabled-flags, …, @lifecycle (a MUST behind it: …), …
  not expressible in Python: (none)
```

- **Only the capability gate may skip a canonical scenario.** `-k`, `-m`, `--deselect`, a skip marker
  of your own or a `pytest.skip` from a fixture each leave scenarios not run, and there is no switch
  that lets such a run pass: run one scenario to debug it, and read a red result. The check cannot see
  a module that is never collected: one that skips itself with `pytest.skip(allow_module_level=True)`,
  or one `collect_ignore` names.
- **A failure stays a failure.** A failing hook or teardown, an attempt a retry plugin repeated
  (`pytest-rerunfailures`, `pytest-retry`, `flaky`) and an `xfail` marker on a scenario that fails,
  one of yours included, all fail the run.
- **No result is not a pass.** A backend or `tck_config` that cannot be set up, scenarios that cannot
  be read, assets not checked against their pin or an interrupted run print `NO RESULT` and fail the
  command. A configuration that cannot be set up leaves its own suite without a result, not the
  others. A parametrised `tck_config` cannot be set up, so it gives `NO RESULT` too: write one fixture
  per configuration, each in a module of its own. A reserved or unknown tag, or a claimable capability that no scenario carries, stops the
  session at collection.

## Running it

**Keep the adoption suite out of the default build, give it a task of its own, and write down that
you did** — the reasoning is Appendix F's ["Running the suite in CI"][appendix-f]. The Python part is
these tasks, which CI reaches through `poe cov`:

```toml
[tool.poe.tasks]
test = { sequence = ["test-default", "test-tck-collect"], ignore_fail = "return_non_zero" }
test-cov = { sequence = ["test-cov-default", "test-tck-collect"], ignore_fail = "return_non_zero" }
test-default = "pytest tests --ignore=tests/tck"
test-cov-default = "coverage run -m pytest tests --ignore=tests/tck"
test-tck = "pytest tests/tck"
test-tck-collect = "pytest tests/tck --collect-only -q"
```

Put a comment above them saying why, so the exclusion cannot read as an oversight, and record the
current result where a reviewer will see it. Both adoptions here do exactly that.

In this repository CI also runs every provider's suite, outside the default build, as a job of its
own named `<provider> / tck`. A provider is picked up by having a `tests/tck` folder, and its job only
informs until an empty `.tck-blocking` file in the provider's folder makes it block. The job also
fails when no test of some module under `tests/tck` ran, which is what a module that is never
collected looks like. A CI job of your own has to check that for itself.

Two Python-specific notes on top of the appendix:

- **Docker is not what decides it here.** `tests/e2e` needs Docker too, has needed it for years, and
  still runs in the default build on `ubuntu-latest`. The exclusion rests entirely on the second
  reason, that a conformance suite's honest output is red.
- **`--ignore` does not import the suite, so nothing checks that it still would**, and `mypy` here is
  configured over `src` alone. Hence `test-tck-collect` in both default tasks: it imports every test
  module and resolves the feature files while starting no container, which is the appendix's "keep it
  compiling" in the form Python has available. It cannot pass vacuously — pytest exits 5 on a
  directory that collects nothing and 4 on a path that does not exist, so a suite that moved out from
  under the task fails it rather than skipping it. `ignore_fail = "return_non_zero"` is what keeps the
  check reachable: poe otherwise aborts the sequence at the first failing subtask, and a compile check
  that only runs while the rest of the build is green is not a check.

## Extending it

Provider behaviour the specification does not describe — flagd's `fractional` targeting, a vendor's
own rollout rule — belongs in the same run rather than a second harness. Create an `extensions`
directory beside the module that calls `scenarios()`, with step definitions in a `conftest.py`:

```
tests/tck/
├── conftest.py                    # your step definitions
├── test_my_provider.py            # the fixtures and the one call, unchanged
└── extensions/
    └── fractional.feature
```

The directory is `tests/tck` because that is what the tasks above exclude and what `poe test-tck`
runs; the module inside it needs no `conformance` or `tck` in its name, since the directory is what
selects the suite. Both adoptions in this repository are laid out that way.

```python
# conftest.py
from pytest_bdd import then

from openfeature.contrib.tools.tck import TckState


@then("the fractional rule splits the population")
def fractional_splits(tck_state: TckState) -> None: ...
```

**No registration, no option and no new argument.** pytest collects `conftest.py` and pytest-bdd
resolves steps through the fixture system, so the canonical vocabulary is in scope beside your own,
and `tck_state` is the per-scenario state those steps use — your scenario runs against the provider
the suite registered, in the same lifecycle and reset. `feature_paths()` already includes an
`extensions` directory when there is one, so the `scenarios()` call never changes.

### Selecting your own scenarios

Extensions that cover more than the provider does right now — two backend modes, a rule behind a
version you have not deployed — are selected by tag, from the configuration rather than by deleting
feature files:

```python
TckConfig(
    # ...
    include_tags=("@rpc",),  # run only extension scenarios tagged for this mode
    exclude_tags=("@fractional-v2",),  # never run these ones
)
```

```
SKIPPED scenario carries @fractional-v2, which this adoption excludes. Excluded: @fractional-v2
SKIPPED scenario carries none of the tags this adoption includes. Included: @rpc
```

Four rules, the same as [Java's][java-tck]:

- `include_tags` is a **filter, not a hint**: while it is non-empty, an extension scenario carrying
  none of those tags is skipped — **including one carrying no tags at all**. A scenario you forgot to
  tag is then skipped in every mode's run and says so, rather than running in all of them.
- **`exclude_tags` wins**, so a scenario carrying both an included and an excluded tag is skipped.
- **Canonical scenarios are exempt.** The specification's scenarios are not yours to select.
- **A capability tag is refused** in either option, at construction: `capabilities` is what gates a
  capability, and its skip carries the declaration that produced it. The same check refuses a tag that
  is not a Gherkin tag (`"rpc"`, `" @rpc"`), and one named in both options.

Both run through the same gate and the same `pytest.skip` the capability gate uses, so the skip is
reported with its reason and nothing about it can read as a pass. Selection is decided **before the
capability declaration**, as in Go and Java: a scenario you deselected is not a capability your
provider withheld, and a report saying so would describe a question the suite never put. A runner-level `-m` or `--tags`
filter cannot express this: it narrows the whole run, canonical scenarios included, and `not @slow`
leaves an untagged scenario running where `include_tags` must skip it.

### Naming a backend configuration

An extension scenario that needs other flags than the canonical set can ask the backend to serve one
of its own named configurations:

```gherkin
Given a stable provider with "metadata" configuration
```

One step rather than two, because the ordering is the whole difficulty: the backend has to be serving
that configuration **before** the provider connects, and a separate `Given` could be written after
`a stable provider` and watch the provider connect to the wrong flags. The name is the backend's own —
the control API takes `config` as a free string defaulting to `default` — so only a control that can
serve more than one answers it; `InProcessControl` has a single in-process flag set and reports the
missing operation instead. The scenario after yours is taken back to the suite's own configuration,
because `POST /reset` restores flag state and says nothing about what is being served.

**Your steps cannot replace ours.** pytest-bdd takes the matching definition closest to the test, so
a step in your `conftest.py` with the wording of a canonical one would take its place. A canonical
scenario that resolves a step to anything but the TCK's own definition fails.

**A file of yours that does not parse does not stop ours.** `feature_paths()` leaves out an
extension file that does not parse or has no scenarios, so the canonical scenarios still run, and the
suite's own tests fail, naming the file. It checks no more than that: a Python error in your step
definitions stops the run as any broken test module does.

**Give each scenario in a file a name of its own.** Of two with the same name, pytest-bdd runs only
the last, and nothing reports the other.

**Your scenarios cannot stand in for ours.** A scenario is canonical only if its file is one of the
packaged ones, and a file in your `extensions` folder is identified as `extensions/…`. pytest-bdd names
a feature file by its parent directory joined to its own name, which would give
`extensions/gherkin/errors.feature` the canonical file's uri, so the suite derives the uri from where
the file is instead.

## Python-specific notes

**It requires `openfeature-sdk` 0.11.0 or later.** Earlier releases accept a boolean for an Integer
request, because `bool` subclasses `int`
([python-sdk#619](https://github.com/open-feature/python-sdk/issues/619)), so `boolean-flag` requested
as an Integer would fail there whatever your provider does. Your provider's own published minimum is
not affected: the requirement reaches the environment the suite runs in.

**Three steps reach the provider directly rather than through a client**, because going through the
SDK would test the registry's bookkeeping as much as the provider: the shutdown and re-initialise
steps call the registered instance's own `shutdown()` and `initialize()`, and the metadata step asks
it for `get_metadata()`. The registry is not told, so the SDK shuts the provider down once more when
the scenario ends — requirement 2.5.3 makes that harmless — and a direct call outlasting
`ready_timeout` fails its scenario rather than hanging the session.

**Every scenario's provider is replaced by a no-op when the scenario ends**, which shuts it down
before the next one prepares the backend. `new_provider` should build a fresh instance each time.

**What the SDK's `InMemoryProvider` lacks** is why the self-tests claim less than they otherwise
would: it never reads `InMemoryFlag.state`
([python-sdk#627](https://github.com/open-feature/python-sdk/issues/627)), and hands each variant back
untouched, so it does not attempt numeric coercion at all — a permitted choice rather than a defect,
and the reason `@numeric-coercion` is simply not claimed there.

## Conformance reports

Set `TCK_REPORT_DIR` and each suite writes two files: `<dir>/<name>.json`, an envelope conforming to
the [report schema][report-schema], and `<dir>/<name>.ndjson`, the results it points at, as a
[Cucumber Messages][messages] stream. The envelope says what was tested, what the provider claims,
whether conformance passed and which defects it knows of; per-scenario outcomes are in the stream.

```console
$ TCK_REPORT_DIR=./reports pytest tests/tck
tck [flagd-rpc]: report written to reports/flagd-rpc.json with results in flagd-rpc.ndjson (…)
```

- **Only the canonical scenarios count for `conformance`.** Your own tests are not part of the
  result, so the command can fail because of them while the report says that conformance passed.
- **A partial run or one with no result writes no report**, and removes the one an earlier run left at
  the same place. So does a run under `pytest-xdist`, which fails: run the suite without `-n`.
- **An outdated known deviation**, whose basic scenario passes, is left out.

## Contributing

The Gherkin, the canonical flag set and the control-API document are **not owned by this
repository** — they are the artifacts in [open-feature/spec][spec], copied into the wheel and the
sdist at build time. So adopting needs no submodule and contributing does:

```bash
git submodule update --init tools/openfeature-tck/spec
poe test   # syncs the assets first; 499 passed, 77 skipped, no Docker
```

The copies under `src/` are gitignored, generated and carry a `DO-NOT-EDIT.txt`: a change goes to
[open-feature/spec][spec] first, then the submodule pin moves here, and that pin is the only record
of the revision this package targets. **The checkout is part of the sync, not something you
remember** — a rebase moves the gitlink and not the submodule's working tree, which is how an
adoption suite in another language ran a whole pass against the previous pin's feature files and
reported numbers identical to the run before it. So the sync checks the submodule out at the pinned
revision before copying and `poe test` depends on it: **the suite cannot run without a fresh sync,
and a sync cannot succeed against any revision but the pinned one.**
`OPENFEATURE_TCK_SPEC_UNPINNED=1` copies from the working tree anyway, while drafting a change to the
assets. Runs on those copies give no result until a sync without the variable replaces them.

**A check that cannot run fails rather than skipping**, which is [Appendix F][appendix-f]'s
run-integrity rule: the environments where the pin is unreadable are the ones where a rebase leaves
the assets stale. In a checkout whose pin cannot be read, the sync copies nothing and fails. A
worktree whose `.git` names a path outside the running process's filesystem namespace, such as a
Windows worktree driven from WSL, is still read, by naming the superproject that git could not find.
What remains exempt is an unpacked sdist, which has no submodule, no pin and nothing that could have
drifted from one.

[report-schema]: https://github.com/open-feature/spec/blob/main/specification/assets/provider-tck/report/conformance-report.schema.json
[messages]: https://github.com/cucumber/messages
[appendix-f]: https://github.com/open-feature/spec/blob/main/specification/appendix-f-provider-conformance.md
[java-tck]: https://github.com/open-feature/java-sdk-contrib/tree/main/tools/tck
[spec]: https://github.com/open-feature/spec
[tracking]: https://github.com/open-feature/spec/issues/417
