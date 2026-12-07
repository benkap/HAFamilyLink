"""Tests for Family Link coordinator state handling."""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from custom_components.familylink.const import DEVICE_LOCK_ACTION
from custom_components.familylink.coordinator import (
	FamilyLinkDataUpdateCoordinator,
	_build_device_policy_state,
	_build_device_usage_data,
	_summarize_boolean_values,
)
from custom_components.familylink.exceptions import FamilyLinkException, SessionExpiredError

from conftest import TEST_CHILD_ID, TEST_DEVICE_ID

OTHER_CHILD_ID = "100200301"
OTHER_DEVICE_ID = "device-2"


def test_device_summary_helpers_cover_defensive_and_fallback_paths() -> None:
	"""Malformed device usage is isolated without hiding valid fallback totals."""
	assert _summarize_boolean_values([False, False]) == "all_disabled"
	assert _build_device_usage_data([], {}, {"device_breakdown": "bad"}) == {}

	usage = _build_device_usage_data(
		[{}, {"id": TEST_DEVICE_ID, "name": "Pixel Tablet"}],
		{},
		{
			"date": "2026-08-11",
			"device_breakdown": {
				TEST_DEVICE_ID: {
					"total_seconds": True,
					"session_count": True,
					"app_breakdown": {},
				}
			},
		},
	)

	assert usage[TEST_DEVICE_ID]["total_minutes"] == 0
	assert usage[TEST_DEVICE_ID]["total_source"] == "app_usage_sessions"
	assert usage[TEST_DEVICE_ID]["session_count"] == 0
	assert usage[TEST_DEVICE_ID]["attribution_status"] == "none"


def test_per_device_usage_and_policy_summaries_handle_new_and_mixed_devices() -> None:
	"""Device totals remain usable while attribution is pending and policies differ."""
	devices = [
		{"id": TEST_DEVICE_ID, "name": "Pixel Tablet"},
		{"id": OTHER_DEVICE_ID, "name": "Galaxy Phone"},
	]
	devices_time_data = {
		TEST_DEVICE_ID: {
			"used_minutes": 40,
			"daily_limit_enabled": True,
			"daily_limit_minutes": 90,
			"bedtime_window": {"start_ms": 1, "end_ms": 2},
			"bedtime_window_label": "20:30-06:00",
			"bedtime_active": False,
			"schooltime_window": {"start_ms": 3, "end_ms": 4},
			"schooltime_active": True,
		},
		OTHER_DEVICE_ID: {
			"used_minutes": 2,
			"daily_limit_enabled": True,
			"daily_limit_minutes": 120,
			"bedtime_window": {"start_ms": 1, "end_ms": 2},
			"bedtime_window_label": "20:30-06:00",
			"bedtime_active": False,
			"schooltime_window": None,
			"schooltime_active": False,
		},
	}
	screen_time = {
		"date": "2026-08-11",
		"device_breakdown": {
			TEST_DEVICE_ID: {
				"total_seconds": 2400,
				"session_count": 3,
				"app_breakdown": {"com.video": 2400},
			}
		},
	}

	usage = _build_device_usage_data(devices, devices_time_data, screen_time)
	policy = _build_device_policy_state(
		devices,
		devices_time_data,
		bedtime_enabled=True,
		school_time_enabled=False,
		daily_limit_schedule=[{"day": 2, "enabled": True, "minutes": 90}],
		schedule_today=2,
	)

	assert usage[TEST_DEVICE_ID]["attribution_status"] == "reported"
	assert usage[TEST_DEVICE_ID]["app_attributed_minutes"] == 40
	assert usage[OTHER_DEVICE_ID]["total_minutes"] == 2
	assert usage[OTHER_DEVICE_ID]["attribution_status"] == "pending"
	assert policy["state"] == "mixed"
	assert policy["dimensions"]["daily_limit_minutes"]["state"] == "mixed"
	assert policy["dimensions"]["school_time_enabled_today"]["state"] == "mixed"


