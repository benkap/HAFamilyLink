"""Data update coordinator for Google Family Link integration."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .client.api import FamilyLinkClient
from .const import (
	CONF_ENABLE_LOCATION_TRACKING,
	CONF_UPDATE_INTERVAL,
	DEFAULT_UPDATE_INTERVAL,
	DEVICE_LOCK_ACTION,
	DOMAIN,
	LOGGER_NAME,
)
from .exceptions import FamilyLinkException, SessionExpiredError
from .location import LocationManager
from .schedules import describe_effective_window, effective_bedtime_window_source

_LOGGER = logging.getLogger(LOGGER_NAME)

BONUS_TRACKING_STORAGE_VERSION = 1
CACHE_MAX_AGE = timedelta(minutes=15)


def _fresh_day_read(read_at: datetime | None, now: datetime) -> bool:
	if read_at is None or read_at.date() != now.date():
		return False
	age = dt_util.as_utc(now) - dt_util.as_utc(read_at)
	return timedelta(0) <= age < CACHE_MAX_AGE


def _counter_value(value: Any) -> float | None:
	"""Return a usable non-negative usage counter."""
	if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
		return float(value)
	return None


def _derive_bonus_tracking(
	time_data: dict[str, Any],
	usage_data: dict[str, Any],
	previous: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
	"""Derive remaining bonus minutes from usage deltas for one device.

	Google exposes the granted duration and a stable override ID, but no verified
	decrementing bonus counter. Position 20 supplies the applied-quota usage
	counter; appsandusage supplies an independent attributed-usage counter. The
	larger valid delta avoids understating usage when one endpoint refreshes late.
	"""
	override_id = time_data.get("bonus_override_id")
	granted = _counter_value(time_data.get("bonus_minutes"))
	if not isinstance(override_id, str) or not override_id or not granted:
		return None, {
			"bonus_granted_minutes": 0,
			"bonus_remaining_minutes": 0,
			"bonus_remaining_quality": "inactive",
			"bonus_remaining_source": "none",
			"bonus_observation_count": 0,
		}

	applied = _counter_value(time_data.get("used_minutes"))
	app_counter = None
	if usage_data.get("session_count", 0) > 0:
		app_counter = _counter_value(usage_data.get("app_attributed_minutes"))
	usage_date = str(usage_data.get("date") or "")

	if (
		not previous
		or previous.get("override_id") != override_id
		or _counter_value(previous.get("granted_minutes")) != granted
	):
		tracking = {
			"override_id": override_id,
			"granted_minutes": granted,
			"remaining_base_minutes": granted,
			"remaining_minutes": granted,
			"applied_baseline": applied,
			"app_baseline": app_counter,
			"usage_date": usage_date,
			"observation_count": 1,
		}
		return tracking, {
			"bonus_granted_minutes": granted,
			"bonus_remaining_minutes": granted,
			"bonus_remaining_quality": "initializing",
			"bonus_remaining_source": "baseline",
			"bonus_observation_count": 1,
		}

	tracking = dict(previous)
	tracking["granted_minutes"] = granted
	tracking["observation_count"] = min(
		2,
		int(tracking.get("observation_count", 1)) + 1,
	)
	previous_remaining = _counter_value(tracking.get("remaining_minutes"))
	if previous_remaining is None:
		previous_remaining = granted

	# Both counters roll over at the child's local day boundary. Preserve the
	# already-derived balance and begin a fresh delta segment instead of
	# interpreting the reset as negative usage.
	applied_baseline_before_rollover = _counter_value(tracking.get("applied_baseline"))
	applied_counter_reset = (
		applied is not None
		and applied_baseline_before_rollover is not None
		and applied < applied_baseline_before_rollover
	)
	if (
		usage_date
		and tracking.get("usage_date")
		and usage_date != tracking.get("usage_date")
	) or applied_counter_reset:
		tracking.update(
			{
				"remaining_base_minutes": previous_remaining,
				"applied_baseline": applied,
				"app_baseline": app_counter,
				"usage_date": usage_date,
			}
		)
	else:
		tracking["usage_date"] = usage_date or tracking.get("usage_date", "")

	# A source that was unavailable at bonus start joins from its first usable
	# observation; it must not consume usage accumulated before its baseline.
	if tracking.get("applied_baseline") is None and applied is not None:
		tracking["applied_baseline"] = applied
	if tracking.get("app_baseline") is None and app_counter is not None:
		tracking["app_baseline"] = app_counter

	deltas: dict[str, float] = {}
	applied_baseline = _counter_value(tracking.get("applied_baseline"))
	app_baseline = _counter_value(tracking.get("app_baseline"))
	if applied is not None and applied_baseline is not None and applied >= applied_baseline:
		deltas["applied_time_limits"] = applied - applied_baseline
	if app_counter is not None and app_baseline is not None and app_counter >= app_baseline:
		deltas["appsandusage"] = app_counter - app_baseline

	base_remaining = _counter_value(tracking.get("remaining_base_minutes"))
	if base_remaining is None:
		base_remaining = granted
	if deltas:
		used_delta = max(deltas.values())
		remaining = max(0.0, min(granted, base_remaining - used_delta))
		source = max(deltas, key=deltas.get)
		quality = "estimated" if tracking["observation_count"] >= 2 else "initializing"
	else:
		remaining = previous_remaining
		source = "none"
		quality = "unavailable"

	tracking["remaining_minutes"] = remaining
	return tracking, {
		"bonus_granted_minutes": granted,
		"bonus_remaining_minutes": remaining,
		"bonus_remaining_quality": quality,
		"bonus_remaining_source": source,
		"bonus_observation_count": tracking["observation_count"],
	}


def _summarize_boolean_values(values: list[Any]) -> str:
	"""Summarize a per-device boolean policy dimension."""
	if not values or not all(isinstance(value, bool) for value in values):
		return "unknown"
	if all(values):
		return "all_enabled"
	if not any(values):
		return "all_disabled"
	return "mixed"


def _summarize_policy_values(values: list[Any]) -> dict[str, Any]:
	"""Summarize whether a per-device policy value is uniform."""
	if not values or any(value is None for value in values):
		return {"state": "unknown", "value": None}

	first_value = values[0]
	if all(value == first_value for value in values[1:]):
		return {"state": "uniform", "value": first_value}
	return {"state": "mixed", "value": None}


def _today_schedule_slot(
	schedule: list[dict[str, Any]] | None,
	schedule_today: int | None,
) -> dict[str, Any] | None:
	"""Return the recurring schedule slot for the current Google weekday."""
	if not isinstance(schedule, list) or not isinstance(schedule_today, int):
		return None
	return next(
		(
			slot
			for slot in schedule
			if isinstance(slot, dict) and slot.get("day") == schedule_today
		),
		None,
	)


def _build_device_usage_data(
	devices: list[dict[str, Any]],
	devices_time_data: dict[str, dict[str, Any]],
	screen_time: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
	"""Merge native per-device totals with app-session attribution."""
	device_breakdown = screen_time.get("device_breakdown", {}) if screen_time else {}
	if not isinstance(device_breakdown, dict):
		device_breakdown = {}
	usage_date = screen_time.get("date") if screen_time else None
	result: dict[str, dict[str, Any]] = {}

	for device in devices:
		device_id = device.get("id")
		if not isinstance(device_id, str) or not device_id:
			continue

		time_data = devices_time_data.get(device_id, {})
		app_usage = device_breakdown.get(device_id, {})
		app_seconds = app_usage.get("total_seconds", 0)
		if not isinstance(app_seconds, (int, float)) or isinstance(app_seconds, bool):
			app_seconds = 0
		session_count = app_usage.get("session_count", 0)
		if not isinstance(session_count, int) or isinstance(session_count, bool):
			session_count = 0

		applied_minutes = time_data.get("used_minutes")
		if isinstance(applied_minutes, (int, float)) and not isinstance(applied_minutes, bool):
			total_minutes = applied_minutes
			total_source = "applied_time_limits"
		elif app_usage:
			total_minutes = round(app_seconds / 60, 1)
			total_source = "app_usage_sessions"
		else:
			total_minutes = None
			total_source = "unavailable"

		if session_count > 0:
			attribution_status = "reported"
		elif isinstance(total_minutes, (int, float)) and total_minutes > 0:
			attribution_status = "pending"
		elif total_minutes == 0:
			attribution_status = "none"
		else:
			attribution_status = "unknown"

		result[device_id] = {
			"total_minutes": total_minutes,
			"total_source": total_source,
			"app_attributed_seconds": app_seconds,
			"app_attributed_minutes": round(app_seconds / 60, 1),
			"attribution_status": attribution_status,
			"session_count": session_count,
			"app_breakdown": app_usage.get("app_breakdown", {}),
			"date": app_usage.get("date", usage_date),
		}

	return result


def _build_device_policy_state(
	devices: list[dict[str, Any]],
	devices_time_data: dict[str, dict[str, Any]],
	*,
	bedtime_enabled: bool | None,
	school_time_enabled: bool | None,
	daily_limit_schedule: list[dict[str, Any]] | None,
	schedule_today: int | None,
) -> dict[str, Any]:
	"""Describe uniform, mixed, and overridden policy across devices."""
	device_rows: list[dict[str, Any]] = []
	for device in devices:
		device_id = device.get("id")
		if not isinstance(device_id, str) or not device_id:
			continue

		time_data = devices_time_data.get(device_id)
		if not isinstance(time_data, dict):
			time_data = {}
		device_rows.append(
			{
				"device_id": device_id,
				"device_name": device.get("name", "Unknown Device"),
				"daily_limit_enabled": time_data.get("daily_limit_enabled"),
				"daily_limit_minutes": time_data.get("daily_limit_minutes"),
				"bedtime_enabled_today": (
					time_data.get("bedtime_window") is not None
					if "bedtime_window" in time_data
					else None
				),
				"bedtime_window": (
					time_data.get("bedtime_window_label") or "disabled"
					if "bedtime_window" in time_data
					else None
				),
				"bedtime_window_differs_from_weekly": time_data.get(
					"bedtime_window_differs_from_weekly"
				),
				"bedtime_active": time_data.get("bedtime_active"),
				"school_time_enabled_today": (
					time_data.get("schooltime_window") is not None
					if "schooltime_window" in time_data
					else None
				),
				"school_time_window": (
					time_data.get("schooltime_window") or "disabled"
					if "schooltime_window" in time_data
					else None
				),
				"school_time_active": time_data.get("schooltime_active"),
			}
		)

	dimensions = {
		"daily_limit_enabled": {
			"state": _summarize_boolean_values(
				[row["daily_limit_enabled"] for row in device_rows]
			)
		},
		"daily_limit_minutes": _summarize_policy_values(
			[row["daily_limit_minutes"] for row in device_rows]
		),
		"bedtime_enabled_today": {
			"state": _summarize_boolean_values(
				[row["bedtime_enabled_today"] for row in device_rows]
			)
		},
		"bedtime_window": _summarize_policy_values(
			[row["bedtime_window"] for row in device_rows]
		),
		"school_time_enabled_today": {
			"state": _summarize_boolean_values(
				[row["school_time_enabled_today"] for row in device_rows]
			)
		},
		"school_time_window": _summarize_policy_values(
			[row["school_time_window"] for row in device_rows]
		),
	}

	configured_effective_differences: list[str] = []
	for dimension, configured_value in (
		("bedtime_enabled_today", bedtime_enabled),
		("school_time_enabled_today", school_time_enabled),
	):
		effective_state = dimensions[dimension]["state"]
		if isinstance(configured_value, bool) and effective_state in {
			"all_enabled",
			"all_disabled",
		}:
			effective_value = effective_state == "all_enabled"
			if configured_value != effective_value:
				configured_effective_differences.append(dimension)
	if any(row.get("bedtime_window_differs_from_weekly") is True for row in device_rows):
		configured_effective_differences.append("bedtime_window")

	daily_slot = _today_schedule_slot(daily_limit_schedule, schedule_today)
	configured_daily_enabled = None
	configured_daily_minutes = None
	if daily_slot:
		configured_daily_enabled = daily_slot.get("enabled")
		effective_daily_state = dimensions["daily_limit_enabled"]["state"]
		if isinstance(configured_daily_enabled, bool) and effective_daily_state in {
			"all_enabled",
			"all_disabled",
		}:
			if configured_daily_enabled != (effective_daily_state == "all_enabled"):
				configured_effective_differences.append("daily_limit_enabled")
		configured_daily_minutes = daily_slot.get("minutes")
		effective_daily_minutes = dimensions["daily_limit_minutes"]
		if (
			configured_daily_enabled is True
			and effective_daily_state == "all_enabled"
			and isinstance(configured_daily_minutes, int)
			and effective_daily_minutes["state"] == "uniform"
			and configured_daily_minutes != effective_daily_minutes["value"]
		):
			configured_effective_differences.append("daily_limit_minutes")

	dimension_states = [dimension["state"] for dimension in dimensions.values()]
	if any(state == "mixed" for state in dimension_states):
		state = "mixed"
	elif not device_rows or any(state == "unknown" for state in dimension_states):
		state = "unknown"
	elif configured_effective_differences:
		state = "overridden"
	else:
		state = "uniform"

	return {
		"state": state,
		"scope": "child_recurring_with_device_effective_state",
		"device_count": len(device_rows),
		"configured": {
			"bedtime_enabled": bedtime_enabled,
			"school_time_enabled": school_time_enabled,
			"daily_limit_enabled_today": configured_daily_enabled,
			"daily_limit_minutes_today": configured_daily_minutes,
		},
		"dimensions": dimensions,
		"configured_effective_differences": configured_effective_differences,
		"devices": device_rows,
	}


class FamilyLinkDataUpdateCoordinator(DataUpdateCoordinator):
	"""Class to manage fetching data from the Family Link API."""

	def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
		"""Initialize the coordinator."""
		self.entry = entry
		self.client: FamilyLinkClient | None = None
		self._devices: dict[str, dict[str, Any]] = {}
		self._is_retrying_auth = False  # Prevent infinite retry loops
		self._auth_notification_sent = False  # Only send auth notification once
		self._pending_lock_states: dict[str, tuple[bool, float]] = {}  # device_id -> (locked, timestamp)
		self._pending_time_limit_states: dict[str, dict[str, tuple[bool, float]]] = {}  # child_id -> {"bedtime": (enabled, timestamp), "school_time": (enabled, timestamp), "daily_limit": (enabled, timestamp)}
		self._last_known_data: dict[str, Any] | None = None  # Cache for last successful fetch
		self._last_known_at: datetime | None = None
		self._read_at: dict[tuple[str, str], datetime] = {}
		self._bonus_tracking_store = Store(
			hass,
			BONUS_TRACKING_STORAGE_VERSION,
			f"{DOMAIN}.{entry.entry_id}.bonus_tracking",
		)
		self._bonus_tracking: dict[str, dict[str, Any]] = {}
		self._bonus_tracking_loaded = False

		# Get settings from options (runtime changes) or fall back to data (initial config)
		self._location_tracking_enabled = entry.options.get(
			CONF_ENABLE_LOCATION_TRACKING,
			entry.data.get(CONF_ENABLE_LOCATION_TRACKING, False)
		)
		update_interval = entry.options.get(
			CONF_UPDATE_INTERVAL,
			entry.data.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
		)

		super().__init__(
			hass,
			_LOGGER,
			name=DOMAIN,
			update_interval=timedelta(seconds=update_interval),
		)
		self.location = LocationManager(self)
		_LOGGER.debug(f"Coordinator initialized with update_interval={update_interval}s, location_tracking={self._location_tracking_enabled}")

	def _remember_data(self, data: dict[str, Any]) -> None:
		"""A full fallback inherits the age of the oldest data it can still contain."""
		now = dt_util.now()
		child_ids = {child["child_id"] for child in data.get("children_data", [])}
		self._read_at = {key: at for key, at in self._read_at.items() if key[0] in child_ids}
		recent_reads = [at for at in self._read_at.values() if _fresh_day_read(at, now)]
		self._last_known_at = min([now, *recent_reads], key=dt_util.as_utc)
		self._last_known_data = data

	def _has_recent_read(self, child_id: str, endpoint: str) -> bool:
		"""Track each endpoint independently, as in upstream commit 6499978."""
		return _fresh_day_read(self._read_at.get((child_id, endpoint)), dt_util.now())

	async def _async_update_data(self) -> dict[str, Any]:
		"""Fetch data from Family Link API."""
		await self._async_load_bonus_tracking()
		try:
			result = await self._async_fetch_data()
			# Reset notification flag on successful fetch (allows new notification if auth fails again later)
			if self._auth_notification_sent:
				self._auth_notification_sent = False
				_LOGGER.debug("Auth notification flag reset after successful data fetch")
			self._remember_data(result)
			return result

		except SessionExpiredError as err:
			# Prevent infinite retry loops
			if self._is_retrying_auth:
				_LOGGER.error("Session still expired after refresh - cookies are invalid")
				await self._create_auth_notification()
				raise UpdateFailed("Session expired, please re-authenticate via Family Link Auth add-on") from err

			_LOGGER.warning("Session expired, attempting to refresh authentication")
			self._is_retrying_auth = True

			try:
				await self._async_refresh_auth()

				# Retry ONCE after refreshing authentication
				_LOGGER.info("Retrying data fetch after authentication refresh...")
				result = await self._async_fetch_data()
				self._is_retrying_auth = False  # Reset flag on success
				self._remember_data(result)
				return result

			except SessionExpiredError:
				# If it still fails after refresh, cookies are truly invalid
				_LOGGER.error("Session still expired after refresh - please re-authenticate via add-on")
				await self._create_auth_notification()
				raise UpdateFailed("Session expired, please re-authenticate via Family Link Auth add-on") from err
			except Exception as retry_err:
				_LOGGER.error(f"Retry after auth refresh failed: {retry_err}")
				raise UpdateFailed(f"Failed after auth refresh: {retry_err}") from retry_err
			finally:
				self._is_retrying_auth = False  # Always reset flag

		except FamilyLinkException as err:
			_LOGGER.error("Error fetching Family Link data: %s", err)
			if _fresh_day_read(self._last_known_at, dt_util.now()):
				_LOGGER.info("Returning last known data due to FamilyLinkException: %s", err)
				return self._last_known_data
			raise UpdateFailed(f"Error communicating with Family Link: {err}") from err

		except Exception as err:
			_LOGGER.exception("Unexpected error fetching Family Link data")
			if _fresh_day_read(self._last_known_at, dt_util.now()):
				_LOGGER.info("Returning last known data due to unexpected error: %s", err)
				return self._last_known_data
			raise UpdateFailed(f"Unexpected error: {err}") from err

	async def _async_fetch_data(self) -> dict[str, Any]:
		"""Perform the actual data fetch from Family Link API."""
		if self.client is None:
			await self._async_setup_client()

		# Fetch family members info first to get all supervised children
		family_members = None
		supervised_children = []
		try:
			members_data = await self.client.async_get_family_members()
			family_members = members_data.get("members", [])

			# Find ALL supervised children (not just the first one)
			for member in family_members:
				supervision_info = member.get("memberSupervisionInfo")
				if supervision_info and supervision_info.get("isSupervisedMember"):
					supervised_children.append(member)

			_LOGGER.debug(f"Fetched {len(family_members)} family members, {len(supervised_children)} supervised children")
		except SessionExpiredError:
			raise  # Re-raise to trigger auth notification
		except Exception as err:
			_LOGGER.warning(f"Failed to fetch family members: {err}")
			if self._last_known_data is not None:
				raise FamilyLinkException("Could not read the family members") from err

		if not supervised_children:
			_LOGGER.warning("No supervised children found — entities will not be created. Check your Family Link account configuration.")

		self._devices = {}
		read_at = dict(self._read_at)
		cached_children = {row["child_id"]: row for row in (self._last_known_data or {}).get("children_data", [])}
		# Fetch data for each supervised child
		children_data = []
		for child in supervised_children:
			child_id = child.get("userId")
			if not child_id:
				_LOGGER.warning("Skipping child with missing userId: %s", child)
				continue
			child_name = child.get("profile", {}).get("displayName", "Unknown")
			cached_child = cached_children.get(child_id, {})

			_LOGGER.debug(f"Fetching data for child: {child_name} (ID: {child_id})")

			# Fetch complete apps and usage data for this child
			apps_usage_data = None
			cached_devices = None
			apps_read_ok = False
			try:
				apps_usage_data = await self.client.async_get_apps_and_usage(account_id=child_id)
				await self.client.async_update_google_schedule_timezone_from_devices(child_id)
				_LOGGER.debug(
					f"Fetched for {child_name}: {len(apps_usage_data.get('apps', []))} apps, "
					f"{len(apps_usage_data.get('deviceInfo', []))} devices, "
					f"{len(apps_usage_data.get('appUsageSessions', []))} usage sessions"
				)
				read_at[(child_id, "apps")] = dt_util.now()
				apps_read_ok = True
			except SessionExpiredError:
				raise  # Re-raise to trigger auth notification
			except Exception as err:
				_LOGGER.warning(f"Failed to fetch apps and usage data for {child_name}: {err}")
				# Try to recover apps_usage_data from last known data cache.
				# Note: deviceInfo is intentionally left out here — the cached
				# child stores already-parsed `devices`, not raw deviceInfo, so
				# we restore the device list directly below (cached_devices)
				# rather than re-deriving it from an empty deviceInfo (which
				# would otherwise wipe every device on a transient 503).
				cached_devices = cached_child.get("devices")
				apps_usage_data = None
				if self._has_recent_read(child_id, "apps"):
					apps_usage_data = {
						"apps": cached_child.get("apps", []),
						"appUsageSessions": cached_child.get("app_usage_sessions", []),
					}

			# Extract devices from apps_usage_data
			devices = []
			if apps_usage_data:
				for device_info in apps_usage_data.get("deviceInfo", []):
					display_info = device_info.get("displayInfo", {})
					device = {
						"id": device_info.get("deviceId"),
						"name": display_info.get("friendlyName", "Unknown Device"),
						"model": display_info.get("model", "Unknown"),
						"last_activity": display_info.get("lastActivityTimeMillis"),
						"capabilities": device_info.get("capabilityInfo", {}).get("capabilities", []),
						"child_id": child_id,  # Link device to child
						"child_name": child_name,
					}
					devices.append(device)

			# If the apps/usage fetch failed, deviceInfo is empty, so the loop
			# above produced no devices. Fall back to the cached device list so
			# a transient error doesn't make every device disappear.
			if not devices and cached_devices:
				device_keys = {"id", "name", "model", "last_activity", "capabilities", "child_id", "child_name"}
				devices = [{key: value for key, value in device.items() if key in device_keys} for device in cached_devices]
				_LOGGER.debug(f"Restored {len(devices)} cached device(s) for {child_name}")

			# Fetch time limit configuration (bedtime/school time schedules and enabled states)
			time_limit_config: dict[str, Any] = {}
			bedtime_enabled = None
			school_time_enabled = None
			bedtime_schedule = None
			school_time_schedule = None
			daily_limit_schedule = None
			# Today-effective bedtime state derived from the per-day type-9
			# override in the timeLimit response (issue #113). This is the
			# authoritative source for the bedtime switch — it reflects the
			# "Only today" override Google actually applies — and takes
			# precedence over the appliedTimeLimits heuristic below.
			bedtime_enabled_today_from_rules = None
			bedtime_today_source = None
			bedtime_today_override_action = None

			try:
				time_limit_config = await self.client.async_get_time_limit(account_id=child_id)
				bedtime_enabled = time_limit_config.get("bedtime_enabled")
				school_time_enabled = time_limit_config.get("school_time_enabled")
				bedtime_enabled_today_from_rules = time_limit_config.get("bedtime_enabled_today")
				bedtime_today_source = time_limit_config.get("bedtime_today_source")
				bedtime_today_override_action = time_limit_config.get("bedtime_today_override_action")
				bedtime_schedule = time_limit_config.get("bedtime_schedule")
				school_time_schedule = time_limit_config.get("school_time_schedule")
				daily_limit_schedule = time_limit_config.get("daily_limit_schedule")
				_LOGGER.debug(
					f"Fetched time limit config for {child_name}: "
					f"bedtime={bedtime_enabled}, bedtime_today={bedtime_enabled_today_from_rules}, "
					f"school_time={school_time_enabled}"
				)
				read_at[(child_id, "rules")] = dt_util.now()
			except SessionExpiredError:
				raise  # Re-raise to trigger auth notification
			except Exception as err:
				_LOGGER.warning(f"Failed to fetch time limit config for {child_name}: {err}")
				time_limit_config = {}
				if self._has_recent_read(child_id, "rules"):
					time_limit_config = {key: cached_child.get(key) for key in ("schedule_today", "schedule_timezone", "schedule_timezone_source")}
					bedtime_enabled = cached_child.get("bedtime_enabled")
					school_time_enabled = cached_child.get("school_time_enabled")
					bedtime_enabled_today_from_rules = cached_child.get("bedtime_enabled_today_from_rules")
					bedtime_today_source = cached_child.get("bedtime_today_source")
					bedtime_today_override_action = cached_child.get("bedtime_today_override_action")
					bedtime_schedule = cached_child.get("bedtime_schedule")
					school_time_schedule = cached_child.get("school_time_schedule")
					daily_limit_schedule = cached_child.get("daily_limit_schedule")

			# Fetch applied time limits (lock states and per-device time data)
			device_lock_states = {}
			devices_time_data = {}
			# Today-effective flags from appliedTimeLimits — combine the weekly
			# policy with any daily override that's been posted. The switches
			# read these instead of the weekly revisions so they reflect what
			# Google actually applies on the child device right now (issue #114).
			bedtime_enabled_today = None
			schooltime_enabled_today = None
			applied_limits_fresh = False
			applied_cache_recent = False

			try:
				applied_limits_data = await self.client.async_get_applied_time_limits(account_id=child_id)
				device_lock_states = applied_limits_data.get("device_lock_states", {})
				devices_time_data = applied_limits_data.get("devices", {})
				bedtime_enabled_today = applied_limits_data.get("bedtime_enabled_today")
				schooltime_enabled_today = applied_limits_data.get("schooltime_enabled_today")
				applied_limits_fresh = True
				_LOGGER.debug(
					f"Fetched applied time limits for {child_name}: "
					f"{len(device_lock_states)} device lock states, "
					f"{len(devices_time_data)} devices with time data, "
					f"bedtime_today={bedtime_enabled_today}, schooltime_today={schooltime_enabled_today}"
				)
				read_at[(child_id, "applied")] = dt_util.now()
			except SessionExpiredError:
				raise  # Re-raise to trigger auth notification
			except Exception as err:
				_LOGGER.warning(f"Failed to fetch applied time limits for {child_name}: {err}")
				device_lock_states = {d["id"]: d.get("locked", False) for d in cached_child.get("devices", [])}
				applied_cache_recent = self._has_recent_read(child_id, "applied")
				if applied_cache_recent:
					devices_time_data = {device_id: dict(values) for device_id, values in cached_child.get("devices_time_data", {}).items()}
					bedtime_enabled_today = cached_child.get("bedtime_enabled_today_from_applied_limits")
					schooltime_enabled_today = cached_child.get("school_time_enabled_today")

			# The timeLimit response carries the authoritative per-day bedtime
			# override (issue #113): action 2/1 for today's day_code directly
			# states what Google applies. Prefer it over the appliedTimeLimits
			# window heuristic, which can miss the effective state (e.g. an
			# "Only today" OFF override leaves no enabled window to detect).
			bedtime_enabled_today_from_applied_limits = bedtime_enabled_today
			if bedtime_enabled_today_from_rules is not None:
				bedtime_enabled_today = bedtime_enabled_today_from_rules

			# Update device cache with real lock states from API
			current_time = time.time()
			for device in devices:
				device_id = device["id"]

				# Check if we have a pending lock state change (within last 5 seconds)
				if device_id in self._pending_lock_states:
					pending_locked, timestamp = self._pending_lock_states[device_id]
					age = current_time - timestamp

					if age < 5.0:  # Use pending state for 5 seconds
						device["locked"] = pending_locked
						_LOGGER.debug(
							f"Using pending lock state for {device_id}: {pending_locked} "
							f"(age: {age:.1f}s, API says: {device_lock_states.get(device_id)})"
						)
						continue
					else:
						# Expired, remove from pending
						del self._pending_lock_states[device_id]

				# Use real lock state from API if available, otherwise default to False
				device["locked"] = device_lock_states.get(device_id, False)

				# Enrich device with time data from devices_time_data
				if device_id in devices_time_data:
					time_data = devices_time_data[device_id]
					bedtime_window = describe_effective_window(
						time_data.get("bedtime_window_start"),
						time_data.get("bedtime_window_end"),
						bedtime_schedule,
						time_limit_config.get("schedule_today") or self.client.schedule_today(child_id),
					)
					time_data["bedtime_window_source"] = effective_bedtime_window_source(
						bedtime_window, bedtime_today_source
					)
					time_data["bedtime_window_label"] = bedtime_window["label"]
					time_data["bedtime_weekly_window_label"] = bedtime_window["weekly_label"]
					time_data["bedtime_window_differs_from_weekly"] = bedtime_window["differs_from_weekly"]
					time_data["bedtime_today_source"] = bedtime_today_source
					time_data["bedtime_today_override_action"] = bedtime_today_override_action
					device["total_allowed_minutes"] = time_data.get("total_allowed_minutes")
					device["used_minutes"] = time_data.get("used_minutes")
					device["remaining_minutes"] = time_data.get("remaining_minutes")
					device["daily_limit_enabled"] = time_data.get("daily_limit_enabled")
					device["daily_limit_minutes"] = time_data.get("daily_limit_minutes")
					device["daily_limit_remaining"] = time_data.get("daily_limit_remaining")
					device["bedtime_window"] = time_data.get("bedtime_window")
					device["bedtime_window_start"] = time_data.get("bedtime_window_start")
					device["bedtime_window_end"] = time_data.get("bedtime_window_end")
					device["bedtime_window_source"] = time_data.get("bedtime_window_source")
					device["bedtime_window_label"] = time_data.get("bedtime_window_label")
					device["bedtime_weekly_window_label"] = time_data.get("bedtime_weekly_window_label")
					device["bedtime_window_differs_from_weekly"] = time_data.get("bedtime_window_differs_from_weekly")
					device["bedtime_today_source"] = time_data.get("bedtime_today_source")
					device["bedtime_today_override_action"] = time_data.get("bedtime_today_override_action")
					device["schooltime_window"] = time_data.get("schooltime_window")
					device["bedtime_active"] = time_data.get("bedtime_active")
					device["schooltime_active"] = time_data.get("schooltime_active")
					device["bonus_minutes"] = time_data.get("bonus_minutes")
					device["bonus_granted_minutes"] = time_data.get("bonus_granted_minutes")
					device["bonus_remaining_minutes"] = time_data.get("bonus_remaining_minutes")
					device["bonus_remaining_quality"] = time_data.get("bonus_remaining_quality")
					device["bonus_remaining_source"] = time_data.get("bonus_remaining_source")
					device["bonus_override_id"] = time_data.get("bonus_override_id")

			# Aggregate daily_limit_enabled from devices
			# If ANY device has daily_limit enabled, consider it globally enabled
			daily_limit_enabled = None
			if applied_limits_fresh or applied_cache_recent:
				daily_limit_enabled = any(device.get("daily_limit_enabled") for device in devices)
			_LOGGER.debug(f"Aggregated daily_limit_enabled for {child_name}: {daily_limit_enabled}")

			# Compute daily screen time for this child from the already-fetched
			# apps/usage data (avoids a duplicate appsandusage API call per child)
			screen_time = cached_child.get("screen_time") if self._has_recent_read(child_id, "screen") else None
			if apps_read_ok:
				try:
					usage = await self.client.async_get_daily_screen_time(account_id=child_id, data=apps_usage_data)
					_LOGGER.debug(
						f"Successfully fetched screen time for {child_name}: {usage['formatted']} "
						f"({len(usage['app_breakdown'])} apps)"
					)
					screen_time = usage
					read_at[(child_id, "screen")] = read_at[(child_id, "apps")]
				except SessionExpiredError:
					raise
				except Exception as err:
					_LOGGER.warning(f"Failed to fetch screen time data for {child_name}: {err}")

			# Build per-device usage attribution and effective policy summaries.
			device_usage_data = _build_device_usage_data(
				devices,
				devices_time_data,
				screen_time,
			)
			if applied_limits_fresh:
				bonus_tracking_changed = False
				for device_id, time_data in devices_time_data.items():
					if not isinstance(time_data, dict):
						continue
					tracking_key = f"{child_id}:{device_id}"
					previous_tracking = self._bonus_tracking.get(tracking_key)
					tracking, bonus_fields = _derive_bonus_tracking(
						time_data,
						device_usage_data.get(device_id, {}),
						previous_tracking,
					)
					time_data.update(bonus_fields)
					if tracking is None:
						if tracking_key in self._bonus_tracking:
							del self._bonus_tracking[tracking_key]
							bonus_tracking_changed = True
						continue

					if tracking != previous_tracking:
						self._bonus_tracking[tracking_key] = tracking
						bonus_tracking_changed = True
					# Preserve the original granted value separately. Existing consumers
					# of remaining_minutes now receive the usage-derived estimate.
					time_data["remaining_minutes"] = max(
						0,
						int(float(bonus_fields["bonus_remaining_minutes"])),
					)
					time_data["total_allowed_minutes"] = int(
						float(bonus_fields["bonus_granted_minutes"])
					)

				if bonus_tracking_changed:
					self._bonus_tracking_store.async_delay_save(
						lambda: {"devices": self._bonus_tracking},
						1.0,
					)
			for device in devices:
				device_id = device.get("id")
				time_data = devices_time_data.get(device_id, {})
				if not isinstance(time_data, dict):
					continue
				device["remaining_minutes"] = time_data.get("remaining_minutes")
				device["total_allowed_minutes"] = time_data.get("total_allowed_minutes")
				device["bonus_granted_minutes"] = time_data.get("bonus_granted_minutes")
				device["bonus_remaining_minutes"] = time_data.get("bonus_remaining_minutes")
				device["bonus_remaining_quality"] = time_data.get("bonus_remaining_quality")
				device["bonus_remaining_source"] = time_data.get("bonus_remaining_source")
			device_policy_state = _build_device_policy_state(
				devices,
				devices_time_data,
				bedtime_enabled=bedtime_enabled,
				school_time_enabled=school_time_enabled,
				daily_limit_schedule=daily_limit_schedule,
				schedule_today=time_limit_config.get("schedule_today"),
			)

			# Store data for this child
			child_data = {
				"child": child,
				"child_id": child_id,
				"child_name": child_name,
				"devices": devices,
				"screen_time": screen_time,
				"device_usage_data": device_usage_data,
				"device_policy_state": device_policy_state,
				"apps": apps_usage_data.get("apps", []) if apps_usage_data else [],
				"app_usage_sessions": apps_usage_data.get("appUsageSessions", []) if apps_usage_data else [],
				"bedtime_enabled": bedtime_enabled,
				"school_time_enabled": school_time_enabled,
					# Effective state for today (issue #114) — read from
					# appliedTimeLimits, which already merges weekly policy with
					# daily overrides. The switches use these instead of the
					# weekly-only revisions above.
					"bedtime_enabled_today": bedtime_enabled_today,
					"bedtime_enabled_today_from_rules": bedtime_enabled_today_from_rules,
					"bedtime_enabled_today_from_applied_limits": bedtime_enabled_today_from_applied_limits,
					"bedtime_today_source": bedtime_today_source,
					"bedtime_today_override_action": bedtime_today_override_action,
					"schedule_today": time_limit_config.get("schedule_today"),
					"schedule_timezone": time_limit_config.get("schedule_timezone"),
					"schedule_timezone_source": time_limit_config.get("schedule_timezone_source"),
					"school_time_enabled_today": schooltime_enabled_today,
				"bedtime_schedule": bedtime_schedule,
				"school_time_schedule": school_time_schedule,
				"daily_limit_schedule": daily_limit_schedule,
				"daily_limit_enabled": daily_limit_enabled,
				"devices_time_data": devices_time_data,
			}
			children_data.append(child_data)

			# Update devices cache with child_id prefix to avoid conflicts
			for device in devices:
				self._devices[f"{child_id}_{device['id']}"] = device

		self._read_at = read_at
		_LOGGER.debug("Successfully updated all Family Link data")
		return {
			"family_members": family_members,
			"supervised_children": supervised_children,
			"children_data": children_data,
		}

	async def _async_load_bonus_tracking(self) -> None:
		"""Load persisted per-override bonus baselines once."""
		if self._bonus_tracking_loaded:
			return
		stored = await self._bonus_tracking_store.async_load()
		devices = stored.get("devices", {}) if isinstance(stored, dict) else {}
		if isinstance(devices, dict):
			self._bonus_tracking = {
				str(key): dict(value)
				for key, value in devices.items()
				if isinstance(value, dict)
			}
		self._bonus_tracking_loaded = True

	async def _async_setup_client(self) -> None:
		"""Set up the Family Link client."""
		if self.client is not None:
			return

		try:
			self.client = FamilyLinkClient(
					hass=self.hass,
					config={**self.entry.data, **self.entry.options},
				)

			await self.client.async_authenticate()
			_LOGGER.debug("Successfully set up Family Link client")

		except Exception as err:
			_LOGGER.error("Failed to setup Family Link client: %s", err)
			raise

	async def _async_refresh_auth(self) -> None:
		"""Refresh authentication when session expires."""
		if self.client is None:
			return

		try:
			await self.client.async_refresh_session()
			_LOGGER.info("Successfully refreshed authentication")
		except Exception as err:
			_LOGGER.error("Failed to refresh authentication: %s", err)
			# Clear client to force re-authentication on next update
			self.client = None
			raise

	async def async_control_device(
		self, device_id: str, action: str, child_id: str | None = None
	) -> bool:
		"""Control a Family Link device.

		Args:
			device_id: The device ID to control
			action: "lock" or "unlock"
			child_id: The child's user ID (optional, will be extracted from device data if not provided)
		"""
		if self.client is None:
			await self._async_setup_client()

		try:
			# If child_id not provided, find it from device data
			if child_id is None:
				# Look for device in cache
				for cached_key, device in self._devices.items():
					if device["id"] == device_id:
						child_id = device.get("child_id")
						break

			if child_id is None:
				_LOGGER.error(f"Could not determine child_id for device {device_id}")
				return False

			success = await self.client.async_control_device(device_id, action, child_id)

			if success:
				_LOGGER.info(f"Successfully {action}ed device {device_id}")

				# Store the expected lock state temporarily (for 5 seconds)
				# This ensures the UI reflects the change immediately, even if the API
				# takes time to propagate the state
				expected_locked = (action == DEVICE_LOCK_ACTION)
				self._pending_lock_states[device_id] = (expected_locked, time.time())
				_LOGGER.debug(f"Set pending lock state for {device_id}: {expected_locked}")

				# Schedule a data refresh to get latest state from API
				await asyncio.sleep(1)  # Brief delay for state to propagate
				await self.async_request_refresh()

			return success

		except Exception as err:
			_LOGGER.error("Failed to control device %s: %s", device_id, err)
			return False

	def set_pending_time_limit_state(self, child_id: str, limit_type: str, enabled: bool | None) -> None:
		"""Set a pending time limit state to reflect UI changes immediately.

		Args:
			child_id: The child's user ID
			limit_type: One of "bedtime", "school_time", or "daily_limit"
			enabled: Whether the limit is being enabled (True) or disabled (False).
				None clears any pending state (e.g. after a failed API call).
		"""
		if enabled is None:
			self._pending_time_limit_states.get(child_id, {}).pop(limit_type, None)
			_LOGGER.debug(f"Cleared pending {limit_type} state for child {child_id}")
			return

		if child_id not in self._pending_time_limit_states:
			self._pending_time_limit_states[child_id] = {}

		self._pending_time_limit_states[child_id][limit_type] = (enabled, time.time())
		_LOGGER.debug(f"Set pending {limit_type} state for child {child_id}: {enabled}")

	def get_pending_time_limit_state(self, child_id: str, limit_type: str) -> bool | None:
		"""Get pending time limit state if it exists and is still valid (< 5 seconds old).

		Args:
			child_id: The child's user ID
			limit_type: One of "bedtime", "school_time", or "daily_limit"

		Returns:
			The pending enabled state if valid, None otherwise
		"""
		if child_id not in self._pending_time_limit_states:
			return None

		if limit_type not in self._pending_time_limit_states[child_id]:
			return None

		enabled, timestamp = self._pending_time_limit_states[child_id][limit_type]
		age = time.time() - timestamp

		if age < 5.0:  # Pending state valid for 5 seconds
			return enabled
		else:
			# Expired, clean up
			del self._pending_time_limit_states[child_id][limit_type]
			return None

	async def async_get_device(self, device_id: str) -> dict[str, Any] | None:
		"""Get device data by ID."""
		return self._devices.get(device_id)

	async def _create_auth_notification(self) -> None:
		"""Create a persistent notification when authentication fails (only once)."""
		if self._auth_notification_sent:
			_LOGGER.debug("Auth notification already sent, skipping")
			return

		await self.hass.services.async_call(
			"persistent_notification",
			"create",
			{
				"title": "Google Family Link - Authentication Required",
				"message": (
					"Your Google Family Link session has expired.\n\n"
					"Please re-authenticate using the **Family Link Auth** add-on:\n"
					"1. Open the add-on in Supervisor\n"
					"2. Click 'Open Web UI'\n"
					"3. Log in with your Google account\n"
					"4. The integration will automatically resume once authenticated."
				),
				"notification_id": "familylink_auth_expired",
			},
		)
		self._auth_notification_sent = True
		_LOGGER.info("Created authentication notification for user")

	async def async_cleanup(self) -> None:
		"""Clean up coordinator resources."""
		await self.location.async_cleanup()
		if self.client is not None:
			await self.client.async_cleanup()
			self.client = None

		_LOGGER.debug("Coordinator cleanup completed")
