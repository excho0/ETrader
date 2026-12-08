"""Detect startup-request failures swallowed by the pinned ib_async client."""
import asyncio
from contextlib import contextmanager

_REQUESTS = ('reqPositionsAsync', 'reqOpenOrdersAsync', 'reqCompletedOrdersAsync',
             'reqAccountUpdatesAsync', 'reqAccountUpdatesMultiAsync', 'reqExecutionsAsync')
_MISSING = object()


@contextmanager
def guard_startup_sync(broker, *, is_current=lambda: True):
    """Guard one connection attempt and restore only hooks owned by it."""
    state = {'failed': False, 'emitted': False}
    installed = []
    event = broker.connectedEvent
    original_emit = event.emit
    old_emit = event.__dict__.get('emit', _MISSING)

    def checked_emit(*args):
        if state['failed'] or not is_current():
            raise ConnectionError('Broker startup synchronization failed')
        state['emitted'] = True
        return original_emit(*args)

    def watch(task):
        if task.cancelled():
            state['failed'] = True
        else:
            try:
                state['failed'] |= task.exception() is not None
            except BaseException:
                state['failed'] = True

    try:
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
            installed.append((name, old, guarded))
        event.emit = checked_emit
        yield state
        if (state['failed'] or not state['emitted'] or not is_current()
                or broker.connectedEvent is not event or event.emit is not checked_emit
                or any(getattr(broker, name) is not hook for name, _, hook in installed)):
            raise ConnectionError('Broker startup synchronization failed')
    finally:
        if event.emit is checked_emit:
            if old_emit is _MISSING:
                del event.emit
            else:
                event.emit = old_emit
        for name, old, hook in installed:
            if getattr(broker, name, None) is hook:
                if old is _MISSING:
                    delattr(broker, name)
                else:
                    setattr(broker, name, old)