def test_device_policy_summary_marks_uniform_today_override() -> None:
	"""Uniform effective device state can still differ from the recurring policy."""
	devices = [
		{"id": TEST_DEVICE_ID, "name": "Pixel Tablet"},
		{"id": OTHER_DEVICE_ID, "name": "Galaxy Phone"},
	]
	devices_time_data = {
		device["id"]: {
			"daily_limit_enabled": True,
			"daily_limit_minutes": 90,
			"bedtime_window": {"start_ms": 1, "end_ms": 2},
			"bedtime_window_label": "20:30-06:00",
			"bedtime_active": False,
			"schooltime_window": {"start_ms": 3, "end_ms": 4},
			"schooltime_active": True,
		}
		for device in devices
	}

	policy = _build_device_policy_state(
		devices,
		devices_time_data,
		bedtime_enabled=True,
		school_time_enabled=False,
		daily_limit_schedule=[{"day": 2, "enabled": True, "minutes": 90}],
		schedule_today=2,
	)

	assert policy["state"] == "overridden"
	assert policy["configured_effective_differences"] == [
		"school_time_enabled_today"
	]


@pytest.mark.parametrize(
	("device_enabled", "device_minutes", "schedule_enabled", "schedule_minutes", "expected"),
	[
		(False, 0, True, 90, ["daily_limit_enabled"]),
		(True, 120, True, 90, ["daily_limit_minutes"]),
		(True, 90, True, 90, []),
	],
)
def test_device_policy_summary_compares_recurring_daily_limit(
	device_enabled,
	device_minutes,
	schedule_enabled,
	schedule_minutes,
	expected,
) -> None:
	"""Daily limit comparison identifies overrides without false positives."""
	policy = _build_device_policy_state(
		[{}, {"id": TEST_DEVICE_ID, "name": "Pixel Tablet"}],
		{
			TEST_DEVICE_ID: {
				"daily_limit_enabled": device_enabled,
				"daily_limit_minutes": device_minutes,
				"bedtime_window": None,
				"bedtime_active": False,
				"schooltime_window": None,
				"schooltime_active": False,
			}
		},
		bedtime_enabled=False,
		school_time_enabled=False,
		daily_limit_schedule=[
			{
				"day": 2,
				"enabled": schedule_enabled,
				"minutes": schedule_minutes,
			}
		],
		schedule_today=2,
	)

	assert policy["configured_effective_differences"] == expected
	assert policy["state"] == ("overridden" if expected else "uniform")


def _supervised_child(
	child_id: str = TEST_CHILD_ID,
	child_name: str = "Alex",
) -> dict[str, object]:
	"""Return one supervised family member."""
	return {
		"userId": child_id,
		"memberSupervisionInfo": {"isSupervisedMember": True},
		"profile": {"displayName": child_name},
	}


def _coordinator(hass, mock_config_entry) -> FamilyLinkDataUpdateCoordinator:
	"""Create a coordinator without letting it build a real API client."""
	return FamilyLinkDataUpdateCoordinator(hass, mock_config_entry)


