import json
import threading
import time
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
from openfeature.exception import ErrorCode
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

    def test_channel_retry_policy_uses_four_max_attempts(self):
        config = Config(host="localhost", port=8013, tls=False)
        with patch("grpc.insecure_channel", return_value=Mock(spec=Channel)) as ch:
            GrpcResolver(
                config=config,
                emit_provider_ready=Mock(),
                emit_provider_error=Mock(),
                emit_provider_stale=Mock(),
                emit_provider_configuration_changed=Mock(),
            )
        options = dict(ch.call_args.kwargs["options"])
        service_config = json.loads(options["grpc.service_config"])
        self.assertEqual(
            service_config["methodConfig"][0]["retryPolicy"]["maxAttempts"], 4
        )

    def test_stream_error_emits_stale_and_recovers_on_provider_ready(self):
        self.grpc_resolver.connected = True
        self.grpc_resolver.retry_grace_period = 0.1  # type: ignore[assignment]

        should_stop = self.grpc_resolver._handle_rpc_error(FakeRpcError())
        self.assertFalse(should_stop)
        self.assertFalse(self.grpc_resolver.connected)
        self.grpc_resolver.emit_provider_stale.assert_called_once()

        self.grpc_resolver._handle_event_stream_message(
            evaluation_pb2.EventStreamResponse(type="provider_ready")
        )
        self.assertTrue(self.grpc_resolver.connected)
        self.grpc_resolver.emit_provider_ready.assert_called_once()

        time.sleep(0.15)
        self.grpc_resolver.emit_provider_error.assert_not_called()
        self.grpc_resolver.shutdown()

    def test_stream_error_emits_error_after_grace_period(self):
        self.grpc_resolver.connected = True
        self.grpc_resolver.retry_grace_period = 0.05  # type: ignore[assignment]

        self.grpc_resolver._handle_rpc_error(FakeRpcError())
        time.sleep(0.12)

        self.grpc_resolver.emit_provider_error.assert_called_once()
        err_details = self.grpc_resolver.emit_provider_error.call_args.args[0]
        self.assertEqual(err_details.error_code, ErrorCode.GENERAL)
        self.grpc_resolver.shutdown()

    def test_in_flight_timer_callback_does_not_emit_error_after_recovery(self):
        self.grpc_resolver.connected = True
        self.grpc_resolver.retry_grace_period = 10

        self.grpc_resolver._handle_rpc_error(FakeRpcError())
        stale_generation = self.grpc_resolver._timer_generation

        self.grpc_resolver._handle_event_stream_message(
            evaluation_pb2.EventStreamResponse(type="provider_ready")
        )
        # Simulate a timer callback that had already woken up before cancel() ran.
        self.grpc_resolver._emit_error_for_generation(stale_generation)

        self.grpc_resolver.emit_provider_ready.assert_called_once()
        self.grpc_resolver.emit_provider_error.assert_not_called()
        self.grpc_resolver.shutdown()

    def test_zero_grace_period_publishes_stale_before_error(self):
        events: list[str] = []
        self.grpc_resolver.emit_provider_stale = lambda _details: events.append("stale")
        self.grpc_resolver.emit_provider_error = lambda _details: events.append("error")
        self.grpc_resolver.connected = True
        self.grpc_resolver.retry_grace_period = 0

        self.grpc_resolver._handle_rpc_error(FakeRpcError())
        time.sleep(0.05)

        self.assertEqual(events, ["stale", "error"])
        self.grpc_resolver.shutdown()

    def test_transient_failure_before_initial_connection_does_not_emit_stale(self):
        self.grpc_resolver._state_change_callback(
            grpc.ChannelConnectivity.TRANSIENT_FAILURE
        )
        self.grpc_resolver.emit_provider_stale.assert_not_called()
        self.assertIsNone(self.grpc_resolver.timer)

        # Once established, a channel failure enters STALE once per outage.
        self.grpc_resolver._handle_event_stream_message(
            evaluation_pb2.EventStreamResponse(type="provider_ready")
        )
        self.grpc_resolver.retry_grace_period = 0
        self.grpc_resolver._state_change_callback(
            grpc.ChannelConnectivity.TRANSIENT_FAILURE
        )
        time.sleep(0.05)
        self.grpc_resolver._state_change_callback(
            grpc.ChannelConnectivity.TRANSIENT_FAILURE
        )

        self.grpc_resolver.emit_provider_stale.assert_called_once()
        self.grpc_resolver.emit_provider_error.assert_called_once()
        self.grpc_resolver.shutdown()

    def test_shutdown_does_not_deadlock_while_event_callback_is_blocked(self):
        in_callback = threading.Event()
        release_callback = threading.Event()

        def blocking_error(_details):
            in_callback.set()
            release_callback.wait(timeout=2)

        self.grpc_resolver.emit_provider_error = blocking_error
        self.grpc_resolver.connected = True
        self.grpc_resolver.retry_grace_period = 0

        self.grpc_resolver._handle_rpc_error(FakeRpcError())
        self.assertTrue(in_callback.wait(timeout=1))

        shutdown_done = threading.Event()

        def run_shutdown():
            self.grpc_resolver.shutdown()
            shutdown_done.set()

        shutdown_thread = threading.Thread(target=run_shutdown)
        shutdown_thread.start()
        try:
            self.assertTrue(shutdown_done.wait(timeout=1))
        finally:
            release_callback.set()
            shutdown_thread.join(timeout=1)

    def test_shutdown_during_stale_callback_skips_timer_and_blocks_ready(self):
        self.grpc_resolver.connected = True
        self.grpc_resolver.emit_provider_stale = lambda _details: (
            self.grpc_resolver.shutdown()
        )

        self.grpc_resolver._handle_rpc_error(FakeRpcError())
        self.assertIsNone(self.grpc_resolver.timer)

        self.grpc_resolver._handle_event_stream_message(
            evaluation_pb2.EventStreamResponse(type="provider_ready")
        )
        self.grpc_resolver.emit_provider_ready.assert_not_called()

    def test_fatal_error_cancels_timer_and_emit_error_respects_active_state(self):
        self.grpc_resolver.config.fatal_status_codes = ["PERMISSION_DENIED"]
        self.grpc_resolver.cache = Mock()
        self.grpc_resolver.emit_error()
        self.grpc_resolver.cache.clear.assert_called_once()
        self.grpc_resolver.emit_provider_error.assert_called_once()
        self.grpc_resolver.emit_provider_error.reset_mock()

        class FatalRpcError(grpc.RpcError):
            def code(self):
                return grpc.StatusCode.PERMISSION_DENIED

            def details(self):
                return "denied"

        self.grpc_resolver.connected = True
        self.grpc_resolver.retry_grace_period = 10
        self.grpc_resolver._handle_rpc_error(FakeRpcError())
        self.assertIsNotNone(self.grpc_resolver.timer)

        should_stop = self.grpc_resolver._handle_rpc_error(FatalRpcError())
        self.assertTrue(should_stop)
        self.assertIsNone(self.grpc_resolver.timer)
        self.grpc_resolver.emit_provider_error.assert_called_once()
        err_details = self.grpc_resolver.emit_provider_error.call_args.args[0]
        self.assertEqual(err_details.error_code, ErrorCode.PROVIDER_FATAL)

        # Direct emit_error and _cancel_error_timer after fatal are safe no-ops.
        self.grpc_resolver.emit_provider_error.reset_mock()
        self.grpc_resolver.emit_error()
        self.grpc_resolver._cancel_error_timer()
        self.grpc_resolver.emit_provider_error.assert_not_called()

    def test_connected_is_set_only_after_ready_callback_completes(self):
        connected_during_callback: list[bool] = []
        self.grpc_resolver.emit_provider_ready = lambda _details: (
            connected_during_callback.append(self.grpc_resolver.connected)
        )

        self.grpc_resolver._handle_event_stream_message(
            evaluation_pb2.EventStreamResponse(type="provider_ready")
        )

        self.assertEqual(connected_during_callback, [False])
        self.assertTrue(self.grpc_resolver.connected)


if __name__ == "__main__":
    unittest.main()
