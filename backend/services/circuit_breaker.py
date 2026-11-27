# -*- coding: utf-8 -*-
"""
Circuit breaker for upstream data sources.

States:
- CLOSED: normal operation.
- OPEN: short-circuits calls until the recovery timeout elapses.
- HALF_OPEN: allow a probe call; success closes the circuit, failure re-opens.
"""

from __future__ import annotations

import time
import math
import os
from dataclasses import dataclass
from threading import RLock
from typing import Dict, Optional, Any

from backend.utils.quote import safe_float, safe_int


CLOSED = "CLOSED"
OPEN = "OPEN"
HALF_OPEN = "HALF_OPEN"

_LEGACY_PROBE = object()


@dataclass
class _CircuitState:
    state: str = CLOSED
    failures: int = 0
    last_failure_ts: float = 0.0  # 单调钟读数（进程内区间计时，非 epoch）
    opened_at_ts: float = 0.0     # 单调钟读数（进程内区间计时，非 epoch）
    half_open_successes: int = 0
    probe: object | None = None


class _CircuitCall:
    def __init__(self, breaker: CircuitBreaker, source: str, state: _CircuitState) -> None:
        self._breaker = breaker
        self._source = source
        self._state = state
        self._finished = False

    def finish(self, success: bool | None = None) -> None:
        """Settle the call. An inconclusive probe restarts the cooldown."""
        breaker = self._breaker
        with breaker._lock:
            if self._finished:
                return
            self._finished = True
            state = breaker._states.get(self._source)
            if state is not self._state:
                return
            if state.state == HALF_OPEN and state.probe is not self:
                return
            breaker._record_result(self._source, state, success)