def _client(**overrides) -> SimpleNamespace:
	"""Return a fake API client with coordinator-facing methods."""
	client = SimpleNamespace(
		async_get_family_members=AsyncMock(
			return_value={"members": [_supervised_child()]}
		),
		async_get_apps_and_usage=AsyncMock(
			return_value={
				"apps": [
					{
						"title": "YouTube",
						"packageName": "com.google.android.youtube",
					}
				],
				"deviceInfo": [
					{
						"deviceId": TEST_DEVICE_ID,
						"displayInfo": {
							"friendlyName": "Pixel Tablet",
							"model": "Pixel Tablet",
							"lastActivityTimeMillis": 1710000000000,
						},
						"capabilityInfo": {"capabilities": ["LOCK"]},
					}
				],
				"appUsageSessions": [{"packageName": "com.google.android.youtube"}],
			}
		),
		async_update_google_schedule_timezone_from_devices=AsyncMock(),
		async_get_time_limit=AsyncMock(
			return_value={
				"bedtime_enabled": True,
				"school_time_enabled": False,
				"bedtime_enabled_today": False,
				"bedtime_today_source": "today_override",
				"bedtime_today_override_action": "disable",
				"bedtime_schedule": [
					{
						"day": 1,
						"day_name": "Monday",
						"enabled": True,
						"start": [21, 0],
						"end": [6, 0],
					}
				],
				"school_time_schedule": [],
				"daily_limit_schedule": [
					{
						"day": 1,
						"day_name": "Monday",
						"enabled": True,
						"minutes": 90,
					}
				],
				"schedule_today": 1,
				"schedule_timezone": "UTC",
				"schedule_timezone_source": "google",
			}
		),
		async_get_applied_time_limits=AsyncMock(
			return_value={
				"device_lock_states": {TEST_DEVICE_ID: True},
				"devices": {
					TEST_DEVICE_ID: {
						"remaining_minutes": 0,
						"total_allowed_minutes": 90,
						"used_minutes": 90,
						"daily_limit_enabled": True,
						"daily_limit_minutes": 90,
						"daily_limit_remaining": 0,
						"bedtime_active": True,
						"schooltime_active": False,
						"bonus_minutes": 0,
						"bedtime_window_start": "20:30",
						"bedtime_window_end": "06:30",
					}
				},
				"bedtime_enabled_today": True,
				"schooltime_enabled_today": False,
			}
		),
		async_get_daily_screen_time=AsyncMock(
			return_value={
				"total_seconds": 3600,
				"formatted": "01:00:00",
				"hours": 1,
				"minutes": 0,
				"seconds": 0,
				"app_breakdown": {"com.google.android.youtube": 3600},
			}
		),
		async_get_location=AsyncMock(
			return_value={
				"latitude": 32.0853,
				"longitude": 34.7818,
				"source_device_id": TEST_DEVICE_ID,
			}
		),
		async_control_device=AsyncMock(return_value=True),
		async_refresh_session=AsyncMock(),
		async_cleanup=AsyncMock(),
		schedule_today=lambda account_id=None: 1,
	)
	for name, value in overrides.items():
		setattr(client, name, value)
	return client


async def test_fetch_data_builds_child_device_and_schedule_state(
	hass, mock_config_entry
):
	"""Fetch data normalizes child, device, schedule, and location fields."""
	coordinator = _coordinator(hass, mock_config_entry)
	coordinator.client = _client()

	result = await coordinator._async_fetch_data()

	child = result["children_data"][0]
	device = child["devices"][0]
	time_data = child["devices_time_data"][TEST_DEVICE_ID]

	assert child["child_id"] == TEST_CHILD_ID
	assert child["child_name"] == "Alex"
	assert child["bedtime_enabled"] is True
	assert child["bedtime_enabled_today"] is False
	assert child["daily_limit_enabled"] is True
	assert child["schedule_timezone"] == "UTC"
	assert "location" not in child
	coordinator.client.async_get_location.assert_not_awaited()
	assert device["locked"] is True
	assert device["daily_limit_remaining"] == 0
	assert time_data["bedtime_window_label"] == "20:30-06:30"
	assert time_data["bedtime_weekly_window_label"] == "21:00-06:00"
	assert time_data["bedtime_window_differs_from_weekly"] is True
	assert coordinator._devices[f"{TEST_CHILD_ID}_{TEST_DEVICE_ID}"] == device


