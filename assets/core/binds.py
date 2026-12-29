"""Trusted in-process channel for sandbox read-only bind mounts.

Sandbox binds are a privilege grant: they re-expose host paths that the
bwrap `--tmpfs` masking in `run` would otherwise hide. Tool arguments are
model-authored JSON and must never be able to carry them, so `SkillsExtension`
delivers binds through this ContextVar instead of an args key.

Security properties:
  - The var is set only inside SkillsExtension, behind the skill trust gate,
    around the exact forwarded call, via `skill_binds(...)`'s try/finally —
    the reset is unconditional in Python (normal return, exception, and
    cancellation all unwind through `finally`).
  - ContextVar storage is task-scoped: concurrent (or future parallel) tool
    calls each see only what was set in their own task's context; nothing
    set here can be forged through a tool call's arguments.
  - The value is always a tuple of (src, dst) string pairs and is read
    immutably by `run`; the empty tuple default means "no binds" is the
    state for every invocation that did not earn one.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Sequence, Tuple

_skill_binds_var: ContextVar[Tuple[Tuple[str, str], ...]] = ContextVar(
    "ask_skill_sandbox_binds", default=()
)


def get_skill_binds() -> Tuple[Tuple[str, str], ...]:
    """Snapshot of the trusted sandbox read-only binds for this invocation."""
    return _skill_binds_var.get()


@contextmanager
def skill_binds(binds: Sequence[Sequence[str]]) -> Iterator[None]:
    """Bind the trusted sandbox read-only binds for exactly one forwarded call.

    The set/reset pair is the discipline: `run` sees a non-empty value only
    during the call that was granted these binds, and sees the previous value
    (normally the empty tuple) again afterwards — even if the forwarded call
    raises. Callers pass `()` explicitly for forwards that must never inherit
    an outer value.
    """
    token = _skill_binds_var.set(tuple((str(src), str(dst)) for src, dst in binds))
    try:
        yield
    finally:
        _skill_binds_var.reset(token)
