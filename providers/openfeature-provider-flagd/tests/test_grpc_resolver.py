import unittest
from contextlib import suppress
from unittest.mock import MagicMock, Mock, patch

import grpc
import pytest
from grpc import Channel

from openfeature.contrib.provider.flagd.config import CacheType, Config
from openfeature.contrib.provider.flagd.flag_type import FlagType
from openfeature.contrib.provider.flagd.resolvers.grpc import (
    FLAGD_SELECTOR_HEADER,
    GrpcResolver,
)
from openfeature.flag_evaluation import Reason
from openfeature.schemas.protobuf.flagd.evaluation.v2 import evaluation_pb2


class FakeRpcError(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.UNAVAILABLE

    def details(self):
        return "stream unavailable"


def _make_resolver(selector):
    config = Config(host="localhost", port=8013, tls=False)
    config.selector = selector
    resolver = GrpcResolver(
        config=config,
        emit_provider_ready=Mock(),
        emit_provider_error=Mock(),
        emit_provider_stale=Mock(),
        emit_provider_configuration_changed=Mock(),
    )
    return resolver


def test_unary_call_includes_selector_metadata_when_configured():
    resolver = _make_resolver("test-selector")
    mock_stub = MagicMock()
    mock_stub.ResolveBoolean = Mock(
        return_value=evaluation_pb2.ResolveBooleanResponse(value=True, reason="STATIC")
    )
    resolver.stub = mock_stub

    resolver._resolve("flag", FlagType.BOOLEAN, False, None)

    kwargs = mock_stub.ResolveBoolean.call_args.kwargs
    assert kwargs.get("metadata") == ((FLAGD_SELECTOR_HEADER, "test-selector"),)


def test_unary_call_omits_metadata_when_no_selector():
    resolver = _make_resolver(None)
    mock_stub = MagicMock()
    mock_stub.ResolveBoolean = Mock(
        return_value=evaluation_pb2.ResolveBooleanResponse(value=True, reason="STATIC")
    )
    resolver.stub = mock_stub

    resolver._resolve("flag", FlagType.BOOLEAN, False, None)

    kwargs = mock_stub.ResolveBoolean.call_args.kwargs
    assert "metadata" not in kwargs


@pytest.mark.parametrize("reason", ["DEFAULT", "DISABLED", "OFF_BY_POLICY"])
def test_resolve_without_variant_uses_default_value(reason):
    # no variant means no value (code default); reasons only affect telemetry and side effects such as caching
    resolver = _make_resolver(None)
    mock_stub = MagicMock()
    mock_stub.ResolveString = Mock(
        return_value=evaluation_pb2.ResolveStringResponse(reason=reason)
    )
    resolver.stub = mock_stub

    result = resolver._resolve("flag", FlagType.STRING, "fallback", None)

    assert result.value == "fallback"
    assert result.variant is None
    assert result.reason == reason


def test_resolve_with_variant_and_disabled_reason_uses_value():
    # a reason does not change the outcome, so a variant's value is used
    resolver = _make_resolver(None)
    mock_stub = MagicMock()
    mock_stub.ResolveString = Mock(
        return_value=evaluation_pb2.ResolveStringResponse(
            value="on-value", variant="on", reason="DISABLED"
        )
    )
    resolver.stub = mock_stub

    result = resolver._resolve("flag", FlagType.STRING, "fallback", None)

    assert result.value == "on-value"
    assert result.variant == "on"
    assert result.reason == "DISABLED"


def test_event_stream_includes_selector_metadata_when_configured():
    resolver = _make_resolver("test-selector")
    mock_stub = MagicMock()
    mock_stub.EventStream = Mock(side_effect=Exception("break loop"))
    resolver.stub = mock_stub
    resolver.active = True

    with suppress(Exception):
        resolver.listen()

    kwargs = mock_stub.EventStream.call_args.kwargs
    assert kwargs.get("metadata") == ((FLAGD_SELECTOR_HEADER, "test-selector"),)


def test_event_stream_omits_metadata_when_no_selector():
    resolver = _make_resolver(None)
    mock_stub = MagicMock()
    mock_stub.EventStream = Mock(side_effect=Exception("break loop"))
    resolver.stub = mock_stub
    resolver.active = True

    with suppress(Exception):
        resolver.listen()

    kwargs = mock_stub.EventStream.call_args.kwargs
    assert "metadata" not in kwargs


class TestGrpcResolver(unittest.TestCase):
    def setUp(self):
        config = Config(
            cache=CacheType.DISABLED,
            deadline_ms=100,
            retry_backoff_ms=1000,
            retry_backoff_max_ms=5000,
            stream_deadline_ms=1000,
        )
        channel = Mock(spec=Channel)

        with patch(
            "openfeature.contrib.provider.flagd.resolvers.grpc.GrpcResolver._generate_channel",
            return_value=channel,
        ):
            self.grpc_resolver = GrpcResolver(
                config=config,
                emit_provider_ready=Mock(),
                emit_provider_error=Mock(),
                emit_provider_stale=Mock(),
                emit_provider_configuration_changed=Mock(),
            )

        self.grpc_resolver.stub = MagicMock()
        self.grpc_resolver.active = True

    def test_uses_max_retry_backoff_for_application_level_reconnect_delay(self):
        self.assertEqual(self.grpc_resolver.retry_backoff_max_seconds, 5)

    def test_listen_backs_off_after_rpc_stream_error(self):
        self.grpc_resolver.stub.EventStream = Mock(side_effect=FakeRpcError())

        with patch.object(
            self.grpc_resolver,
            "_wait_before_reconnect",
            side_effect=lambda: setattr(self.grpc_resolver, "active", False),
        ) as wait_before_reconnect:
            self.grpc_resolver.listen()

        wait_before_reconnect.assert_called_once()

    def test_listen_backs_off_after_stream_completion(self):
        self.grpc_resolver.stub.EventStream = Mock(return_value=iter([]))

        with patch.object(
            self.grpc_resolver,
            "_wait_before_reconnect",
            side_effect=lambda: setattr(self.grpc_resolver, "active", False),
        ) as wait_before_reconnect:
            self.grpc_resolver.listen()

        wait_before_reconnect.assert_called_once()


_RESPONSES = [
    (FlagType.BOOLEAN, "ResolveBoolean", True, False),
    (FlagType.STRING, "ResolveString", "on", "off"),
    (FlagType.INTEGER, "ResolveInt", 2, 1),
    (FlagType.FLOAT, "ResolveFloat", 0.2, 0.1),
    (FlagType.OBJECT, "ResolveObject", {"a": "b"}, {}),
]


def _resolver_answering(rpc, value=None, metadata=None, reason="STATIC"):
    """A resolver whose stub answers ``rpc`` with a real response message."""
    response = getattr(evaluation_pb2, f"{rpc}Response")(reason=reason, variant="v")
    if value is not None:
        if rpc == "ResolveObject":
            response.value.update(value)
        else:
            response.value = value
    if metadata is not None:
        response.metadata.update(metadata)
    resolver = _make_resolver(None)
    resolver.stub = MagicMock()
    getattr(resolver.stub, rpc).return_value = response
    return resolver


@pytest.mark.parametrize(("flag_type", "rpc", "value", "default"), _RESPONSES)
def test_resolve_returns_flag_metadata(flag_type, rpc, value, default):
    resolver = _resolver_answering(rpc, value, {"team": "a", "beta": True})

    result = resolver._resolve("flag", flag_type, default, None)

    assert result.value == value
    assert result.flag_metadata == {"team": "a", "beta": True}


def test_cached_result_keeps_flag_metadata():
    resolver = _resolver_answering("ResolveBoolean", True, {"team": "a"})

    resolver._resolve("flag", FlagType.BOOLEAN, False, None)
    cached = resolver._resolve("flag", FlagType.BOOLEAN, False, None)

    assert cached.reason == Reason.CACHED
    assert cached.flag_metadata == {"team": "a"}
    assert resolver.stub.ResolveBoolean.call_count == 1


@pytest.mark.parametrize("metadata", [None, {}], ids=["missing", "empty"])
def test_resolve_without_metadata_returns_empty_metadata(metadata):
    resolver = _resolver_answering("ResolveBoolean", True, metadata)

    result = resolver._resolve("flag", FlagType.BOOLEAN, False, None)

    assert result.flag_metadata == {}


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        (10, 10),
        (10.0, 10),
        (-3, -3),
        (0, 0),
        (1000.0, 1000),
        (2**53, 2**53),
        (1.5, 1.5),
        (1e21, 1e21),
        (1e300, 1e300),
        (True, True),
        ("10", "10"),
    ],
)
def test_metadata_number_types_match_in_process(sent, expected):
    resolver = _resolver_answering("ResolveBoolean", True, {"key": sent})

    result = resolver._resolve("flag", FlagType.BOOLEAN, False, None)

    value = result.flag_metadata["key"]
    assert value == expected
    assert type(value) is type(expected)


def test_metadata_entries_that_are_not_flag_metadata_are_dropped():
    resolver = _resolver_answering(
        "ResolveBoolean", True, {"nested": {"a": 1}, "list": [1], "null": None, "a": 1}
    )

    result = resolver._resolve("flag", FlagType.BOOLEAN, False, None)

    assert result.flag_metadata == {"a": 1}


if __name__ == "__main__":
    unittest.main()
