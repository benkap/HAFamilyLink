"""Independent, bounded location checks. A response is not a new measurement.

Only Google's measurement timestamp can make a fix fresh. We keep the last
accepted fix for diagnostics, but never publish expired coordinates as current.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
import logging
import math
import time
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_point_in_utc_time, async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AUTO_REFRESH_LOCATION, CONF_LOCATION_INTERVAL, CONF_LOCATION_MAX_AGE,
    DEFAULT_LOCATION_INTERVAL, DEFAULT_LOCATION_MAX_AGE, LOGGER_NAME,
)
from .exceptions import AuthenticationError, LocationError, SessionExpiredError

_LOGGER = logging.getLogger(LOGGER_NAME)
CLOCK_SKEW_MS = 5000
FOLLOWUP_SECONDS = 5
MAX_REFRESH_SECONDS = 60


@dataclass
class LocationState:
    """Keep measurement quality separate from the outcome of a refresh request."""

    fix: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    invalid_reason: str | None = None
    refresh_state: str = "idle"
    last_error: str | None = None
    last_attempt: str | None = None
    last_completed: str | None = None
    next_attempt: float = 0


class LocationManager:
    """Own location timers and requests without fetching usage or policy data."""

    def __init__(self, coordinator) -> None:
        self.coordinator = coordinator
        settings = {**coordinator.entry.data, **coordinator.entry.options}
        self.auto_refresh = settings.get(CONF_AUTO_REFRESH_LOCATION, False)
        self.interval = settings.get(CONF_LOCATION_INTERVAL, DEFAULT_LOCATION_INTERVAL)
        self.max_age = settings.get(CONF_LOCATION_MAX_AGE, DEFAULT_LOCATION_MAX_AGE)
        self.states: dict[str, LocationState] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self._cancel_interval = None
        self._cancel_expiry = None
        self._closed = False

    @property
    def children(self) -> dict[str, dict]:
        return {row["child_id"]: row for row in
                (self.coordinator.data or {}).get("children_data", [])}

    def state(self, child_id: str) -> LocationState:
        return self.states.setdefault(child_id, LocationState())

    def quality(self, child_id: str) -> str:
        state = self.state(child_id)
        if state.invalid_reason:
            return "no_location" if state.invalid_reason == "no_location_report" else "invalid"
        if not state.fix:
            return "no_location"
        age = time.time() * 1000 - state.fix["timestamp"]
        return "fresh" if -CLOCK_SKEW_MS <= age < self.max_age * 1000 else "stale"

    def current(self, child_id: str) -> dict:
        return self.state(child_id).fix if child_id in self.children and self.quality(child_id) == "fresh" else {}

    def attributes(self, child_id: str) -> dict:
        state = self.state(child_id)
        return {
            **state.metadata,
            "child_id": child_id,
            "location_quality": self.quality(child_id),
            "refresh_state": state.refresh_state,
            "last_error": state.last_error,
            "invalid_reason": state.invalid_reason,
            "last_refresh_attempt": state.last_attempt,
            "last_refresh_completed": state.last_completed,
            "location_timestamp": state.fix.get("timestamp_iso"),
            "source_device_id": state.fix.get("source_device_id"),
            "last_known_latitude": state.fix.get("latitude"),
            "last_known_longitude": state.fix.get("longitude"),
            "last_known_accuracy": state.fix.get("accuracy"),
        }

    @callback
    def start(self) -> None:
        """Start once the parent has discovered the children and their devices."""
        self._cancel_interval = async_track_time_interval(
            self.coordinator.hass, self._tick, timedelta(seconds=self.interval)
        )
        self._tick()

    @callback
    def _tick(self, _now=None) -> None:
        if self._closed or not self.coordinator._location_tracking_enabled:
            return
        for child_id in self.children:
            if child_id not in self.tasks:
                self._start_task(child_id, manual=False)

    def _start_task(self, child_id: str, *, manual: bool) -> asyncio.Task:
        task = self.coordinator.hass.async_create_background_task(
            self._run(child_id, manual=manual), "Family Link location check"
        )
        self.tasks[child_id] = task
        return task

    async def refresh(self, child_id: str) -> None:
        """A manual request either confirms a new fix or reports a clear failure."""
        if self._closed or not self.coordinator._location_tracking_enabled:
            raise LocationError("location_tracking_disabled")
        if child_id not in self.children:
            raise LocationError("unknown_child")
        if child_id in self.tasks:
            raise LocationError("refresh_in_progress")
        await self._start_task(child_id, manual=True)

    def _accept(self, child_id: str, result: dict) -> None:
        """Validate the source, coordinates and measurement time before publishing."""
        state = self.state(child_id)
        state.metadata = {f"google_{key}": result.get(key) for key in
                          ("availability", "refresh_status", "reachability")}
        try:
            if result.get("availability") != 1:
                raise LocationError("no_location_report" if result.get("availability") == 2 else "location_unavailable")
            source = result.get("source_device_id")
            devices = {d["id"]: d for d in self.children[child_id].get("devices", [])}
            if not isinstance(source, str) or source not in devices:
                raise LocationError("unknown_source")
            stamp = int(result["timestamp"])
            if any(isinstance(result.get(key), bool) for key in ("latitude", "longitude", "accuracy")):
                raise LocationError("invalid_coordinates")
            lat, lon, accuracy = (float(result[k]) for k in ("latitude", "longitude", "accuracy"))
            if not all(math.isfinite(v) for v in (lat, lon, accuracy)) or not (
                -90 <= lat <= 90 and -180 <= lon <= 180 and accuracy >= 0
            ):
                raise LocationError("invalid_coordinates")
            if stamp <= 0 or stamp > time.time() * 1000 + CLOCK_SKEW_MS:
                raise LocationError("invalid_timestamp")
            # A source switch must not move the child's last accepted fix backwards.
            if stamp < state.fix.get("timestamp", 0):
                raise LocationError("timestamp_regressed")
            if (stamp == state.fix.get("timestamp") and
                    (lat, lon) != (state.fix.get("latitude"), state.fix.get("longitude"))):
                raise LocationError("conflicting_measurement")
            normalized = dict(result, latitude=lat, longitude=lon, accuracy=accuracy,
                              timestamp=stamp, source_device_name=devices[source].get("name"))
            normalized["timestamp_iso"] = dt_util.utc_from_timestamp(stamp / 1000).isoformat()
            state.fix = normalized
            state.invalid_reason = None
        except (KeyError, TypeError, ValueError, OverflowError, LocationError) as err:
            state.invalid_reason = err.code if isinstance(err, LocationError) else "invalid_measurement"
            if result.get("timestamp") is None and result.get("availability") == 1:
                state.invalid_reason = "missing_timestamp"

    def _publish(self) -> None:
        """Expire fixes on time, even when the polling interval is much longer."""
        if self._cancel_expiry:
            self._cancel_expiry()
            self._cancel_expiry = None
        now = time.time()
        expires = [s.fix["timestamp"] / 1000 + self.max_age for s in self.states.values()
                   if s.fix and s.fix["timestamp"] / 1000 + self.max_age > now]
        if expires and not self._closed:
            self._cancel_expiry = async_track_point_in_utc_time(
                self.coordinator.hass, self._expire, dt_util.utc_from_timestamp(min(expires))
            )
        self.coordinator.async_update_listeners()

    @callback
    def _expire(self, _now) -> None:
        self._publish()

    async def _read(self, child_id: str, mode: str) -> dict:
        return await self.coordinator.client.async_get_location(account_id=child_id, mode=mode)

    async def _check(self, child_id: str, *, manual: bool) -> None:
        """Read the cache, request one fix if needed, then watch its timestamp."""
        state = self.state(child_id)
        result = await self._read(child_id, "DO_NOT_REFRESH")
        self._accept(child_id, result)
        self._publish()
        if not manual and (self.quality(child_id) == "fresh" or not self.auto_refresh):
            return
        baseline = state.fix.get("timestamp", 0)
        # NORMAL can accept Google's five-minute cache. FORCE respects stricter ages.
        try:
            google_age = float(result.get("freshness_threshold_ms") or 300000)
            if not math.isfinite(google_age) or google_age <= 0:
                raise ValueError
        except (ValueError, TypeError):
            google_age = 300000
        mode = "FORCE" if manual or self.max_age * 1000 < google_age else "NORMAL"
        state.refresh_state = "refreshing"
        state.last_attempt = dt_util.utcnow().isoformat()
        self._publish()
        requested_at = time.time() * 1000
        result = await self._read(child_id, mode)
        try:
            minimum = float(result.get("min_success_timestamp") or requested_at)
            timeout = float(result.get("refresh_timeout_ms") or 40000) / 1000
            if not math.isfinite(minimum) or not math.isfinite(timeout) or timeout <= 0:
                raise ValueError
        except (TypeError, ValueError):
            raise LocationError("invalid_refresh_session") from None
        deadline = time.monotonic() + min(timeout, MAX_REFRESH_SECONDS)
        while True:
            self._accept(child_id, result)
            self._publish()
            reason = {2: "quota_exhausted", 4: "no_capable_device"}.get(result.get("refresh_status"))
            if reason:
                raise LocationError(reason, retry_after=300)
            if result.get("availability") == 3:
                raise LocationError("missing_consent", retry_after=300)
            if result.get("reachability") == 1:
                raise LocationError("device_unreachable", retry_after=300)
            if (self.quality(child_id) == "fresh"
                    and state.fix["timestamp"] > baseline
                    and state.fix["timestamp"] >= minimum - CLOCK_SKEW_MS
                    and (mode != "FORCE" or state.fix["timestamp"] >= requested_at - CLOCK_SKEW_MS)):
                state.refresh_state = "succeeded"
                state.last_completed = dt_util.utcnow().isoformat()
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LocationError("no_new_fix", retry_after=300)
            await asyncio.sleep(min(FOLLOWUP_SECONDS, remaining))
            result = await self._read(child_id, "DO_NOT_REFRESH")

    async def _run(self, child_id: str, *, manual: bool) -> None:
        """Apply one deadline and cooldown boundary to scheduled and manual work."""
        state = self.state(child_id)
        previous_timestamp = state.fix.get("timestamp", 0)
        try:
            # Let _start_task register the task even on HA versions that start it eagerly.
            await asyncio.sleep(0)
            if time.monotonic() < state.next_attempt:
                raise LocationError("cooldown")
            async with asyncio.timeout(MAX_REFRESH_SECONDS):
                await self._check(child_id, manual=manual)
            if (state.last_error and self.quality(child_id) == "fresh"
                    and state.fix["timestamp"] > previous_timestamp):
                _LOGGER.info("Family Link location recovered")
                state.last_error = None
                if state.refresh_state == "failed":
                    state.refresh_state = "idle"
        except (LocationError, AuthenticationError, SessionExpiredError, TimeoutError) as err:
            code = err.code if isinstance(err, LocationError) else (
                "auth_expired" if isinstance(err, (AuthenticationError, SessionExpiredError)) else "request_timeout"
            )
            if code != "cooldown":
                if not state.last_error:
                    _LOGGER.warning("Family Link location check failed: %s", code)
                state.last_error = code
                state.refresh_state = "failed"
                state.next_attempt = time.monotonic() + max(300, getattr(err, "retry_after", 0))
                if isinstance(err, (AuthenticationError, SessionExpiredError)):
                    await self.coordinator._create_auth_notification()
            if manual:
                raise LocationError(code) from None
        finally:
            self.tasks.pop(child_id, None)
            self._publish()

    async def async_cleanup(self) -> None:
        self._closed = True
        if self._cancel_interval:
            self._cancel_interval()
        if self._cancel_expiry:
            self._cancel_expiry()
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