async def test_fetch_data_tracks_and_clears_active_bonus(
	hass, mock_config_entry
):
	"""Fresh active bonuses are persisted and inactive overrides clear tracking."""
	active = deepcopy(_client().async_get_applied_time_limits.return_value)
	active_time_data = active["devices"][TEST_DEVICE_ID]
	active_time_data.update(
		{
			"bonus_minutes": 30,
			"bonus_override_id": "bonus-1",
			"remaining_minutes": 30,
			"total_allowed_minutes": 30,
		}
	)
	inactive = deepcopy(active)
	inactive["devices"][TEST_DEVICE_ID].update(
		{
			"bonus_minutes": 0,
			"bonus_override_id": None,
			"remaining_minutes": 0,
			"total_allowed_minutes": 90,
		}
	)

	coordinator = _coordinator(hass, mock_config_entry)
	coordinator.client = _client(
		async_get_applied_time_limits=AsyncMock(side_effect=[active, inactive])
	)
	coordinator._bonus_tracking_store.async_delay_save = MagicMock()
	tracking_key = f"{TEST_CHILD_ID}:{TEST_DEVICE_ID}"

	first = await coordinator._async_fetch_data()
	first_device = first["children_data"][0]["devices"][0]

	assert first_device["remaining_minutes"] == 30
	assert first_device["total_allowed_minutes"] == 30
	assert first_device["bonus_remaining_quality"] == "initializing"
	assert tracking_key in coordinator._bonus_tracking
	save_callback = coordinator._bonus_tracking_store.async_delay_save.call_args.args[0]
	assert tracking_key in save_callback()["devices"]

	second = await coordinator._async_fetch_data()
	second_device = second["children_data"][0]["devices"][0]

	assert second_device["bonus_remaining_quality"] == "inactive"
	assert tracking_key not in coordinator._bonus_tracking
	assert coordinator._bonus_tracking_store.async_delay_save.call_count == 2


async def test_fetch_data_skips_time_data_that_becomes_malformed(
	hass, mock_config_entry, monkeypatch
):
	"""Defensive bonus and copy loops ignore a malformed device-time row."""
	coordinator = _coordinator(hass, mock_config_entry)
	coordinator.client = _client()

	def build_then_corrupt(devices, devices_time_data, screen_time):
		result = _build_device_usage_data(devices, devices_time_data, screen_time)
		devices_time_data[TEST_DEVICE_ID] = []
		return result

	monkeypatch.setattr(
		"custom_components.familylink.coordinator._build_device_usage_data",
		build_then_corrupt,
	)

	result = await coordinator._async_fetch_data()

	assert result["children_data"][0]["devices_time_data"][TEST_DEVICE_ID] == []
	assert result["children_data"][0]["devices"][0]["remaining_minutes"] == 0


async def test_bonus_tracking_store_loads_only_once(hass, mock_config_entry):
	"""Persisted bonus baselines are filtered and loaded once per coordinator."""
	coordinator = _coordinator(hass, mock_config_entry)
	store = SimpleNamespace(
		async_load=AsyncMock(
			return_value={
				"devices": {
					f"{TEST_CHILD_ID}:{TEST_DEVICE_ID}": {"override_id": "bonus-1"},
					"malformed": "ignore",
				}
			}
		)
	)
	coordinator._bonus_tracking_store = store

	await coordinator._async_load_bonus_tracking()
	await coordinator._async_load_bonus_tracking()

	assert coordinator._bonus_tracking == {
		f"{TEST_CHILD_ID}:{TEST_DEVICE_ID}": {"override_id": "bonus-1"}
	}
	store.async_load.assert_awaited_once()


async def test_fetch_data_restores_cached_child_data_when_child_calls_fail(
	hass, mock_config_entry, sample_coordinator_data
):
	"""Transient child-level fetch failures keep cached devices and sensors alive."""
	coordinator = _coordinator(hass, mock_config_entry)
	coordinator._location_tracking_enabled = False
	coordinator._read_at = {(TEST_CHILD_ID, endpoint): dt_util.now() for endpoint in ("apps", "rules", "applied", "screen")}
	coordinator._remember_data(deepcopy(sample_coordinator_data))
	coordinator.client = _client(
		async_get_apps_and_usage=AsyncMock(side_effect=RuntimeError("apps down")),
		async_get_time_limit=AsyncMock(side_effect=RuntimeError("limits down")),
		async_get_applied_time_limits=AsyncMock(side_effect=RuntimeError("applied down")),
		async_get_daily_screen_time=AsyncMock(side_effect=RuntimeError("screen down")),
	)

	result = await coordinator._async_fetch_data()

	child = result["children_data"][0]
	device = child["devices"][0]

	assert child["apps"] == sample_coordinator_data["children_data"][0]["apps"]
	assert device["id"] == TEST_DEVICE_ID
	assert device["name"] == "Pixel Tablet"
	assert device["remaining_minutes"] == 60
	assert device["daily_limit_enabled"] is True
	assert child["devices_time_data"][TEST_DEVICE_ID]["remaining_minutes"] == 60
	assert child["devices_time_data"][TEST_DEVICE_ID]["bedtime_window_label"] == (
		"21:00-06:00"
	)
	assert child["screen_time"] == sample_coordinator_data["children_data"][0][
		"screen_time"
	]
	assert child["daily_limit_enabled"] is True