class CircuitBreaker:
    """
    Simple circuit breaker to guard unstable sources.

    Parameters:
        failure_threshold: consecutive failures before opening the circuit.
        recovery_timeout: seconds to wait before allowing a HALF_OPEN probe.
        half_open_success_threshold: number of successful probes required to close.
    """

    def __init__(
        self,
        failure_threshold: int = 3,
        recovery_timeout: float = 300.0,
        half_open_success_threshold: int = 1,
        source_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        self.failure_threshold = max(1, safe_int(failure_threshold, 3))
        parsed_recovery_timeout = safe_float(recovery_timeout)
        if parsed_recovery_timeout is None:
            parsed_recovery_timeout = 300.0
        self.recovery_timeout = (
            max(0.1, parsed_recovery_timeout)
            if math.isfinite(parsed_recovery_timeout)
            else 300.0
        )
        self.half_open_success_threshold = max(1, safe_int(half_open_success_threshold, 1))
        self._states: Dict[str, _CircuitState] = {}
        self._lock = RLock()
        self._source_overrides = source_overrides or {}

    # -----------------------------
    # Public API
    # -----------------------------
    def can_call(self, source: str) -> bool:
        """Reserve a call for callers using record_success/record_failure."""
        with self._lock:
            state = self._admit(source)
            if state is None:
                return False
            if state.state == HALF_OPEN:
                state.probe = _LEGACY_PROBE
            return True

    def acquire_call(self, source: str) -> _CircuitCall | None:
        """Reserve a call whose result is tied to this circuit state."""
        with self._lock:
            state = self._admit(source)
            if state is None:
                return None
            call = _CircuitCall(self, source, state)
            if state.state == HALF_OPEN:
                state.probe = call
            return call

    def _admit(self, source: str) -> _CircuitState | None:
        state = self._states.setdefault(source, _CircuitState())
        if not self._can_call_snapshot(state, time.monotonic(), source):
            return None
        if state.state == OPEN:
            state.state = HALF_OPEN
        return state

    def record_failure(self, source: str) -> None:
        """Increment failure count and open the circuit when threshold is reached."""
        with self._lock:
            state = self._states.setdefault(source, _CircuitState())
            if state.state != HALF_OPEN or state.probe is _LEGACY_PROBE:
                self._record_result(source, state, False)

    def record_success(self, source: str) -> None:
        """
        Reset counters on success. In HALF_OPEN we wait for the configured number
        of probe successes before fully closing.
        """
        with self._lock:
            state = self._states.setdefault(source, _CircuitState())
            if state.state != HALF_OPEN or state.probe is _LEGACY_PROBE:
                self._record_result(source, state, True)

    def _record_result(self, source: str, state: _CircuitState, success: bool | None) -> None:
        if success is True:
            if state.state == HALF_OPEN:
                state.probe = None
                state.half_open_successes += 1
                if state.half_open_successes >= self.half_open_success_threshold:
                    self._states[source] = _CircuitState()
            elif state.state == CLOSED:
                state.failures = 0
                state.last_failure_ts = 0.0
            return

        if success is None and state.state != HALF_OPEN:
            return
        now = time.monotonic()
        state.failures += 1
        if state.state != CLOSED or state.failures >= self._get_failure_threshold(source):
            self._states[source] = _CircuitState(
                state=OPEN, failures=state.failures, last_failure_ts=now, opened_at_ts=now,
            )
        else:
            state.last_failure_ts = now

    def reset(self, source: Optional[str] = None) -> None:
        """Reset one source or all sources to CLOSED."""
        with self._lock:
            if source is None:
                self._states.clear()
            else:
                self._states[source] = _CircuitState()

    def get_state(self, source: str) -> Dict[str, Any]:
        """Return a snapshot of the circuit state for diagnostics."""
        with self._lock:
            state = self._states.get(source, _CircuitState())
            now = time.monotonic()

            cooldown_remaining = 0.0
            recovery_timeout = self._get_recovery_timeout(source)
            if state.state == OPEN:
                elapsed = now - state.opened_at_ts
                cooldown_remaining = max(0.0, recovery_timeout - elapsed)

            return {
                "state": state.state,
                "failures": state.failures,
                "last_failure_ts": state.last_failure_ts,
                "opened_at_ts": state.opened_at_ts,
                "half_open_successes": state.half_open_successes,
                "cooldown_remaining": round(cooldown_remaining, 2),
                "failure_threshold": self._get_failure_threshold(source),
                "recovery_timeout": recovery_timeout,
                "can_call": self._can_call_snapshot(state, now, source),
            }

    # -----------------------------
    # Internal helpers
    # -----------------------------
    def _can_call_snapshot(self, state: _CircuitState, now: float, source: str) -> bool:
        if state.state == OPEN:
            return (now - state.opened_at_ts) >= self._get_recovery_timeout(source)
        return state.probe is None

    def _normalize_source(self, source: str) -> str:
        return "".join(ch if ch.isalnum() else "_" for ch in source.upper())

    def _get_override(self, source: str, key: str) -> Optional[Any]:
        override = self._source_overrides.get(source, {})
        if key in override:
            return override.get(key)
        return None

    def _get_failure_threshold(self, source: str) -> int:
        override = self._get_override(source, "failure_threshold")
        if override is not None:
            try:
                return max(1, safe_int(override, self.failure_threshold) or self.failure_threshold)
            except Exception:
                pass
        env_key = f"CB_{self._normalize_source(source)}_FAILURE_THRESHOLD"
        env_val = os.getenv(env_key)
        if env_val:
            try:
                return max(1, safe_int(env_val, self.failure_threshold) or self.failure_threshold)
            except Exception:
                pass
        return self.failure_threshold

    def _get_recovery_timeout(self, source: str) -> float:
        override = self._get_override(source, "recovery_timeout")
        if override is not None:
            try:
                parsed = safe_float(override)
                if parsed is not None:
                    return max(0.1, parsed)
            except Exception:
                pass
        env_key = f"CB_{self._normalize_source(source)}_RECOVERY_TIMEOUT"
        env_val = os.getenv(env_key)
        if env_val:
            try:
                parsed = safe_float(env_val)
                if parsed is not None:
                    return max(0.1, parsed)
            except Exception:
                pass
        return self.recovery_timeout
