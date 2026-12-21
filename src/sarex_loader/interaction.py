"""Optional, run-local interaction channel. Console runs do not depend on Qt."""

from contextlib import contextmanager
from contextvars import ContextVar

current = ContextVar('sarex_interaction', default=None)


@contextmanager
def connected(channel):
    token = current.set(channel)
    try:
        yield
    finally:
        current.reset(token)


def stopping():
    channel = current.get()
    return channel is not None and channel.cancelled.is_set()


def progress(stage, done=0, total=0, *, safe_point=False):
    if (channel := current.get()) is not None:
        if safe_point and stopping():
            raise KeyboardInterrupt
        channel.progress(stage, done, total or 0)