async def test_fetch_data_keeps_successful_child_when_sibling_uses_cached_data(
	hass, mock_config_entry, sample_coordinator_data
):
	"""One child's transient failures do not wipe another child's fresh data."""
	cached_child = deepcopy(sample_coordinator_data["children_data"][0])
	cached_child["child"] = _supervised_child(OTHER_CHILD_ID, "Blair")
	cached_child["child_id"] = OTHER_CHILD_ID
	cached_child["child_name"] = "Blair"
	cached_child["devices"][0]["id"] = OTHER_DEVICE_ID
	cached_child["devices"][0]["child_id"] = OTHER_CHILD_ID
	cached_child["devices_time_data"] = {
		OTHER_DEVICE_ID: cached_child["devices_time_data"].pop(TEST_DEVICE_ID)
	}
	fresh_client = _client()

	coordinator = _coordinator(hass, mock_config_entry)
	coordinator._location_tracking_enabled = False
	coordinator._read_at = {(OTHER_CHILD_ID, endpoint): dt_util.now() for endpoint in ("apps", "rules", "applied", "screen")}
	coordinator._remember_data({"children_data": [cached_child]})
	coordinator.client = _client(
		async_get_family_members=AsyncMock(
			return_value={
				"members": [
					_supervised_child(),
					_supervised_child(OTHER_CHILD_ID, "Blair"),
				]
			}
		),
		async_get_apps_and_usage=AsyncMock(
			side_effect=[
				fresh_client.async_get_apps_and_usage.return_value,
				RuntimeError("apps down"),
			]
		),
		async_get_time_limit=AsyncMock(
			side_effect=[
				fresh_client.async_get_time_limit.return_value,
				RuntimeError("limits down"),
			]
		),
		async_get_applied_time_limits=AsyncMock(
			side_effect=[
				fresh_client.async_get_applied_time_limits.return_value,
				RuntimeError("applied down"),
			]
		),
		async_get_daily_screen_time=AsyncMock(
			side_effect=[
				fresh_client.async_get_daily_screen_time.return_value,
				RuntimeError("screen down"),
			]
		),
	)

	result = await coordinator._async_fetch_data()

	children = {child["child_id"]: child for child in result["children_data"]}

	assert set(children) == {TEST_CHILD_ID, OTHER_CHILD_ID}
	assert children[TEST_CHILD_ID]["devices"][0]["locked"] is True
	assert children[TEST_CHILD_ID]["apps"][0]["title"] == "YouTube"
	assert children[OTHER_CHILD_ID]["apps"] == cached_child["apps"]
	assert children[OTHER_CHILD_ID]["devices"][0]["id"] == OTHER_DEVICE_ID
	assert children[OTHER_CHILD_ID]["devices"][0]["remaining_minutes"] == 60
	assert (
		children[OTHER_CHILD_ID]["devices_time_data"][OTHER_DEVICE_ID][
			"remaining_minutes"
		]
		== 60
	)
	assert children[OTHER_CHILD_ID]["screen_time"] == cached_child["screen_time"]


