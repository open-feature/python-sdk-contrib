import json
import logging
import threading
import time
import typing

import grpc
from cachebox import BaseCacheImpl, LRUCache
from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Struct
from grpc import ChannelConnectivity

from openfeature.evaluation_context import EvaluationContext
from openfeature.event import ProviderEventDetails
from openfeature.exception import (
    ErrorCode,
    FlagNotFoundError,
    GeneralError,
    InvalidContextError,
    ParseError,
    ProviderFatalError,
    ProviderNotReadyError,
    TypeMismatchError,
)
from openfeature.flag_evaluation import FlagResolutionDetails, FlagValueType, Reason
from openfeature.schemas.protobuf.flagd.evaluation.v2 import (
    evaluation_pb2,
    evaluation_pb2_grpc,
)

from ..config import CacheType, Config
from ..flag_type import FlagType
from .types import GrpcMultiCallableArgs

FLAGD_SELECTOR_HEADER = "flagd-selector"

if typing.TYPE_CHECKING:
    from google.protobuf.message import Message

T = typing.TypeVar("T")

logger = logging.getLogger("openfeature.contrib")


class GrpcResolver:
    def __init__(
        self,
        config: Config,
        emit_provider_ready: typing.Callable[[ProviderEventDetails], None],
        emit_provider_error: typing.Callable[[ProviderEventDetails], None],
        emit_provider_stale: typing.Callable[[ProviderEventDetails], None],
        emit_provider_configuration_changed: typing.Callable[
            [ProviderEventDetails], None
        ],
    ):
        self.active = False
        self.config = config
        self.emit_provider_ready = emit_provider_ready
        self.emit_provider_error = emit_provider_error
        self.emit_provider_stale = emit_provider_stale
        self.emit_provider_configuration_changed = emit_provider_configuration_changed
        self.cache: BaseCacheImpl | None = (
            LRUCache(maxsize=self.config.max_cache_size)
            if self.config.cache == CacheType.LRU
            else None
        )
        logger.debug(self.config.fatal_status_codes)

        self.retry_grace_period = config.retry_grace_period
        self.retry_backoff_max_seconds = config.retry_backoff_max_ms * 0.001
        self.streamline_deadline_seconds = config.stream_deadline_ms * 0.001
        self.deadline = config.deadline_ms * 0.001
        self.connected = False
        self._has_connected = False
        self._in_outage = False
        self._is_fatal = False
        self._shutdown_event = threading.Event()
        self._state_lock = threading.Lock()
        self._event_lock = threading.RLock()
        self._timer_generation = 0
        self.channel = self._generate_channel(config)
        self.stub = evaluation_pb2_grpc.ServiceStub(self.channel)
        self.selector_metadata: tuple[tuple[str, str], ...] | None = (
            ((FLAGD_SELECTOR_HEADER, config.selector),) if config.selector else None
        )

        self.thread: threading.Thread | None = None
        self.timer: threading.Timer | None = None

    def _generate_channel(self, config: Config) -> grpc.Channel:
        target = f"{config.host}:{config.port}"
        # Create the channel with the service config
        options = [
            ("grpc.keepalive_time_ms", config.keep_alive_time),
            ("grpc.initial_reconnect_backoff_ms", config.retry_backoff_ms),
            ("grpc.max_reconnect_backoff_ms", config.retry_backoff_max_ms),
            ("grpc.min_reconnect_backoff_ms", config.deadline_ms),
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

    def initialize(self, evaluation_context: EvaluationContext) -> None:
        self.connect()

    def shutdown(self) -> None:
        with self._state_lock:
            self.active = False
            self._shutdown_event.set()
            self._cancel_error_timer_locked()
        self.channel.unsubscribe(self._state_change_callback)
        self.channel.close()
        if self.cache:
            self.cache.clear()

    def connect(self) -> None:
        self.active = True
        self._shutdown_event.clear()

        # Run monitoring in a separate thread
        self.monitor_thread = threading.Thread(
            target=self.monitor, daemon=True, name="FlagdGrpcServiceMonitorThread"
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

    def _state_change_callback(self, new_state: ChannelConnectivity) -> None:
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
                    name="FlagdGrpcServiceWorkerThread",
                )
                self.thread.start()

        elif new_state == ChannelConnectivity.TRANSIENT_FAILURE:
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
        if self.cache:
            self.cache.clear()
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

    def _stream_call_args(self) -> GrpcMultiCallableArgs:
        call_args: GrpcMultiCallableArgs = {"wait_for_ready": True}
        if self.streamline_deadline_seconds > 0:
            call_args["timeout"] = self.streamline_deadline_seconds
        if self.selector_metadata is not None:
            call_args["metadata"] = self.selector_metadata
        return call_args

    def _wait_before_reconnect(self) -> None:
        self._shutdown_event.wait(self.retry_backoff_max_seconds)

    def _handle_rpc_error(self, e: grpc.RpcError) -> bool:
        # code() blocks until final status, finalizing the dead RPC before reconnect; keep it, do not inline into logging only
        # https://grpc.github.io/grpc/python/grpc.html#grpc.Call.code
        code = e.code()
        if code.name in self.config.fatal_status_codes:
            logger.error(f"EventStream fatal error, {code=} {e.details()=}")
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
        logger.debug(f"EventStream error, reconnecting, {code=} {e.details()=}")
        with self._state_lock:
            should_enter_stale = self.active and self.connected
        if should_enter_stale:
            self._enter_stale()
        return False

    def _handle_event_stream_message(
        self, message: evaluation_pb2.EventStreamResponse
    ) -> None:
        if message.type == "provider_ready":
            with self._event_lock:
                with self._state_lock:
                    if not self.active or self._is_fatal:
                        return
                    self._cancel_error_timer_locked()
                    self._in_outage = False
                self.emit_provider_ready(
                    ProviderEventDetails(message="gRPC sync connection established")
                )
                with self._state_lock:
                    if self.active and not self._is_fatal:
                        self.connected = True
                        self._has_connected = True
        elif message.type == "configuration_change":
            msg_dict = MessageToDict(message)
            data = msg_dict.get("data", {})
            self.handle_changed_flags(data)

    def listen(self) -> None:
        logger.debug("gRPC starting listener thread")
        call_args = self._stream_call_args()
        request = evaluation_pb2.EventStreamRequest()

        # defining a never ending loop to recreate the stream
        while self.active:
            try:
                logger.debug("Setting up gRPC sync flags connection")
                for message in self.stub.EventStream(request, **call_args):
                    self._handle_event_stream_message(message)

                    if not self.active:
                        logger.info("Terminating gRPC sync thread")
                        return
            except grpc.RpcError as e:
                if self._handle_rpc_error(e):
                    return
            except ParseError:
                logger.exception(
                    f"Could not parse flag data using flagd syntax: {message=}"
                )
            if self.active:
                self._wait_before_reconnect()

    def handle_changed_flags(self, data: typing.Any) -> None:
        changed_flags = list(data.get("flags", {}).keys())

        if self.cache:
            for flag in changed_flags:
                self.cache.pop(flag)

        self.emit_provider_configuration_changed(ProviderEventDetails(changed_flags))

    def resolve_boolean_details(
        self,
        key: str,
        default_value: bool,
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[bool]:
        return self._resolve(key, FlagType.BOOLEAN, default_value, evaluation_context)

    def resolve_string_details(
        self,
        key: str,
        default_value: str,
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[str]:
        return self._resolve(key, FlagType.STRING, default_value, evaluation_context)

    def resolve_float_details(
        self,
        key: str,
        default_value: float,
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[float]:
        return self._resolve(key, FlagType.FLOAT, default_value, evaluation_context)

    def resolve_integer_details(
        self,
        key: str,
        default_value: int,
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[int]:
        return self._resolve(key, FlagType.INTEGER, default_value, evaluation_context)

    def resolve_object_details(
        self,
        key: str,
        default_value: typing.Sequence[FlagValueType]
        | typing.Mapping[str, FlagValueType],
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[
        typing.Sequence[FlagValueType] | typing.Mapping[str, FlagValueType]
    ]:
        return self._resolve(key, FlagType.OBJECT, default_value, evaluation_context)

    @typing.overload
    def _resolve(
        self,
        flag_key: str,
        flag_type: FlagType,
        default_value: bool,
        evaluation_context: EvaluationContext | None,
    ) -> FlagResolutionDetails[bool]: ...

    @typing.overload
    def _resolve(
        self,
        flag_key: str,
        flag_type: FlagType,
        default_value: int,
        evaluation_context: EvaluationContext | None,
    ) -> FlagResolutionDetails[int]: ...

    @typing.overload
    def _resolve(
        self,
        flag_key: str,
        flag_type: FlagType,
        default_value: float,
        evaluation_context: EvaluationContext | None,
    ) -> FlagResolutionDetails[float]: ...

    @typing.overload
    def _resolve(
        self,
        flag_key: str,
        flag_type: FlagType,
        default_value: str,
        evaluation_context: EvaluationContext | None,
    ) -> FlagResolutionDetails[str]: ...

    @typing.overload
    def _resolve(
        self,
        flag_key: str,
        flag_type: FlagType,
        default_value: typing.Sequence[FlagValueType]
        | typing.Mapping[str, FlagValueType],
        evaluation_context: EvaluationContext | None,
    ) -> FlagResolutionDetails[
        typing.Sequence[FlagValueType] | typing.Mapping[str, FlagValueType]
    ]: ...

    def _resolve(  # noqa: PLR0915 C901
        self,
        flag_key: str,
        flag_type: FlagType,
        default_value: FlagValueType,
        evaluation_context: EvaluationContext | None,
    ) -> FlagResolutionDetails[FlagValueType]:
        if self.cache is not None and flag_key in self.cache:
            cached_flag: FlagResolutionDetails[FlagValueType] = self.cache[flag_key]
            cached_flag.reason = Reason.CACHED
            return cached_flag

        context = self._convert_context(evaluation_context)
        call_args: GrpcMultiCallableArgs = {
            "timeout": self.deadline,
            "wait_for_ready": True,
        }
        if self.selector_metadata is not None:
            call_args["metadata"] = self.selector_metadata
        try:
            request: Message
            if flag_type == FlagType.BOOLEAN:
                request = evaluation_pb2.ResolveBooleanRequest(
                    flag_key=flag_key, context=context
                )
                response = self.stub.ResolveBoolean(request, **call_args)
                value = response.value
            elif flag_type == FlagType.STRING:
                request = evaluation_pb2.ResolveStringRequest(
                    flag_key=flag_key, context=context
                )
                response = self.stub.ResolveString(request, **call_args)
                value = response.value
            elif flag_type == FlagType.OBJECT:
                request = evaluation_pb2.ResolveObjectRequest(
                    flag_key=flag_key, context=context
                )
                response = self.stub.ResolveObject(request, **call_args)
                # DISABLED responses omit the value field entirely; fall back to default_value
                value = MessageToDict(response, preserving_proto_field_name=True).get(
                    "value", default_value
                )
            elif flag_type == FlagType.FLOAT:
                request = evaluation_pb2.ResolveFloatRequest(
                    flag_key=flag_key, context=context
                )
                response = self.stub.ResolveFloat(request, **call_args)
                value = response.value
            elif flag_type == FlagType.INTEGER:
                request = evaluation_pb2.ResolveIntRequest(
                    flag_key=flag_key, context=context
                )
                response = self.stub.ResolveInt(request, **call_args)
                value = response.value
            else:
                raise ValueError(f"Unknown flag type: {flag_type}")

        except grpc.RpcError as e:
            code = e.code()
            message = f"received grpc status code {code}"
            logger.debug(message)

            if code.name in self.config.fatal_status_codes:
                raise ProviderFatalError(message) from e
            elif code == grpc.StatusCode.NOT_FOUND:
                raise FlagNotFoundError(message) from e
            elif code == grpc.StatusCode.INVALID_ARGUMENT:
                raise TypeMismatchError(message) from e
            elif code == grpc.StatusCode.DATA_LOSS:
                raise ParseError(message) from e
            raise GeneralError(message) from e

        # no variant means no value (code default); reasons only affect telemetry and side effects such as caching
        if not response.variant:
            value = default_value

        # Got a valid flag and valid type. Return it.
        result = FlagResolutionDetails(
            value=value,
            reason=response.reason,
            variant=response.variant or None,
        )

        if response.reason == Reason.STATIC and self.cache is not None:
            self.cache.insert(flag_key, result)

        return result

    def _convert_context(self, evaluation_context: EvaluationContext | None) -> Struct:
        s = Struct()
        if evaluation_context:
            try:
                s["targetingKey"] = evaluation_context.targeting_key
                s.update(
                    typing.cast(
                        "typing.Mapping[str, typing.Any]", evaluation_context.attributes
                    )
                )
            except ValueError as exc:
                message = (
                    "could not serialize evaluation context to google.protobuf.Struct"
                )
                raise InvalidContextError(message) from exc
        return s
