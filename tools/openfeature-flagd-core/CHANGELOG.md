# Changelog

## [2.1.0](https://github.com/open-feature/python-sdk-contrib/compare/openfeature-flagd-core/v2.0.0...openfeature-flagd-core/v2.1.0) (2026-12-24)


### `resolve` targeting operator

This release adds support for `resolve`, a terminal targeting operator: wherever a rule would return a variant name, it can return `resolve` instead, ending evaluation with that variant plus a custom reason and metadata ([ADR](https://github.com/open-feature/flagd/blob/main/docs/architecture-decisions/targeting-variant-metadata.md)).

Currently every rule-driven result reports `TARGETING_MATCH`, so consumers can't tell which branch of a rule fired, or why. With `resolve`, each branch can say so, e.g. reason `BETA_TESTER` with `details: "internal beta list"`.

> [!IMPORTANT]
> Upgrade flagd and all in-process providers before using `resolve` in flag configurations. Older versions don't support it, and fail to evaluate flags that use it.

See [flagd/#2090](https://github.com/open-feature/flagd/issues/2090) for the supported versions.

### 🐛 Bug Fixes

* **flagd-core:** reject boolean values for float flags ([#473](https://github.com/open-feature/python-sdk-contrib/issues/473)) ([68e0b0b](https://github.com/open-feature/python-sdk-contrib/commit/68e0b0b82ab2a8822c8b9ee43831d44b2e4001d2))


### ✨ New Features

* **flagd-core:** add resolve operator ([#486](https://github.com/open-feature/python-sdk-contrib/issues/486)) ([dbdfbb9](https://github.com/open-feature/python-sdk-contrib/commit/dbdfbb9b9d96e94778c72ec36d99c8545a29bb53))
* **flagd-core:** validate flag configs against the flagd JSON schema ([#471](https://github.com/open-feature/python-sdk-contrib/issues/471)) ([499a16e](https://github.com/open-feature/python-sdk-contrib/commit/499a16e62fcca20cc05fb7237de4684b8320b0e9))

## [2.0.0](https://github.com/open-feature/python-sdk-contrib/compare/openfeature-flagd-core/v1.0.0...openfeature-flagd-core/v2.0.0) (2026-10-15)


### ⚠ BREAKING CHANGES

* bucket on any context type; (fractional re-assignment) ([#415](https://github.com/open-feature/python-sdk-contrib/issues/415))

### ✨ New Features

* bucket on any context type; (fractional re-assignment) ([#415](https://github.com/open-feature/python-sdk-contrib/issues/415)) ([e4681b0](https://github.com/open-feature/python-sdk-contrib/commit/e4681b04effebe20d03c180243660bda22b46f63))

## [1.0.0](https://github.com/open-feature/python-sdk-contrib/compare/openfeature-flagd-core/v0.1.0...openfeature-flagd-core/v1.0.0) (2026-04-30)


### 🐛 Bug Fixes

* various custom operator conformance fixes ([#386](https://github.com/open-feature/python-sdk-contrib/issues/386)) ([c119a77](https://github.com/open-feature/python-sdk-contrib/commit/c119a774736dd4d48a4dc82d158aafc17cc3936f))


### ✨ New Features

* **flagd:** extract evaluator into api, core, and testkit packages ([#377](https://github.com/open-feature/python-sdk-contrib/issues/377)) ([1995534](https://github.com/open-feature/python-sdk-contrib/commit/1995534c2545b8c65d2944e3e52ce19a552b4815))

## Changelog
