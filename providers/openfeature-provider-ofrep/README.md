# OFREP Provider for OpenFeature

This provider is designed to use the [OpenFeature Remote Evaluation Protocol (OFREP)](https://openfeature.dev/specification/appendix-c).

## Installation

```
pip install openfeature-provider-ofrep
```

## Configuration and Usage

Instantiate a new OFREPProvider instance and configure the OpenFeature SDK to use it:

```python
from openfeature import api
from openfeature.contrib.provider.ofrep import OFREPProvider

api.set_provider(OFREPProvider())
```

### Configuration options

<!-- TODO: add configuration options -->

## Provider conformance suite

This provider runs the [OpenFeature Provider Conformance Suite][tck] against a flagd-testbed stack
serving OFREP, in `tests/tck`. The suite owns the container stack: `tests/tck/conftest.py` declares
a Compose file and the port the provider connects to, and nothing else.

**It is excluded from the default build, and a maintainer runs it by hand before merging a change to
it.**

```
poe test-tck        # needs Docker
poe test            # everything else, which is what CI runs
```

The exclusion lives in `pyproject.toml`: `--ignore=tests/tck` on the two tasks `build.yml` reaches,
with the reason in a comment above them. Why a conformance suite is not a required gate is
[Appendix F, "Running the suite in CI"][appendix-f], and is not restated here.

The current result, against the image `tests/tck/docker-compose.yaml` names:

```
tck [ofrep]
  conformance: PASSED
  own tests: none
```

49 scenarios pass and 16 are skipped as not claimed. `tests/tck/test_ofrep.py` says why each
capability is not claimed, and records one defect as a known deviation: `@disabled-flags`,
[python-sdk-contrib#418](https://github.com/open-feature/python-sdk-contrib/issues/418).

**The default build still collects the suite** — `poe test` and `poe test-cov` end in
`pytest tests/tck --collect-only`, which imports every module and starts no container.

**A red run may be the backend's.** flagd-testbed 3.x can return from `POST /start` before it serves
the reseeded flags, and a stateless provider has no initialisation to hide that window behind, so a
run can report `FLAG_NOT_FOUND` for flags the configuration defines. The suite deliberately does not
wait it out; repeat a red run before blaming the provider.

[tck]: ../../tools/openfeature-tck/README.md
[appendix-f]: https://github.com/open-feature/spec/blob/main/specification/appendix-f-provider-conformance.md

## License

Apache 2.0 - See [LICENSE](./LICENSE) for more information.
