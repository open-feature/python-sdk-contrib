import json
import logging
import threading
import time
import typing

import grpc
from google.protobuf.json_format import MessageToDict
from grpc import StatusCode

from openfeature.evaluation_context import EvaluationContext
from openfeature.event import ProviderEventDetails
from openfeature.exception import (
    ErrorCode,
    ParseError,
    ProviderFatalError,
    ProviderNotReadyError,
)
from openfeature.schemas.protobuf.flagd.sync.v1 import (
    sync_pb2,
    sync_pb2_grpc,
)

from ....config import Config
from ...types import GrpcMultiCallableArgs
from ..connector import FlagStateConnector
from ..flags import FlagStore

logger = logging.getLogger("openfeature.contrib")


class GrpcWatcher(FlagStateConnector):
    def __init__(
        self,
        config: Config,
        flag_store: FlagStore,
        emit_provider_ready: typing.Callable[[ProviderEventDetails, dict], None],
        emit_provider_error: typing.Callable[[ProviderEventDetails], None],
        emit_provider_stale: typing.Callable[[ProviderEventDetails], None],
    ):
        self.flag_store = flag_store
        self.config = config

        self.channel = self._generate_channel(config)
        self.stub = sync_pb2_grpc.FlagSyncServiceStub(self.channel)
        self.retry_backoff_max_seconds = config.retry_backoff_max_ms * 0.001
        self.retry_grace_period = config.retry_grace_period
        self.streamline_deadline_seconds = config.stream_deadline_ms * 0.001
        self.deadline = config.deadline_ms * 0.001
        self.selector = config.selector
        self.provider_id = config.provider_id
        self.emit_provider_ready = emit_provider_ready
        self.emit_provider_error = emit_provider_error
        self.emit_provider_stale = emit_provider_stale

        self.active = False
        self.connected = False
        self._has_connected = False
        self._in_outage = False
        self._is_fatal = False
        self._shutdown_event = threading.Event()
        self._state_lock = threading.Lock()
        self._event_lock = threading.RLock()
        self._timer_generation = 0
        self.thread: threading.Thread | None = None
        self.timer: threading.Timer | None = None

    def _generate_channel(self, config: Config) -> grpc.Channel:
        target = f"{config.host}:{config.port}"
        # Create the channel with the service config
        options: list[tuple[str, typing.Any]] = [
            ("grpc.keepalive_time_ms", config.keep_alive_time),
            ("grpc.initial_reconnect_backoff_ms", config.retry_backoff_ms),
            ("grpc.max_reconnect_backoff_ms", config.retry_backoff_max_ms),
            ("grpc.min_reconnect_backoff_ms", config.stream_deadline_ms),
            (
                "grpc.service_config",
                json.dumps(
                    {
                        "methodConfig": [
                            {
                                "name": [
                                    {"service": "flagd.sync.v1.FlagSyncService"},
                                    {"service": "flagd.evaluation.v1.Service"},
                                    {"service": "flagd.evaluation.v2.Service"},
                                ],
                                "retryPolicy": {
                                    "maxAttempts": 4,
                                    "initialBackoff": f"{max(config.retry_backoff_ms // 1000, 1)}s",
                                    "maxBackoff": f"{max(config.retry_backoff_max_ms // 1000, 1)}s",
                                    "backoffMultiplier": 2.0,
                                    "retryableStatusCodes": [
                                        "UNAVAILABLE",
                                        "UNKNOWN",
                                    ],
                                },
                            }
                        ]
                    }
                ),
            ),
        ]
        if config.default_authority is not None:
            options.append(("grpc.default_authority", config.default_authority))

        if config.channel_credentials is not None:
            channel = grpc.secure_channel(
                target,
                credentials=config.channel_credentials,
                options=options,
            )

        elif config.tls:
            credentials = grpc.ssl_channel_credentials()
            if config.cert_path:
                with open(config.cert_path, "rb") as f:
                    credentials = grpc.ssl_channel_credentials(f.read())

            channel = grpc.secure_channel(
                target,
                credentials=credentials,
                options=options,
            )

        else:
            channel = grpc.insecure_channel(
                target,
                options=options,
            )

        return channel

    def initialize(self, context: EvaluationContext) -> None:
        self.connect()

    def connect(self) -> None:
        self.active = True
        self._shutdown_event.clear()

        # Run monitoring in a separate thread
        self.monitor_thread = threading.Thread(
            target=self.monitor, daemon=True, name="FlagdGrpcSyncServiceMonitorThread"
        )
        self.monitor_thread.start()
        ## block until ready or deadline reached
        timeout = self.deadline + time.monotonic()
        while not self.connected and time.monotonic() < timeout:
            if self._is_fatal:
                break
            time.sleep(0.05)
        logger.debug("Finished blocking gRPC state initialization")

        if self._is_fatal:
            raise ProviderFatalError("Fatal gRPC status code received")

        if not self.connected:
            raise ProviderNotReadyError(
                "Blocking init finished before data synced. Consider increasing startup deadline to avoid inconsistent evaluations."
            )

    def monitor(self) -> None:
        self.channel.subscribe(self._state_change_callback, try_to_connect=True)

    def _cancel_error_timer_locked(self) -> None:
        self._timer_generation += 1
        if self.timer is not None:
            if self.timer.is_alive():
                logger.debug("gRPC error timer cancelled")
            self.timer.cancel()
            self.timer = None

    def _cancel_error_timer(self) -> None:
        with self._state_lock:
            self._cancel_error_timer_locked()

    def _enter_stale(self) -> None:
        with self._event_lock:
            with self._state_lock:
                if self._is_fatal or not self.active or self._in_outage:
                    return
                if self.connected:
                    self._has_connected = True
                self.connected = False
                self._in_outage = True
                self._timer_generation += 1
                generation = self._timer_generation

            self.emit_provider_stale(
                ProviderEventDetails(
                    message="gRPC sync disconnected, reconnecting",
                )
            )

            with self._state_lock:
                if (
                    self._is_fatal
                    or not self.active
                    or self._timer_generation != generation
                ):
                    return
                self.timer = threading.Timer(
                    self.retry_grace_period,
                    self._emit_error_for_generation,
                    args=(generation,),
                )
                logger.debug("gRPC error timer started")
                self.timer.start()

    def _state_change_callback(self, new_state: grpc.ChannelConnectivity) -> None:
        logger.debug(f"gRPC state change: {new_state}")
        if self._is_fatal:
            return
        if (
            new_state == grpc.ChannelConnectivity.READY
            or new_state == grpc.ChannelConnectivity.IDLE
        ):
            if not self.thread or not self.thread.is_alive():
                self.thread = threading.Thread(
                    target=self.listen,
                    daemon=True,
                    name="FlagdGrpcSyncWorkerThread",
                )
                self.thread.start()

        elif new_state == grpc.ChannelConnectivity.TRANSIENT_FAILURE:
            # Only transition to STALE after an established connection; startup
            # failures are surfaced by connect() raising ProviderNotReadyError.
            with self._state_lock:
                should_enter_stale = self._has_connected or self.connected
            if should_enter_stale:
                self._enter_stale()

    def _emit_error_for_generation(self, generation: int) -> None:
        with self._event_lock:
            with self._state_lock:
                if (
                    not self.active
                    or self._is_fatal
                    or self._timer_generation != generation
                ):
                    return
                self.timer = None
            self._publish_error()

    def _publish_error(self) -> None:
        logger.debug("gRPC error emitted")
        self.emit_provider_error(
            ProviderEventDetails(
                message="gRPC sync disconnected, reconnecting",
                error_code=ErrorCode.GENERAL,
            )
        )

    def emit_error(self) -> None:
        with self._event_lock:
            with self._state_lock:
                if not self.active or self._is_fatal:
                    return
            self._publish_error()

    def shutdown(self) -> None:
        with self._state_lock:
            self.active = False
            self._shutdown_event.set()
            self._cancel_error_timer_locked()
        self.channel.close()

    def _create_request_args(self) -> dict:
        request_args = {}
        # Pass selector in both request body (legacy) and metadata header (new) for backward compatibility
        # This ensures compatibility with both older and newer flagd versions
        if self.selector is not None:
            request_args["selector"] = self.selector
        if self.provider_id is not None:
            request_args["provider_id"] = self.provider_id

        return request_args

    def _create_metadata(self) -> tuple[tuple[str, str]] | None:
        """Create gRPC metadata headers for the request.

        Returns gRPC metadata as a tuples of tuples containing header key-value pairs.
        The selector is passed via the 'flagd-selector' header per flagd v0.11.0+ specification,
        while also being included in the request body for backward compatibility with older flagd versions.
        """
        if self.selector is None:
            return None

        return (("flagd-selector", self.selector),)

    def _fetch_metadata(self) -> sync_pb2.GetMetadataResponse | None:
        if self.config.sync_metadata_disabled:
            return None

        context_values_request = sync_pb2.GetMetadataRequest()
        try:
            context_values_response: sync_pb2.GetMetadataResponse = (
                self.stub.GetMetadata(context_values_request, wait_for_ready=True)
            )
            return context_values_response
        except grpc.RpcError as e:
            if e.code() == StatusCode.UNIMPLEMENTED:
                logger.debug(f"Error getting sync metadata: {e}")
                return None
            else:
                raise e

    def _handle_flag_response(
        self,
        flag_rsp: sync_pb2.SyncFlagsResponse,
        context_values_response: sync_pb2.GetMetadataResponse | None,
    ) -> bool:
        """Process a single flag response. Returns True if the loop should terminate."""
        flag_str = flag_rsp.flag_configuration
        logger.debug(f"Received flag configuration - {abs(hash(flag_str)) % (10**8)}")
        self.flag_store.update(json.loads(flag_str))

        with self._event_lock:
            should_emit_ready = False
            with self._state_lock:
                if not self.active or self._is_fatal:
                    logger.debug("Terminating gRPC sync thread")
                    return True
                if not self.connected:
                    self._cancel_error_timer_locked()
                    self._in_outage = False
                    should_emit_ready = True
            if should_emit_ready:
                context_values = {}
                if flag_rsp.sync_context:
                    context_values = MessageToDict(flag_rsp.sync_context)
                elif context_values_response:
                    context_values = MessageToDict(context_values_response)["metadata"]
                self.emit_provider_ready(
                    ProviderEventDetails(message="gRPC sync connection established"),
                    context_values,
                )
                with self._state_lock:
                    if self.active and not self._is_fatal:
                        self.connected = True
                        self._has_connected = True

        if not self.active:
            logger.debug("Terminating gRPC sync thread")
            return True
        return False

    def _handle_rpc_error(self, e: grpc.RpcError) -> bool:
        """Handle a gRPC RpcError. Returns True if the stream loop should stop."""
        # code() blocks until final status, finalizing the dead RPC before reconnect; keep it, do not inline into logging only
        # https://grpc.github.io/grpc/python/grpc.html#grpc.Call.code
        code = e.code()
        if code.name in self.config.fatal_status_codes:
            logger.error(f"SyncFlags stream fatal error, {code=} {e.details()=}")
            with self._event_lock:
                with self._state_lock:
                    self._is_fatal = True
                    self.active = False
                    self._cancel_error_timer_locked()
                self.emit_provider_error(
                    ProviderEventDetails(
                        message=f"Fatal gRPC status code: {code}",
                        error_code=ErrorCode.PROVIDER_FATAL,
                    )
                )
            return True
        logger.debug(f"SyncFlags stream error, reconnecting, {code=} {e.details()=}")
        with self._state_lock:
            should_enter_stale = self.active and self.connected
        if should_enter_stale:
            self._enter_stale()
        return False

    def _wait_before_reconnect(self) -> None:
        self._shutdown_event.wait(self.retry_backoff_max_seconds)

    def listen(self) -> None:
        call_args = self.generate_grpc_call_args()
        request_args = self._create_request_args()

        while self.active:
            try:
                context_values_response = self._fetch_metadata()
                request = sync_pb2.SyncFlagsRequest(**request_args)
                logger.debug("Setting up gRPC sync flags connection")
                for flag_rsp in self.stub.SyncFlags(request, **call_args):
                    if self._handle_flag_response(flag_rsp, context_values_response):
                        return
            except grpc.RpcError as e:
                if self._handle_rpc_error(e):
                    return
            except json.JSONDecodeError:
                logger.exception(
                    "Could not parse JSON flag data from SyncFlags endpoint"
                )
            except ParseError:
                logger.exception("Could not parse flag data using flagd syntax")
            if self.active:
                self._wait_before_reconnect()

    def generate_grpc_call_args(self) -> GrpcMultiCallableArgs:
        call_args: GrpcMultiCallableArgs = {"wait_for_ready": True}
        if self.streamline_deadline_seconds > 0:
            call_args["timeout"] = self.streamline_deadline_seconds
        # Add selector via gRPC metadata header (flagd v0.11.0+ preferred approach)
        metadata = self._create_metadata()
        if metadata is not None:
            call_args["metadata"] = metadata
        return call_args