async def test_fetch_data_aggregates_sparse_device_location_and_usage_payloads(
	hass, mock_config_entry
):
	"""Sparse device/location payloads still produce useful child state."""
	apps_usage_data = {
		"apps": [{"title": "Maps", "packageName": "com.google.android.apps.maps"}],
		"deviceInfo": [
			{"deviceId": OTHER_DEVICE_ID},
			{
				"deviceId": TEST_DEVICE_ID,
				"displayInfo": {
					"friendlyName": "Pixel Tablet",
					"model": "Pixel Tablet",
				},
			},
		],
		"appUsageSessions": [
			{"packageName": "com.google.android.apps.maps", "durationMillis": 120000}
		],
	}
	screen_time = {
		"total_seconds": 120,
		"formatted": "00:02:00",
		"hours": 0,
		"minutes": 2,
		"seconds": 0,
		"app_breakdown": {"com.google.android.apps.maps": 120},
	}
	coordinator = _coordinator(hass, mock_config_entry)
	coordinator.client = _client(
		async_get_apps_and_usage=AsyncMock(return_value=apps_usage_data),
		async_get_applied_time_limits=AsyncMock(
			return_value={
				"device_lock_states": {TEST_DEVICE_ID: True},
				"devices": {
					TEST_DEVICE_ID: {
						"remaining_minutes": 10,
						"total_allowed_minutes": 60,
						"used_minutes": 50,
						"daily_limit_enabled": True,
						"daily_limit_minutes": 60,
						"daily_limit_remaining": 10,
						"bedtime_active": False,
						"schooltime_active": False,
						"bonus_minutes": 0,
						"bedtime_window_start": "22:00",
						"bedtime_window_end": "07:00",
					}
				},
				"bedtime_enabled_today": None,
				"schooltime_enabled_today": None,
			}
		),
		async_get_daily_screen_time=AsyncMock(return_value=screen_time),
		async_get_location=AsyncMock(
			return_value={
				"latitude": 32.1,
				"longitude": 34.8,
				"source_device_id": "missing-device",
			}
		),
	)

	result = await coordinator._async_fetch_data()

	child = result["children_data"][0]
	sparse_device, timed_device = child["devices"]

	assert child["apps"] == apps_usage_data["apps"]
	assert child["app_usage_sessions"] == apps_usage_data["appUsageSessions"]
	assert child["screen_time"] == screen_time
	assert child["daily_limit_enabled"] is True
	assert "location" not in child
	coordinator.client.async_get_location.assert_not_awaited()
	assert sparse_device["name"] == "Unknown Device"
	assert sparse_device["model"] == "Unknown"
	assert sparse_device["capabilities"] == []
	assert sparse_device["locked"] is False
	assert "daily_limit_enabled" not in sparse_device
	assert timed_device["locked"] is True
	assert timed_device["remaining_minutes"] == 10
	coordinator.client.async_get_daily_screen_time.assert_awaited_once_with(
		account_id=TEST_CHILD_ID,
		data=apps_usage_data,
	)


async def test_update_data_retries_once_after_session_expiry(
	hass, mock_config_entry, sample_coordinator_data
):
	"""Session expiry triggers one auth refresh and one retry."""
	coordinator = _coordinator(hass, mock_config_entry)
	result = deepcopy(sample_coordinator_data)
	coordinator._async_fetch_data = AsyncMock(
		side_effect=[SessionExpiredError("expired"), result]
	)
	coordinator._async_refresh_auth = AsyncMock()

	assert await coordinator._async_update_data() == result
	coordinator._async_refresh_auth.assert_awaited_once()
	assert coordinator._last_known_data == result
	assert coordinator._is_retrying_auth is False


