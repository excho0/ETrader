"""Detect startup-request failures swallowed by the pinned ib_async client."""
import asyncio
import math
import threading
from contextlib import contextmanager
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum

from app.services.protobuf_decoder_guard import ProtobufDecoderGuard

_REQUESTS = ('reqPositionsAsync', 'reqOpenOrdersAsync', 'reqCompletedOrdersAsync',
             'reqAccountUpdatesAsync', 'reqAccountUpdatesMultiAsync', 'reqExecutionsAsync')
_MISSING = object()
_STARTUP_CALLBACK_LIMITS = {
    # The managed-account list is the identity boundary used by downstream
    # account selection. A connection handshake should deliver it once.
    'managedAccounts': 1,
    'position': 2_000,
    'updatePortfolio': 2_000,
    'openOrder': 2_000,
    'completedOrder': 2_000,
    'updateAccountValue': 2_000,
    'accountUpdateMulti': 2_000,
}
_STARTUP_DECODER_CALLBACKS = {
    15: 'managedAccounts',
    5: 'openOrder',
    6: 'updateAccountValue',
    7: 'updatePortfolio',
    61: 'position',
    73: 'accountUpdateMulti',
    101: 'completedOrder',
}
_MAX_STARTUP_CALLBACKS = 5_000
_MAX_STARTUP_RECORD_CHARS = 8_192
_MAX_STARTUP_RECORD_ITEMS = 100
_MAX_STARTUP_FRAME_FIELDS = 512


def _wire_frame_is_bounded(fields):
    """Reject oversized startup rows before the decoder builds broker objects."""
    if not isinstance(fields, (list, tuple)) or len(fields) > _MAX_STARTUP_FRAME_FIELDS:
        return False
    chars = 0
    for value in fields:
        if type(value) is not str:
            return False
        chars += len(value)
        if chars > _MAX_STARTUP_RECORD_CHARS:
            return False
    return True


def _record_is_bounded(values):
    """Bound retained callback metadata without rendering broker objects."""
    stack = [(value, 0) for value in values]
    chars = 0
    items = 0
    while stack:
        value, depth = stack.pop()
        items += 1
        if items > 512 or depth > 4:
            return False
        if value is None or type(value) in (bool, int, float) or isinstance(value, (Decimal, date, datetime, time)):
            continue
        if isinstance(value, Enum):
            stack.append((value.value, depth + 1))
            continue
        if isinstance(value, bytes):
            chars += len(value)
            if chars > _MAX_STARTUP_RECORD_CHARS:
                return False
            continue
        if isinstance(value, str):
            chars += len(value)
            if chars > _MAX_STARTUP_RECORD_CHARS:
                return False
            continue
        if is_dataclass(value) and not isinstance(value, type):
            stack.extend((getattr(value, field.name), depth + 1) for field in fields(value))
            continue
        if (type(value).__module__ == 'ib_async.order'
                and type(value).__name__.endswith('Condition')
                and hasattr(value, '__dict__')):
            stack.extend((item, depth + 1) for item in vars(value).values())
            continue
        if isinstance(value, dict):
            if len(value) > _MAX_STARTUP_RECORD_ITEMS:
                return False
            stack.extend((item, depth + 1) for pair in value.items() for item in pair)
            continue
        if isinstance(value, (list, tuple, set, frozenset)):
            if len(value) > _MAX_STARTUP_RECORD_ITEMS:
                return False
            stack.extend((item, depth + 1) for item in value)
            continue
        return False
    return True


def _proto_is_bounded(proto):
    """Bound startup protobuf structure before ib_async builds cache records."""
    stack = [(proto, 0)]
    chars = 0
    items = 0

    def scalar_is_bounded(descriptor, value):
        nonlocal chars
        if descriptor.type == descriptor.TYPE_STRING:
            chars += len(value)
            return chars <= _MAX_STARTUP_RECORD_CHARS
        if descriptor.type in (descriptor.TYPE_FLOAT, descriptor.TYPE_DOUBLE):
            return math.isfinite(value)
        return True

    while stack:
        value, depth = stack.pop()
        items += 1
        if items > 512 or depth > 4:
            return False
        for descriptor, field_value in value.ListFields():
            if descriptor.is_repeated:
                if len(field_value) > _MAX_STARTUP_RECORD_ITEMS:
                    return False
                if descriptor.message_type is not None:
                    stack.extend((item, depth + 1) for item in field_value)
                elif not all(scalar_is_bounded(descriptor, item) for item in field_value):
                    return False
            elif descriptor.message_type is not None:
                stack.append((field_value, depth + 1))
            elif not scalar_is_bounded(descriptor, field_value):
                return False
    return True


