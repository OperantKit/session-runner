"""Manual session driver for OperantKit.

Wraps :class:`experiment_core.Session` with a callback-style API and
forwards every emitted event to a downstream
:class:`experiment_core.EventSink`.

This package owns *driving* a session from external triggers
(callbacks). Hardware orchestration (HAL polling loops) lives in
``experiment-io``. Persistence (JSONL) lives in ``session-recorder``.
"""

from __future__ import annotations

from .config import SessionConfig
from .resume import ResumeError, resume_metadata, resume_session
from .runner import PhaseSpan, SessionRunner, tee

try:
    from session_runner._version import __version__
except ImportError:
    __version__ = "0.0.0+unknown"
__all__ = [
    "PhaseSpan",
    "ResumeError",
    "SessionConfig",
    "SessionRunner",
    "__version__",
    "resume_metadata",
    "resume_session",
    "tee",
]