async def test_update_data_notifies_when_session_still_expired_after_refresh(
	hass, mock_config_entry
):
	"""A retry that still sees an expired session asks the user to re-authenticate."""
	coordinator = _coordinator(hass, mock_config_entry)
	coordinator._async_fetch_data = AsyncMock(
		side_effect=[
			SessionExpiredError("expired"),
			SessionExpiredError("still expired"),
		]
	)
	coordinator._async_refresh_auth = AsyncMock()
	notification_calls = []

	async def handle_notification(service_call):
		notification_calls.append(service_call)

	hass.services.async_register(
		"persistent_notification",
		"create",
		handle_notification,
	)

	with pytest.raises(UpdateFailed, match="Session expired"):
		await coordinator._async_update_data()

	await hass.async_block_till_done()

	coordinator._async_refresh_auth.assert_awaited_once()
	assert len(notification_calls) == 1
	assert notification_calls[0].data["notification_id"] == "familylink_auth_expired"
	assert coordinator._auth_notification_sent is True
	assert coordinator._is_retrying_auth is False


async def test_update_data_uses_last_known_data_after_familylink_error(
	hass, mock_config_entry, sample_coordinator_data
):
	"""A later API failure returns the last successful payload."""
	coordinator = _coordinator(hass, mock_config_entry)
	coordinator._remember_data(deepcopy(sample_coordinator_data))
	coordinator._async_fetch_data = AsyncMock(
		side_effect=FamilyLinkException("temporary failure")
	)

	assert await coordinator._async_update_data() == sample_coordinator_data


async def test_update_data_raises_when_no_cached_data_exists(
	hass, mock_config_entry
):
	"""Initial API failures surface as update failures."""
	coordinator = _coordinator(hass, mock_config_entry)
	coordinator._async_fetch_data = AsyncMock(
		side_effect=FamilyLinkException("temporary failure")
	)

	with pytest.raises(UpdateFailed):
		await coordinator._async_update_data()


async def test_control_device_uses_cached_child_id_and_sets_pending_state(
	hass, mock_config_entry, monkeypatch
):
	"""Device control can infer child ID and briefly trust the requested state."""
	coordinator = _coordinator(hass, mock_config_entry)
	coordinator.client = _client()
	coordinator._devices[f"{TEST_CHILD_ID}_{TEST_DEVICE_ID}"] = {
		"id": TEST_DEVICE_ID,
		"child_id": TEST_CHILD_ID,
	}
	coordinator.async_request_refresh = AsyncMock()
	sleep = AsyncMock()
	monkeypatch.setattr(
		"custom_components.familylink.coordinator.asyncio.sleep",
		sleep,
	)

	assert await coordinator.async_control_device(TEST_DEVICE_ID, DEVICE_LOCK_ACTION) is True
	coordinator.client.async_control_device.assert_awaited_once_with(
		TEST_DEVICE_ID,
		DEVICE_LOCK_ACTION,
		TEST_CHILD_ID,
	)
	assert coordinator._pending_lock_states[TEST_DEVICE_ID][0] is True
	sleep.assert_awaited_once_with(1)
	coordinator.async_request_refresh.assert_awaited_once()


async def test_fetch_data_removes_expired_pending_lock_state_and_uses_api_state(
	hass, mock_config_entry, monkeypatch
):
	"""Expired optimistic lock state falls back to the latest API lock state."""
	coordinator = _coordinator(hass, mock_config_entry)
	coordinator.client = _client()
	now = 1000.0
	monkeypatch.setattr("custom_components.familylink.coordinator.time.time", lambda: now)
	coordinator._pending_lock_states[TEST_DEVICE_ID] = (False, now - 6.0)

	result = await coordinator._async_fetch_data()

	device = result["children_data"][0]["devices"][0]
	assert device["locked"] is True
	assert TEST_DEVICE_ID not in coordinator._pending_lock_states


def test_pending_time_limit_state_expires(hass, mock_config_entry, monkeypatch):
	"""Pending switch states only override API state briefly."""
	coordinator = _coordinator(hass, mock_config_entry)
	now = 1000.0
	monkeypatch.setattr("custom_components.familylink.coordinator.time.time", lambda: now)

	coordinator.set_pending_time_limit_state(TEST_CHILD_ID, "bedtime", True)
	assert coordinator.get_pending_time_limit_state(TEST_CHILD_ID, "bedtime") is True

	now = 1006.0
	assert coordinator.get_pending_time_limit_state(TEST_CHILD_ID, "bedtime") is None
	assert "bedtime" not in coordinator._pending_time_limit_states[TEST_CHILD_ID]


