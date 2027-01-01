# flagd Provider for OpenFeature

This provider is designed to use flagd's [evaluation protocol](https://github.com/open-feature/schemas/blob/main/protobuf/schema/v1/schema.proto), or locally evaluate flags defined in a flagd [flag definition](https://github.com/open-feature/schemas/blob/main/json/flagd-definitions.json) via the OpenFeature Python SDK.

## Installation

```
pip install openfeature-provider-flagd
```

## Configuration and Usage

The flagd provider can operate in two modes: [RPC](#remote-resolver-rpc) (evaluation takes place in flagd, via gRPC calls) or [in-process](#in-process-resolver) (evaluation takes place in-process, with the provider getting a ruleset from a compliant sync-source).

### Remote resolver (RPC)

This is the default mode of operation of the provider.
In this mode, `FlagdProvider` communicates with [flagd](https://github.com/open-feature/flagd) via the gRPC protocol.
Flag evaluations take place remotely at the connected flagd instance.

Instantiate a new FlagdProvider instance and configure the OpenFeature SDK to use it:

```python
from openfeature import api
from openfeature.contrib.provider.flagd import FlagdProvider

api.set_provider(FlagdProvider())
```

### In-process resolver

This mode performs flag evaluations locally (in-process). Flag configurations for evaluation are obtained via gRPC protocol using [sync protobuf schema](https://buf.build/open-feature/flagd/file/main:sync/v1/sync_service.proto) service definition.

Consider the following example to create a `FlagdProvider` with in-process evaluations,

```python
from openfeature import api
from openfeature.contrib.provider.flagd import FlagdProvider
from openfeature.contrib.provider.flagd.config import ResolverType

api.set_provider(
    FlagdProvider(
        resolver_type=ResolverType.IN_PROCESS,
    )
)
```

In the above example, in-process handlers attempt to connect to a sync service on address `localhost:8013` to obtain [flag definitions](https://github.com/open-feature/schemas/blob/main/json/flags.json).

<!--
#### Sync-metadata

To support the injection of contextual data configured in flagd for in-process evaluation, the provider exposes a `getSyncMetadata` accessor which provides the most recent value returned by the [GetMetadata RPC](https://buf.build/open-feature/flagd/docs/main:flagd.sync.v1#flagd.sync.v1.FlagSyncService.GetMetadata).
The value is updated with every (re)connection to the sync implementation.
This can be used to enrich evaluations with such data.
If the `in-process` mode is not used, and before the provider is ready, the `getSyncMetadata` returns an empty map.
-->
### File mode

In-process resolvers can also work in an offline mode.
To enable this mode, you should provide a valid flag configuration file with the option `offlineFlagSourcePath`.

```python
from openfeature import api
from openfeature.contrib.provider.flagd import FlagdProvider
from openfeature.contrib.provider.flagd.config import ResolverType

api.set_provider(
    FlagdProvider(
        resolver_type=ResolverType.FILE,
        offline_flag_source_path="my-flag.json",
    )
)
```

Provider will attempt to detect file changes using polling.
Polling happens at 5 second intervals and this is currently unconfigurable.
This mode is useful for local development, tests and offline applications.

### Configuration options

The default options can be defined in the FlagdProvider constructor.

| Option name              | Environment variable name      | Type & Values              | Default                       | Compatible resolver |
|--------------------------|--------------------------------|----------------------------|-------------------------------|---------------------|
| resolver_type            | FLAGD_RESOLVER                 | enum - `rpc`, `in-process` | rpc                           |                     |
| host                     | FLAGD_HOST                     | str                        | localhost                     | rpc & in-process    |
| port                     | FLAGD_SYNC_PORT (in-process), FLAGD_PORT (rpc or fallback) | int                        | 8013 (rpc), 8015 (in-process) | rpc & in-process    |
| tls                      | FLAGD_TLS                      | bool                       | false                         | rpc & in-process    |
| cert_path                | FLAGD_SERVER_CERT_PATH         | String                     | null                          | rpc & in-process    |
| deadline                 | FLAGD_DEADLINE_MS              | int                        | 500                           | rpc & in-process    |
| stream_deadline_ms       | FLAGD_STREAM_DEADLINE_MS       | int                        | 600000                        | rpc & in-process    |
| keep_alive_time          | FLAGD_KEEP_ALIVE_TIME_MS       | int                        | 0                             | rpc & in-process    |
| selector                 | FLAGD_SOURCE_SELECTOR          | str                        | null                          | in-process          |
| cache_type               | FLAGD_CACHE                    | enum - `lru`, `disabled`   | lru                           | rpc                 |
| max_cache_size           | FLAGD_MAX_CACHE_SIZE           | int                        | 1000                          | rpc                 |
| retry_backoff_ms         | FLAGD_RETRY_BACKOFF_MS         | int                        | 1000                          | rpc                 |
| offline_flag_source_path | FLAGD_OFFLINE_FLAG_SOURCE_PATH | str                        | null                          | in-process          |
| channel_credentials      | -                              | `grpc.ChannelCredentials`  | null                          | rpc & in-process    |

> [!NOTE]
> The `selector` configuration is only used in **in-process** mode for filtering flag configurations. See [Selector Handling](#selector-handling-in-process-mode-only) for migration guidance.

<!-- not implemented
| target_uri               | FLAGD_TARGET_URI               | alternative to host/port, supporting custom name resolution | string    | null                | rpc & in-process |
| socket_path              | FLAGD_SOCKET_PATH              | alternative to host port, unix socket                       | String    | null                | rpc & in-process |
| context_enricher         | -                              | sync-metadata to evaluation context mapping function        | function  | identity function   | in-process       |
| offline_pollIntervalMs   | FLAGD_OFFLINE_POLL_MS          | poll interval for reading offlineFlagSourcePath             | int       | 5000                | in-process       |
 -->

> [!NOTE]
> Some configurations are only applicable for RPC resolver.

### Custom channel credentials

Pass custom `grpc.ChannelCredentials` to `channel_credentials` to control the TLS setup. The provider uses these credentials in both resolver modes. They take precedence over `tls` and `cert_path`, and the provider creates a secure channel even when `tls` is `False`.

To trust a private server certificate authority (CA), supply only the root certificates:

```python
import grpc

from openfeature.contrib.provider.flagd import FlagdProvider

with open("ca.pem", "rb") as ca_file:
    credentials = grpc.ssl_channel_credentials(root_certificates=ca_file.read())

provider = FlagdProvider(channel_credentials=credentials)
```

When flagd requires mutual TLS (mTLS), also supply the client key and certificate:

```python
import grpc

from openfeature.contrib.provider.flagd import FlagdProvider

with (
    open("ca.pem", "rb") as ca_file,
    open("client-key.pem", "rb") as key_file,
    open("client-cert.pem", "rb") as cert_file,
):
    credentials = grpc.ssl_channel_credentials(
        root_certificates=ca_file.read(),
        private_key=key_file.read(),
        certificate_chain=cert_file.read(),
    )

provider = FlagdProvider(channel_credentials=credentials)
```

### Selector Handling (In-Process Mode Only)

> [!IMPORTANT]
> This section only applies to **in-process** resolver mode. RPC mode is not affected by selector handling changes.

#### Current Implementation

As of this SDK version, the `selector` parameter is passed via **both** gRPC metadata headers (`flagd-selector`) and the request body when using in-process mode. This dual approach ensures maximum compatibility with all flagd versions.

**Configuration Example:**
```python
from openfeature import api
from openfeature.contrib.provider.flagd import FlagdProvider
from openfeature.contrib.provider.flagd.config import ResolverType

api.set_provider(
    FlagdProvider(
        resolver_type=ResolverType.IN_PROCESS,
        selector="my-flag-source",  # Passed via both header and request body
    )
)
```

The selector is automatically passed via:
- **gRPC metadata header** (`flagd-selector`) - For flagd v0.11.0+ selector normalization
- **Request body** - For backward compatibility with older flagd versions

#### Backward Compatibility

This dual transmission approach ensures the Python SDK works seamlessly with all flagd service versions:
- **Older flagd versions** read the selector from the request body
- **Newer flagd versions (v0.11.0+)** prefer the selector from the gRPC metadata header
- Both approaches are supported simultaneously for maximum compatibility

**Related Resources:**
- Upstream issue: [open-feature/flagd#1814](https://github.com/open-feature/flagd/issues/1814)
- Selector normalization affects in-process evaluations that filter flag configurations by source

<!--
### Unix socket support
Unix socket communication with flagd is facilitated by usaging of the linux-native `epoll` library on `linux-x86_64`
only (ARM support is pending the release of `netty-transport-native-epoll` v5).
Unix sockets are not supported on other platforms or architectures.
-->

### Reconnection

Reconnection is supported by the underlying gRPC connections.
If the connection to flagd is lost, it will reconnect automatically.
A failure to connect will result in an [error event](https://openfeature.dev/docs/reference/concepts/events#provider_error) from the provider, though it will attempt to reconnect indefinitely.

### Deadlines

Deadlines are used to define how long the provider waits to complete initialization or flag evaluations.
They behave differently based on the resolver type.

#### Deadlines with Remote resolver (RPC)

If the remote evaluation call is not completed within this deadline, the gRPC call is terminated with the error `DEADLINE_EXCEEDED`
and the evaluation will default.

### TLS

TLS is available in situations where flagd is running on another host.


You may optionally supply an X.509 certificate in PEM format. Otherwise, the default certificate store will be used.

```python
from openfeature import api
from openfeature.contrib.provider.flagd import FlagdProvider

api.set_provider(
    FlagdProvider(
        tls=True,  # use TLS
        cert_path="etc/cert/ca.crt",  # PEM cert
    )
)
```

## Provider conformance suite

This provider runs the [OpenFeature Provider Conformance Suite][tck] against a flagd-testbed stack,
once per resolver -- RPC, in-process and file -- in `tests/tck`. Each run adds flagd-testbed's own scenarios, `tck-extensions/` in
the `openfeature/test-harness` submodule, to the canonical ones; `tests/tck/steps.py` defines the
flagd steps they use. The stack is the testbed's `docker-compose.yaml`, so the image follows the
submodule pin.

`config.feature` is not part of that run: it needs no backend, and `tests/test_config_feature.py`
runs it in the default build.

**It is outside the default build.** CI runs it as a job of its own, `flagd / tck`, which informs: a
failure shows on the pull request and does not block the merge.

```
poe test-tck        # all three resolvers, needs Docker
poe test            # everything else, the default build
```

The exclusion lives in `pyproject.toml`: `--ignore=tests/tck` on the two tasks the build job reaches,
with the reason in a comment above them. Why a conformance suite is not a required gate is
[Appendix F, "Running the suite in CI"][appendix-f], and is not restated here.

The current result, against flagd-testbed v4.0.0-beta.5:

```
tck [flagd-rpc]         conformance: PASSED   own tests: FAILED
tck [flagd-in-process]  conformance: PASSED   own tests: FAILED
tck [flagd-file]        conformance: PASSED   own tests: FAILED
```

So the command fails. The own tests are flagd-testbed's extensions, and the 21 that fail are:

| Resolver | Failing | Why |
| --- | --- | --- |
| RPC | 16 scenarios about metadata set by targeting rules | the RPC resolver returns no flag metadata |
| in-process, file | 2 rows each of "a non-finite computed number in metadata" | `python-json-logic` raises on a division by zero |
| file | "flag set metadata change reports a flag that inherits the changed key" | `openfeature-flagd-core` compares the flags and leaves out the flag set's `metadata` |

Claims and known deviations are in `tests/tck/test_rpc.py`, `tests/tck/test_in_process.py` and
`tests/tck/test_file.py`. In file mode the testbed writes the flag file into a mounted directory, so
the control API drives it like the others. It does not claim `@stale` or `@unavailable`, having no
connection, and skips the scenarios that need one. No resolver claims `@reinitialization`: after
shutdown and initialize RPC fails every evaluation and in-process answers from the flags it kept in
memory, and while file mode does work again, whether a flagd provider should be initialized again is
open in [flagd#2048](https://github.com/open-feature/flagd/issues/2048). No resolver runs the `@targetURI` scenarios, since the provider has no such option, or the superseded
`@fractional-v2` ones. A run leaves python-sdk-contrib#419's thread warning behind in-process.

**The default build still collects the suite** — `poe test` and `poe test-cov` end in
`pytest tests/tck --collect-only`, which imports every module and starts no container.

[tck]: ../../tools/openfeature-tck/README.md
[appendix-f]: https://github.com/open-feature/spec/blob/main/specification/appendix-f-provider-conformance.md

## License

Apache 2.0 - See [LICENSE](./LICENSE) for more information.
