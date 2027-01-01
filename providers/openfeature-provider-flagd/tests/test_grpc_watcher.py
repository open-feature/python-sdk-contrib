import json
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

import grpc
from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Struct
from grpc import Channel

from openfeature.contrib.provider.flagd.config import Config
from openfeature.contrib.provider.flagd.resolvers.process.connector.grpc_watcher import (
    GrpcWatcher,
)
from openfeature.contrib.provider.flagd.resolvers.process.flags import FlagStore
from openfeature.event import ProviderEventDetails
from openfeature.exception import ErrorCode
from openfeature.schemas.protobuf.flagd.sync.v1.sync_pb2 import (
    GetMetadataResponse,
    SyncFlagsResponse,
)
from openfeature.schemas.protobuf.flagd.sync.v1.sync_pb2_grpc import FlagSyncServiceStub


class FakeRpcError(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.UNAVAILABLE

    def details(self):
        return "stream unavailable"


class TestGrpcWatcher(unittest.TestCase):
    def setUp(self):
        config = Mock(spec=Config)
        config.retry_backoff_ms = 1000
        config.retry_backoff_max_ms = 5000
        config.retry_grace_period = 5
        config.stream_deadline_ms = 1000
        config.deadline_ms = 5000
        config.selector = None
        config.provider_id = None
        config.tls = False
        config.cert_path = None
        config.channel_credentials = None
        config.host = "localhost"
        config.port = 5000
        config.sync_metadata_disabled = False
        config.fatal_status_codes = []

        flag_store = Mock(spec=FlagStore)
        flag_store.update.return_value = None
        emit_provider_error = Mock()
        emit_provider_stale = Mock()
        channel = Mock(spec=Channel)
        self.provider_done = False
        self.provider_details: ProviderEventDetails | None = None
        self.context: dict | None = None

        with patch(
            "openfeature.contrib.provider.flagd.resolvers.process.connector.grpc_watcher.GrpcWatcher._generate_channel",
            return_value=channel,
        ):
            self.grpc_watcher = GrpcWatcher(
                config=config,
                flag_store=flag_store,
                emit_provider_ready=self.provider_ready,
                emit_provider_error=emit_provider_error,
                emit_provider_stale=emit_provider_stale,
            )
        self.mock_stub = MagicMock(spec=FlagSyncServiceStub)
        self.mock_metadata = GetMetadataResponse(metadata={"attribute": "value1"})
        self.mock_stub.GetMetadata = Mock(return_value=self.mock_metadata)
        self.grpc_watcher.stub = self.mock_stub
        self.grpc_watcher.active = True

    def provider_ready(self, details: ProviderEventDetails, context: dict):
        self.provider_done = True
        self.provider_details = details
        self.context = context

    def run_listen_and_shutdown_after(self):
        listener = threading.Thread(target=self.grpc_watcher.listen)
        listener.start()
        for _i in range(0, 100):
            if self.provider_done:
                break
            time.sleep(0.001)

        self.assertTrue(self.provider_done)
        self.grpc_watcher.shutdown()
        listener.join(timeout=0.5)

    def test_listen_with_sync_metadata_and_sync_context(self):
        sync_context = Struct()
        sync_context.update({"attribute": "value"})
        mock_stream_with_sync_context = iter(
            [
                SyncFlagsResponse(
                    flag_configuration='{"flag_key": "flag_value"}',
                    sync_context=sync_context,
                ),
            ]
        )
        self.mock_stub.SyncFlags = Mock(return_value=mock_stream_with_sync_context)

        self.run_listen_and_shutdown_after()

        self.assertEqual(
            self.provider_details.message, "gRPC sync connection established"
        )
        self.assertEqual(self.context, MessageToDict(sync_context))

    def test_listen_with_sync_metadata_only(self):
        mock_stream_no_sync_context = iter(
            [
                SyncFlagsResponse(flag_configuration='{"flag_key": "flag_value"}'),
            ]
        )
        self.mock_stub.SyncFlags = Mock(return_value=mock_stream_no_sync_context)

        self.run_listen_and_shutdown_after()

        self.assertEqual(
            self.provider_details.message, "gRPC sync connection established"
        )
        self.assertEqual(self.context, MessageToDict(self.mock_metadata.metadata))

    def test_listen_with_sync_metadata_disabled_in_config(self):
        self.grpc_watcher.config.sync_metadata_disabled = True
        mock_stream_no_sync_context = iter(
            [
                SyncFlagsResponse(flag_configuration='{"flag_key": "flag_value"}'),
            ]
        )
        self.mock_stub.SyncFlags = Mock(return_value=mock_stream_no_sync_context)

        self.run_listen_and_shutdown_after()

        self.mock_stub.GetMetadata.assert_not_called()

        self.assertEqual(
            self.provider_details.message, "gRPC sync connection established"
        )
        self.assertEqual(self.context, {})

    def test_uses_max_retry_backoff_for_application_level_reconnect_delay(self):
        self.assertEqual(self.grpc_watcher.retry_backoff_max_seconds, 5)

    def test_listen_backs_off_after_rpc_stream_error(self):
        self.mock_stub.SyncFlags = Mock(side_effect=FakeRpcError())

        with patch.object(
            self.grpc_watcher,
            "_wait_before_reconnect",
            side_effect=lambda: setattr(self.grpc_watcher, "active", False),
        ) as wait_before_reconnect:
            self.grpc_watcher.listen()

        wait_before_reconnect.assert_called_once()

    def test_listen_backs_off_after_stream_completion(self):
        self.mock_stub.SyncFlags = Mock(return_value=iter([]))

        with patch.object(
            self.grpc_watcher,
            "_wait_before_reconnect",
            side_effect=lambda: setattr(self.grpc_watcher, "active", False),
        ) as wait_before_reconnect:
            self.grpc_watcher.listen()

        wait_before_reconnect.assert_called_once()

    def test_selector_passed_via_both_metadata_and_body(self):
        """Test that selector is passed via both gRPC metadata header and request body for backward compatibility"""
        self.grpc_watcher.selector = "test-selector"
        mock_stream = iter(
            [
                SyncFlagsResponse(flag_configuration='{"flag_key": "flag_value"}'),
            ]
        )
        self.mock_stub.SyncFlags = Mock(return_value=mock_stream)

        self.run_listen_and_shutdown_after()

        # Verify SyncFlags was called
        self.mock_stub.SyncFlags.assert_called()

        # Get the call arguments
        call_args = self.mock_stub.SyncFlags.call_args

        # Verify the request contains selector in body (backward compatibility)
        request = call_args.args[0]  # First positional argument is the request
        self.assertEqual(request.selector, "test-selector")

        # Verify metadata also contains flagd-selector header (new approach)
        kwargs = call_args.kwargs
        self.assertIn("metadata", kwargs)
        metadata = kwargs["metadata"]
        self.assertEqual(metadata, (("flagd-selector", "test-selector"),))

    def test_channel_retry_policy_uses_four_max_attempts(self):
        config = Config(host="localhost", port=8015, tls=False)
        with patch("grpc.insecure_channel", return_value=Mock(spec=Channel)) as ch:
            GrpcWatcher(
                config=config,
                flag_store=Mock(spec=FlagStore),
                emit_provider_ready=Mock(),
                emit_provider_error=Mock(),
                emit_provider_stale=Mock(),
            )
        options = dict(ch.call_args.kwargs["options"])
        service_config = json.loads(options["grpc.service_config"])
        self.assertEqual(
            service_config["methodConfig"][0]["retryPolicy"]["maxAttempts"], 4
        )

    def test_stream_error_emits_stale_and_transitions_to_error_after_grace_period(self):
        self.grpc_watcher.connected = True
        self.grpc_watcher.retry_grace_period = 0.05  # type: ignore[assignment]

        should_stop = self.grpc_watcher._handle_rpc_error(FakeRpcError())
        self.assertFalse(should_stop)
        self.assertFalse(self.grpc_watcher.connected)
        self.grpc_watcher.emit_provider_stale.assert_called_once()

        # A subsequent stream error while already stale must not double-emit STALE or reset timer.
        self.grpc_watcher._handle_rpc_error(FakeRpcError())
        self.grpc_watcher.emit_provider_stale.assert_called_once()

        time.sleep(0.12)
        self.grpc_watcher.emit_provider_error.assert_called_once()
        err_details = self.grpc_watcher.emit_provider_error.call_args.args[0]
        self.assertEqual(err_details.error_code, ErrorCode.GENERAL)
        self.grpc_watcher.shutdown()

    def test_stream_error_recovery_cancels_error_timer_and_emits_ready(self):
        self.grpc_watcher.connected = True
        self.grpc_watcher.retry_grace_period = 0.1  # type: ignore[assignment]

        self.grpc_watcher._handle_rpc_error(FakeRpcError())
        self.grpc_watcher.emit_provider_stale.assert_called_once()
        self.assertIsNotNone(self.grpc_watcher.timer)

        self.grpc_watcher._handle_flag_response(
            SyncFlagsResponse(flag_configuration='{"flag_key": "flag_value"}'),
            self.mock_metadata,
        )
        self.assertTrue(self.grpc_watcher.connected)
        self.assertTrue(self.provider_done)

        time.sleep(0.15)
        self.grpc_watcher.emit_provider_error.assert_not_called()
        self.grpc_watcher.shutdown()

    def test_shutdown_cancels_pending_error_timer(self):
        self.grpc_watcher.connected = True
        self.grpc_watcher.retry_grace_period = 0.05  # type: ignore[assignment]

        self.grpc_watcher._handle_rpc_error(FakeRpcError())
        self.grpc_watcher.shutdown()

        time.sleep(0.1)
        self.grpc_watcher.emit_provider_error.assert_not_called()

    def test_stream_error_before_initial_connection_does_not_emit_stale(self):
        self.assertFalse(self.grpc_watcher.connected)

        self.grpc_watcher._handle_rpc_error(FakeRpcError())

        self.grpc_watcher.emit_provider_stale.assert_not_called()
        self.assertIsNone(self.grpc_watcher.timer)

    def test_in_flight_timer_callback_does_not_emit_error_after_recovery(self):
        self.grpc_watcher.connected = True
        self.grpc_watcher.retry_grace_period = 10

        self.grpc_watcher._handle_rpc_error(FakeRpcError())
        stale_generation = self.grpc_watcher._timer_generation

        self.grpc_watcher._handle_flag_response(
            SyncFlagsResponse(flag_configuration='{"flag_key": "flag_value"}'),
            self.mock_metadata,
        )
        # Simulate a timer callback that had already woken up before cancel() ran.
        self.grpc_watcher._emit_error_for_generation(stale_generation)

        self.assertTrue(self.provider_done)
        self.grpc_watcher.emit_provider_error.assert_not_called()
        self.grpc_watcher.shutdown()

    def test_zero_grace_period_publishes_stale_before_error(self):
        events: list[str] = []
        self.grpc_watcher.emit_provider_stale = lambda _details: events.append("stale")
        self.grpc_watcher.emit_provider_error = lambda _details: events.append("error")
        self.grpc_watcher.connected = True
        self.grpc_watcher.retry_grace_period = 0

        self.grpc_watcher._handle_rpc_error(FakeRpcError())
        time.sleep(0.05)

        self.assertEqual(events, ["stale", "error"])
        self.grpc_watcher.shutdown()

    def test_transient_failure_before_initial_connection_does_not_emit_stale(self):
        self.grpc_watcher._state_change_callback(
            grpc.ChannelConnectivity.TRANSIENT_FAILURE
        )
        self.grpc_watcher.emit_provider_stale.assert_not_called()
        self.assertIsNone(self.grpc_watcher.timer)

        # Once established, a channel failure enters STALE once per outage.
        self.grpc_watcher._handle_flag_response(
            SyncFlagsResponse(flag_configuration='{"flag_key": "flag_value"}'),
            self.mock_metadata,
        )
        self.grpc_watcher.retry_grace_period = 0
        self.grpc_watcher._state_change_callback(
            grpc.ChannelConnectivity.TRANSIENT_FAILURE
        )
        time.sleep(0.05)
        self.grpc_watcher._state_change_callback(
            grpc.ChannelConnectivity.TRANSIENT_FAILURE
        )

        self.grpc_watcher.emit_provider_stale.assert_called_once()
        self.grpc_watcher.emit_provider_error.assert_called_once()
        self.grpc_watcher.shutdown()

    def test_shutdown_does_not_deadlock_while_event_callback_is_blocked(self):
        in_callback = threading.Event()
        release_callback = threading.Event()

        def blocking_error(_details):
            in_callback.set()
            release_callback.wait(timeout=2)

        self.grpc_watcher.emit_provider_error = blocking_error
        self.grpc_watcher.connected = True
        self.grpc_watcher.retry_grace_period = 0

        self.grpc_watcher._handle_rpc_error(FakeRpcError())
        self.assertTrue(in_callback.wait(timeout=1))

        shutdown_done = threading.Event()

        def run_shutdown():
            self.grpc_watcher.shutdown()
            shutdown_done.set()

        shutdown_thread = threading.Thread(target=run_shutdown)
        shutdown_thread.start()
        try:
            self.assertTrue(shutdown_done.wait(timeout=1))
        finally:
            release_callback.set()
            shutdown_thread.join(timeout=1)

    def test_shutdown_during_stale_callback_skips_timer_and_terminates_response(self):
        self.grpc_watcher.connected = True
        self.grpc_watcher.emit_provider_stale = lambda _details: (
            self.grpc_watcher.shutdown()
        )

        self.grpc_watcher._handle_rpc_error(FakeRpcError())
        self.assertIsNone(self.grpc_watcher.timer)

        should_stop = self.grpc_watcher._handle_flag_response(
            SyncFlagsResponse(flag_configuration='{"flag_key": "flag_value"}'),
            self.mock_metadata,
        )
        self.assertTrue(should_stop)
        self.assertFalse(self.provider_done)

    def test_fatal_error_cancels_timer_and_emit_error_respects_active_state(self):
        self.grpc_watcher.config.fatal_status_codes = ["PERMISSION_DENIED"]
        self.grpc_watcher.emit_error()
        self.grpc_watcher.emit_provider_error.assert_called_once()
        self.grpc_watcher.emit_provider_error.reset_mock()

        class FatalRpcError(grpc.RpcError):
            def code(self):
                return grpc.StatusCode.PERMISSION_DENIED

            def details(self):
                return "denied"

        self.grpc_watcher.connected = True
        self.grpc_watcher.retry_grace_period = 10
        self.grpc_watcher._handle_rpc_error(FakeRpcError())
        self.assertIsNotNone(self.grpc_watcher.timer)

        should_stop = self.grpc_watcher._handle_rpc_error(FatalRpcError())
        self.assertTrue(should_stop)
        self.assertIsNone(self.grpc_watcher.timer)
        self.grpc_watcher.emit_provider_error.assert_called_once()
        err_details = self.grpc_watcher.emit_provider_error.call_args.args[0]
        self.assertEqual(err_details.error_code, ErrorCode.PROVIDER_FATAL)

        # Direct emit_error and _cancel_error_timer after fatal are safe no-ops.
        self.grpc_watcher.emit_provider_error.reset_mock()
        self.grpc_watcher.emit_error()
        self.grpc_watcher._cancel_error_timer()
        self.grpc_watcher.emit_provider_error.assert_not_called()

    def test_connected_is_set_only_after_ready_callback_installs_context(self):
        connected_during_callback: list[bool] = []

        def check_connected(details: ProviderEventDetails, context: dict):
            connected_during_callback.append(self.grpc_watcher.connected)
            self.provider_ready(details, context)

        self.grpc_watcher.emit_provider_ready = check_connected

        self.grpc_watcher._handle_flag_response(
            SyncFlagsResponse(flag_configuration='{"flag_key": "flag_value"}'),
            self.mock_metadata,
        )

        self.assertEqual(connected_during_callback, [False])
        self.assertTrue(self.grpc_watcher.connected)
        self.assertEqual(self.context, MessageToDict(self.mock_metadata.metadata))