@pytest.mark.parametrize("expiry", [timedelta(minutes=15), timedelta(minutes=3)])
async def test_endpoint_cache_expires_despite_healthy_rules(hass, mock_config_entry, monkeypatch, expiry):
	"""A fresh rules read cannot renew usage or applied policy, including across midnight."""
	coordinator = _coordinator(hass, mock_config_entry)
	coordinator._location_tracking_enabled = False
	coordinator.client = _client()
	start = dt_util.parse_datetime("2026-07-08T23:57:00+00:00")
	if expiry == timedelta(minutes=15):
		start -= timedelta(hours=2)
	now = start
	monkeypatch.setattr(dt_util, "now", lambda: now)

	first = (await coordinator._async_update_data())["children_data"][0]
	assert first["screen_time"] is not None
	assert first["daily_limit_enabled"] is True
	for method in ("async_get_apps_and_usage", "async_get_applied_time_limits"):
		getattr(coordinator.client, method).side_effect = FamilyLinkException("offline")

	now = start + expiry - timedelta(seconds=1)
	cached = (await coordinator._async_update_data())["children_data"][0]
	assert cached["apps"] == first["apps"]
	assert cached["screen_time"] == first["screen_time"]
	assert cached["daily_limit_enabled"] is True

	now = start + expiry
	expired = (await coordinator._async_update_data())["children_data"][0]
	assert expired["apps"] == []
	assert expired["screen_time"] is None
	assert expired["devices_time_data"] == {}
	assert expired["daily_limit_enabled"] is None
	assert expired["devices"][0]["id"] == TEST_DEVICE_ID
	assert expired["devices"][0]["locked"] is True
	assert expired["bedtime_schedule"] == first["bedtime_schedule"]
	coordinator.client.async_get_daily_screen_time.assert_awaited_once()


async def test_full_fallback_respects_original_endpoint_age(hass, mock_config_entry, monkeypatch):
	"""An outage in family members cannot extend a reused endpoint's data."""
	coordinator = _coordinator(hass, mock_config_entry)
	coordinator._location_tracking_enabled = False
	coordinator.client = _client()
	start = dt_util.parse_datetime("2026-07-08T12:00:00+00:00")
	now = start
	monkeypatch.setattr(dt_util, "now", lambda: now)

	await coordinator._async_update_data()
	now += timedelta(minutes=14)
	coordinator.client.async_get_time_limit.side_effect = FamilyLinkException("rules offline")
	partial = await coordinator._async_update_data()
	assert partial["children_data"][0]["bedtime_enabled_today"] is False

	coordinator.client.async_get_family_members.side_effect = FamilyLinkException("members offline")
	assert await coordinator._async_update_data() == partial

	now += timedelta(minutes=1)
	with pytest.raises(UpdateFailed, match="Could not read the family members"):
		await coordinator._async_update_data()


async def test_screen_parse_failure_and_expired_rules_leave_unknown_values(
	hass, mock_config_entry, monkeypatch
):
	"""Fresh app data can outlive a failed usage calculation or rules request."""
	coordinator = _coordinator(hass, mock_config_entry)
	coordinator._location_tracking_enabled = False
	coordinator.client = _client()
	now = dt_util.parse_datetime("2026-07-08T12:00:00+00:00")
	monkeypatch.setattr(dt_util, "now", lambda: now)

	await coordinator._async_update_data()
	coordinator.client.async_get_daily_screen_time.side_effect = ValueError("invalid usage")
	coordinator.client.async_get_time_limit.side_effect = FamilyLinkException("rules offline")
	now += timedelta(minutes=15)

	child = (await coordinator._async_update_data())["children_data"][0]
	assert child["apps"]
	assert child["screen_time"] is None
	assert child["bedtime_schedule"] is None
	assert child["bedtime_enabled_today"] is True
