"""Helpers for fail-closed guards around ib_async 3.x protobuf dispatch."""

from app.core.errors import TradingConnectionError


class ProtobufDecoderGuard:
    """Track malformed protobuf frames without logging payload contents.

    The pinned ib_async release stores a ``(protoClass, handle)`` entry per
    canonical message ID. Wrapping that entry lets safety guards observe
    decoder failures while keeping the SDK's protobuf parsing and dispatch.
    """

    def __init__(self, decoder, message_ids: tuple[int, ...], *, logged_message_ids: tuple[int, ...] = (),
                 validators: dict[int, object] | None = None,
                 max_payload_bytes: dict[int, int] | None = None,
                 on_failure=None):
        self.decoder = decoder
        self.message_ids = tuple(message_ids)
        self.logged_message_ids = tuple(logged_message_ids)
        self.validators = validators or {}
        self.max_payload_bytes = max_payload_bytes or {}
        self.on_failure = on_failure
        self.dispatch = getattr(decoder, "_protoDispatch", None)
        if not isinstance(self.dispatch, dict):
            raise TradingConnectionError("Broker protobuf decoder is unavailable")
        self.originals = {message_id: self.dispatch.get(message_id) for message_id in self.message_ids}
        if any(entry is None or not callable(getattr(entry, "handle", None)) for entry in self.originals.values()):
            raise TradingConnectionError("Broker protobuf callbacks are unavailable")
        self.original_logger = decoder.logger
        self.original_process = decoder.processProtoBuf
        self.failed = False
        self.guards = {}
        for message_id, entry in self.originals.items():
            def guarded(proto, _message_id=message_id):
                try:
                    validator = self.validators.get(_message_id)
                    if validator is not None and not validator(proto):
                        raise ValueError("malformed protobuf callback")
                    return self.originals[_message_id].handle(proto)
                except Exception:
                    self.failed = True
                    if guard.on_failure is not None:
                        guard.on_failure(_message_id)
                    raise

            guarded.guard_owner = self
            self.guards[message_id] = type(entry)(entry.protoClass, guarded)
        for message_id, entry in self.guards.items():
            self.dispatch[message_id] = entry

        guard = self

        class SanitizedDecoderLogger:
            def __getattr__(self, name):
                return getattr(guard.original_logger, name)

            def exception(self, message, *args, **kwargs):
                message_id = args[0] if args and type(args[0]) is int else None
                if message_id in guard.message_ids or message_id in guard.logged_message_ids:
                    guard.failed = True
                    if message_id in guard.message_ids and guard.on_failure is not None:
                        guard.on_failure(message_id)
                    return None
                return guard.original_logger.exception(message, *args, **kwargs)

        self.logger_hook = SanitizedDecoderLogger()
        self.logger_hook.original_logger = self.original_logger
        self.logger_hook.owner = self
        decoder.logger = self.logger_hook

        def process_proto_buf(message_id, payload):
            maximum = self.max_payload_bytes.get(message_id)
            if maximum is not None and (not isinstance(payload, bytes) or len(payload) > maximum):
                self.failed = True
                if guard.on_failure is not None:
                    guard.on_failure(message_id)
                return None
            return self.original_process(message_id, payload)

        process_proto_buf.original_process = self.original_process
        process_proto_buf.owner = self
        self.process_hook = process_proto_buf
        decoder.processProtoBuf = self.process_hook

    def intact(self) -> bool:
        logger = self.decoder.logger
        logger_owned = False
        visited = set()
        while id(logger) not in visited:
            if logger is self.logger_hook:
                logger_owned = True
                break
            visited.add(id(logger))
            if not hasattr(logger, "original_logger"):
                break
            logger = logger.original_logger
        process = self.decoder.processProtoBuf
        process_owned = False
        visited.clear()
        while id(process) not in visited:
            if process is self.process_hook:
                process_owned = True
                break
            visited.add(id(process))
            if not hasattr(process, "original_process"):
                break
            process = process.original_process
        return (logger_owned and process_owned and all(self.dispatch.get(message_id) is entry
                        for message_id, entry in self.guards.items()))

    def restore(self) -> None:
        for message_id, guarded in self.guards.items():
            if self.dispatch.get(message_id) is guarded:
                self.dispatch[message_id] = self.originals[message_id]
            else:
                # A temporary observer can wrap a session guard. Remove the
                # session guard from its saved dispatch entry on reconnect.
                node = self.dispatch.get(message_id)
                visited = set()
                while node is not None and id(node) not in visited:
                    visited.add(id(node))
                    owner = getattr(node.handle, "guard_owner", None)
                    if not isinstance(owner, ProtobufDecoderGuard):
                        break
                    previous = owner.originals.get(message_id)
                    if previous is guarded:
                        owner.originals[message_id] = self.originals[message_id]
                        break
                    node = previous
        # The decoder outlives reconnects and each guard wraps the logger and
        # processProtoBuf of the guard installed before it. Take this guard
        # out of both chains even when a later guard still sits on top, or
        # every reconnect leaves another layer behind.
        if self.decoder.logger is self.logger_hook:
            self.decoder.logger = self.original_logger
        else:
            self._splice("logger", "original_logger", self.logger_hook, self.original_logger)
        if self.decoder.processProtoBuf is self.process_hook:
            self.decoder.processProtoBuf = self.original_process
        else:
            self._splice("processProtoBuf", "original_process", self.process_hook, self.original_process)

    def _splice(self, attribute: str, link: str, hook, below) -> None:
        node = getattr(self.decoder, attribute)
        visited = set()
        while id(node) not in visited and hasattr(node, link):
            visited.add(id(node))
            if getattr(node, link) is hook:
                owner = getattr(node, "owner", None)
                if isinstance(owner, ProtobufDecoderGuard):
                    # The hooks call through the owner's attribute.
                    setattr(owner, link, below)
                setattr(node, link, below)
                return
            node = getattr(node, link)
