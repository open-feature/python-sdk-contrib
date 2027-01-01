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
from openfeature.exception import ParseError
from openfeature.schemas.protobuf.flagd.sync.v1.sync_pb2 import (
    GetMetadataResponse,
    SyncFlagsRequest,
    SyncFlagsResponse,
)
from openfeature.schemas.protobuf.flagd.sync.v1.sync_pb2_grpc import FlagSyncServiceStub


class FakeRpcError(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.UNAVAILABLE

    def details(self):
        return "stream unavailable"


class _ClientCallDetails(grpc.ClientCallDetails):
    def __init__(self, details, metadata):
        self.method = details.method
        self.timeout = details.timeout
        self.metadata = metadata
        self.credentials = details.credentials
        self.wait_for_ready = details.wait_for_ready
        self.compression = details.compression


class _MetadataInterceptor(grpc.UnaryStreamClientInterceptor):
    def intercept_unary_stream(self, continuation, client_call_details, request):
        metadata = list(client_call_details.metadata or [])
        metadata.append(("x-envoy-upstream-rq-timeout-ms", "0"))
        details = _ClientCallDetails(client_call_details, metadata)
        return continuation(details, request)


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
        self.emit_provider_error = Mock()
        self.emit_provider_stale = Mock()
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
                emit_provider_error=self.emit_provider_error,
                emit_provider_stale=self.emit_provider_stale,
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

    def test_listen_backs_off_after_unexpected_error(self):
        self.grpc_watcher.connected = True
        self.mock_stub.SyncFlags = Mock(side_effect=RuntimeError("interceptor failed"))

        with (
            patch.object(
                self.grpc_watcher,
                "_wait_before_reconnect",
                side_effect=lambda: setattr(self.grpc_watcher, "active", False),
            ) as wait_before_reconnect,
            patch(
                "openfeature.contrib.provider.flagd.resolvers.process.connector.grpc_watcher.threading.Timer"
            ) as timer_class,
        ):
            self.grpc_watcher.listen()

        wait_before_reconnect.assert_called_once()
        self.assertFalse(self.grpc_watcher.connected)
        self.emit_provider_stale.assert_called_once()
        timer_class.assert_called_once_with(5, self.grpc_watcher.emit_error)
        timer_class.return_value.start.assert_called_once()

    def test_recovered_sync_flags_cancel_error_timer(self):
        timer = Mock(spec=threading.Timer)
        timer.is_alive.return_value = True
        self.grpc_watcher.timer = timer
        events = []
        timer.cancel.side_effect = lambda: events.append("cancel")
        self.grpc_watcher.emit_provider_ready = Mock(
            side_effect=lambda *_args: events.append("ready")
        )

        should_stop = self.grpc_watcher._handle_flag_response(
            SyncFlagsResponse(flag_configuration='{"flag_key": "flag_value"}'),
            self.mock_metadata,
        )

        self.assertFalse(should_stop)
        self.assertTrue(self.grpc_watcher.connected)
        self.assertIsNone(self.grpc_watcher.timer)
        timer.cancel.assert_called_once()
        self.assertEqual(events, ["cancel", "ready"])

    def test_listen_once_ignores_unexpected_error_during_shutdown(self):
        self.grpc_watcher.active = False
        self.mock_stub.SyncFlags = Mock(side_effect=RuntimeError("stream closed"))

        self.assertFalse(self.grpc_watcher._listen_once({}, {}))

        self.emit_provider_stale.assert_not_called()

    def test_listen_once_ignores_invalid_json(self):
        self.mock_stub.SyncFlags = Mock(
            return_value=iter([SyncFlagsResponse(flag_configuration="not json")])
        )

        self.assertFalse(self.grpc_watcher._listen_once({}, {}))

        self.emit_provider_stale.assert_not_called()

    def test_listen_once_ignores_unparsable_flag_data(self):
        self.grpc_watcher.flag_store.update.side_effect = ParseError("bad flags")
        self.mock_stub.SyncFlags = Mock(
            return_value=iter([SyncFlagsResponse(flag_configuration="{}")])
        )

        self.assertFalse(self.grpc_watcher._listen_once({}, {}))

        self.emit_provider_stale.assert_not_called()

    def test_mark_stale_keeps_one_running_grace_timer(self):
        timer = Mock(spec=threading.Timer)
        timer.is_alive.return_value = True
        self.grpc_watcher.timer = timer

        with patch(
            "openfeature.contrib.provider.flagd.resolvers.process.connector.grpc_watcher.threading.Timer"
        ) as timer_class:
            self.grpc_watcher._mark_stale()

        timer_class.assert_not_called()
        self.assertIs(self.grpc_watcher.timer, timer)
        self.emit_provider_stale.assert_called_once()

    def test_transient_failure_marks_provider_stale(self):
        self.grpc_watcher.connected = True

        with patch.object(self.grpc_watcher, "_mark_stale") as mark_stale:
            self.grpc_watcher._state_change_callback(
                grpc.ChannelConnectivity.TRANSIENT_FAILURE
            )

        mark_stale.assert_called_once()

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

    def test_client_interceptor_adds_metadata_to_sync_flags(self):
        raw_channel = Mock(spec=Channel)
        raw_sync_flags = Mock(return_value=iter(()))
        raw_channel.unary_stream.return_value = raw_sync_flags
        config = Config(tls=False, client_interceptors=[_MetadataInterceptor()])

        with patch(
            "openfeature.contrib.provider.flagd.resolvers.process.connector.grpc_watcher.grpc.insecure_channel",
            return_value=raw_channel,
        ):
            watcher = GrpcWatcher(
                config=config,
                flag_store=Mock(spec=FlagStore),
                emit_provider_ready=Mock(),
                emit_provider_error=Mock(),
                emit_provider_stale=Mock(),
            )

        watcher.stub.SyncFlags(
            SyncFlagsRequest(), metadata=(("flagd-selector", "test-selector"),)
        )

        self.assertEqual(
            raw_sync_flags.call_args.kwargs["metadata"],
            [
                ("flagd-selector", "test-selector"),
                ("x-envoy-upstream-rq-timeout-ms", "0"),
            ],
        )

    def test_generate_channel_rejects_invalid_client_interceptor(self):
        raw_channel = Mock(spec=Channel)
        config = Config(tls=False, client_interceptors=[object()])

        with (
            patch(
                "openfeature.contrib.provider.flagd.resolvers.process.connector.grpc_watcher.grpc.insecure_channel",
                return_value=raw_channel,
            ),
            self.assertRaises(TypeError),
        ):
            GrpcWatcher(
                config=config,
                flag_store=Mock(spec=FlagStore),
                emit_provider_ready=Mock(),
                emit_provider_error=Mock(),
                emit_provider_stale=Mock(),
            )

    def test_generate_channel_skips_intercept_channel_when_no_interceptors(self):
        raw_channel = Mock(spec=Channel)
        config = Config(tls=False)

        with (
            patch(
                "openfeature.contrib.provider.flagd.resolvers.process.connector.grpc_watcher.grpc.insecure_channel",
                return_value=raw_channel,
            ),
            patch(
                "openfeature.contrib.provider.flagd.config.grpc.intercept_channel",
            ) as intercept_channel,
        ):
            watcher = GrpcWatcher(
                config=config,
                flag_store=Mock(spec=FlagStore),
                emit_provider_ready=Mock(),
                emit_provider_error=Mock(),
                emit_provider_stale=Mock(),
            )

        self.assertIs(watcher.channel, raw_channel)
        intercept_channel.assert_not_called()