@contextmanager
def guard_startup_sync(broker, *, is_current=lambda: True):
    """Guard one connection attempt and restore only hooks owned by it."""
    state = {'failed': False, 'emitted': False}
    installed = []
    proto_guard = None
    callback_counts = {}
    total_callbacks = 0
    callback_budget_lock = threading.Lock()
    original_event = broker.connectedEvent

    def checked_emit(*args):
        if state['failed'] or not is_current():
            raise ConnectionError('Broker startup synchronization failed')
        state['emitted'] = True
        return original_event.emit(*args)

    class GuardedConnectedEvent:
        def __getattr__(self, name):
            return getattr(original_event, name)

        def emit(self, *args):
            return checked_emit(*args)

    guarded_event = GuardedConnectedEvent()

    def watch(task):
        if task.cancelled():
            state['failed'] = True
        else:
            try:
                state['failed'] |= task.exception() is not None
            except BaseException:
                state['failed'] = True

    try:
        wrapper = broker.wrapper
        for name, limit in _STARTUP_CALLBACK_LIMITS.items():
            original = getattr(wrapper, name)
            old = wrapper.__dict__.get(name, _MISSING)

            def bounded_callback(*args, _name=name, _limit=limit, _original=original, **kwargs):
                nonlocal total_callbacks
                try:
                    bounded = _record_is_bounded((*args, *kwargs.values()))
                except Exception:
                    state['failed'] = True
                    return None
                # Broker callbacks usually arrive on the asyncio loop, but
                # the wrapper can also be called by another dispatch thread.
                # Reserve budget and mutate ib_async's shared caches under one
                # lock so concurrent arrivals cannot exceed either limit.
                with callback_budget_lock:
                    if state['failed']:
                        return None
                    count = callback_counts.get(_name, 0)
                    if count >= _limit or total_callbacks >= _MAX_STARTUP_CALLBACKS or not bounded:
                        state['failed'] = True
                        return None
                    callback_counts[_name] = count + 1
                    total_callbacks += 1
                    try:
                        return _original(*args, **kwargs)
                    except BaseException:
                        state['failed'] = True
                        raise

            setattr(wrapper, name, bounded_callback)
            installed.append((wrapper, name, old, bounded_callback))

        decoder = broker.client.decoder
        proto_guard = ProtobufDecoderGuard(
            decoder,
            tuple(_STARTUP_DECODER_CALLBACKS),
            validators={message_id: _proto_is_bounded for message_id in _STARTUP_DECODER_CALLBACKS},
            max_payload_bytes={message_id: _MAX_STARTUP_RECORD_CHARS for message_id in _STARTUP_DECODER_CALLBACKS},
            on_failure=lambda _message_id: state.__setitem__('failed', True),
        )

        for name in _REQUESTS:
            original = getattr(broker, name)
            old = broker.__dict__.get(name, _MISSING)
            def guarded(*args, _original=original, **kwargs):
                try:
                    task = asyncio.ensure_future(_original(*args, **kwargs))
                except BaseException:
                    state['failed'] = True
                    raise
                task.add_done_callback(watch)
                return task
            setattr(broker, name, guarded)
            installed.append((broker, name, old, guarded))
        broker.connectedEvent = guarded_event
        try:
            yield state
        except Exception:
            if state['failed']:
                raise ConnectionError('Broker startup synchronization failed') from None
            raise
        if (state['failed'] or not state['emitted'] or not is_current()
                or broker.connectedEvent is not guarded_event
                or any(getattr(owner, name) is not hook
                       for owner, name, _, hook in installed)
                or proto_guard is None or not proto_guard.intact()):
            raise ConnectionError('Broker startup synchronization failed')
    finally:
        if broker.connectedEvent is guarded_event:
            broker.connectedEvent = original_event
        for owner, name, old, hook in installed:
            if getattr(owner, name, None) is hook:
                if old is _MISSING:
                    delattr(owner, name)
                else:
                    setattr(owner, name, old)
        if proto_guard is not None:
            proto_guard.restore()
