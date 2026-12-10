"""Stop conditions for the R2C cloud adapter main loop.

The only source is the ``--stop-condition`` CLI flag, a JSON object::

    --stop-condition '{"max_iter_num": 100, "max_run_time": 600}'

``max_iter_num`` caps the number of processed observations; ``max_run_time``
caps the wall-clock seconds of the main loop. ``None`` (absent) means unlimited.
The cloud config's ``stop_condition`` key is intentionally not read.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

_KNOWN_KEYS = frozenset({"max_iter_num", "max_run_time"})


def _non_negative_int(value: Any, name: str) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"stop_condition.{name} must be a non-negative integer, got {value!r}")
    return value


def _non_negative_float(value: Any, name: str) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError(f"stop_condition.{name} must be a non-negative number, got {value!r}")
    return float(value)


@dataclass(frozen=True)
class StopCondition:
    """Limits for the adapter main loop; ``None`` means unlimited."""

    max_iter_num: Optional[int] = None
    max_run_time: Optional[float] = None

    @property
    def unlimited(self) -> bool:
        return self.max_iter_num is None and self.max_run_time is None

    def describe(self) -> str:
        """Short human-readable description, used in startup logs."""
        if self.unlimited:
            return "none"
        parts = []
        if self.max_iter_num is not None:
            parts.append(f"max_iter_num={self.max_iter_num}")
        if self.max_run_time is not None:
            parts.append(f"max_run_time={self.max_run_time}s")
        return ", ".join(parts)

    @classmethod
    def from_mapping(cls, data: Optional[Mapping[str, Any]]) -> "StopCondition":
        if data is None:
            return cls()
        if not isinstance(data, Mapping):
            raise ValueError(f"stop_condition must be a mapping, got {type(data).__name__}")
        unknown = set(data) - _KNOWN_KEYS
        if unknown:
            logger.warning("Ignoring unknown stop_condition keys: %s", sorted(unknown))
        return cls(
            max_iter_num=_non_negative_int(data.get("max_iter_num"), "max_iter_num"),
            max_run_time=_non_negative_float(data.get("max_run_time"), "max_run_time"),
        )

    @classmethod
    def from_cli(cls, cli_json: Optional[str]) -> "StopCondition":
        """Parse the ``--stop-condition`` JSON object (the only source).

        An absent flag means unlimited; invalid JSON or values raise
        ``ValueError`` so the adapter can fail fast at startup.
        """
        if not cli_json:
            return cls()
        try:
            parsed = json.loads(cli_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--stop-condition must be a JSON object: {exc}") from exc
        return cls.from_mapping(parsed)

    def elapsed(self, started: float) -> float:
        return time.monotonic() - started

    def remaining_time(self, started: float) -> Optional[float]:
        if self.max_run_time is None:
            return None
        return self.max_run_time - self.elapsed(started)

    def wait_timeout(self, started: float) -> float:
        """Queue wait bound: at most 1 s, but never past ``max_run_time``."""
        remaining = self.remaining_time(started)
        if remaining is None:
            return 1.0
        return max(0.05, min(1.0, remaining))

    def stop_reason(self, processed: int, started: float) -> Optional[str]:
        """Return why the loop should stop now, or ``None``."""
        if self.max_iter_num is not None and processed >= self.max_iter_num:
            return f"max_iter_num reached ({processed} observations)"
        remaining = self.remaining_time(started)
        if remaining is not None and remaining <= 0:
            return f"max_run_time reached ({self.max_run_time}s)"
        return None
