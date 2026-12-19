"""Request-local phase durations. The generation thread owns this context."""

from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter

_active = ContextVar("pdf_timings", default=None)


def timed_generation(generate, *args):
    """Collect phase durations for one generation and restore the previous timing context."""
    durations = {}
    token = _active.set(durations)
    try:
        return generate(*args), durations
    finally:
        _active.reset(token)


@contextmanager
def phase(name):
    """Accumulate elapsed milliseconds under a named phase when timing is active."""
    start = perf_counter()
    try:
        yield
    finally:
        durations = _active.get()
        if durations is not None:
            durations[name] = round(
                durations.get(name, 0) + (perf_counter() - start) * 1000, 2
            )


_checkpoint = ContextVar("render_checkpoint", default=None)


@contextmanager
def render_budget(check):
    """Keep the Lambda clock local to this render, including on a warm worker."""
    token = _checkpoint.set(check)
    try:
        yield
    finally:
        _checkpoint.reset(token)


def checkpoint():
    check = _checkpoint.get()
    if check is not None:
        check()
