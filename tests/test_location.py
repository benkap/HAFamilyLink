"""Location tests use invented devices and coordinates; no Google account is contacted."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import time
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.const import STATE_UNKNOWN
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.familylink import async_setup_services
from custom_components.familylink.const import DOMAIN
from custom_components.familylink.coordinator import FamilyLinkDataUpdateCoordinator
from custom_components.familylink.device_tracker import FamilyLinkDeviceTracker
from custom_components.familylink.exceptions import AuthenticationError, LocationError, SessionExpiredError
from custom_components.familylink.sensor import FamilyLinkBatteryLevelSensor, FamilyLinkLocationStatusSensor


def fix(*, age=0, **overrides):
    """The device can stay in the same place and still produce a new measurement."""
    return {
        "latitude": 0.0, "longitude": 0.0, "accuracy": "25",
        "timestamp": int((time.time() - age) * 1000), "source_device_id": "device-1",
        "availability": 1, "battery_level": 80, "freshness_threshold_ms": "300000",
        **overrides,
    }


@pytest.fixture
async def manager(hass, mock_config_entry):
    coordinator = FamilyLinkDataUpdateCoordinator(hass, mock_config_entry)
    coordinator.data = {"children_data": [{
        "child_id": "child-1", "child_name": "Test Child",
        "devices": [{"id": "device-1", "name": "Test Phone"},
                    {"id": "device-2", "name": "Test Tablet"}],
    }]}
    coordinator._location_tracking_enabled = True
    coordinator.client = Mock(async_get_location=AsyncMock(return_value=fix()))
    coordinator._create_auth_notification = AsyncMock()
    manager = coordinator.location
    yield manager
    await manager.async_cleanup()


async def test_cached_reads_do_not_request_fixes_or_fetch_policy(manager):
    manager.auto_refresh = True
    await manager._run("child-1", manual=False)
    manager.coordinator.client.async_get_location.assert_awaited_once_with(
        account_id="child-1", mode="DO_NOT_REFRESH")
    assert manager.quality("child-1") == "fresh"
    assert manager.state("child-1").refresh_state == "idle"
    assert manager.current("child-1")["accuracy"] == 25


async def test_auto_refresh_is_opt_in(manager):
    manager.coordinator.client.async_get_location.return_value = fix(age=600)
    await manager._run("child-1", manual=False)
    assert manager.quality("child-1") == "stale"
    assert manager.current("child-1") == {}
    assert manager.coordinator.client.async_get_location.await_count == 1


@pytest.mark.parametrize("max_age,manual,mode", [(300, False, "NORMAL"), (60, False, "FORCE"), (300, True, "FORCE")])
async def test_stale_refresh_confirms_new_stationary_measurement(manager, max_age, manual, mode):
    manager.auto_refresh = True
    manager.max_age = max_age
    manager.coordinator.client.async_get_location.side_effect = [fix(age=600), fix()]
    if manual:
        await manager.refresh("child-1")
    else:
        await manager._run("child-1", manual=False)
    calls = manager.coordinator.client.async_get_location.await_args_list
    assert [c.kwargs["mode"] for c in calls] == ["DO_NOT_REFRESH", mode]
    assert manager.quality("child-1") == "fresh"
    assert manager.state("child-1").refresh_state == "succeeded"
    assert manager.state("child-1").last_completed


@pytest.mark.parametrize("bad,reason", [
    ({"timestamp": None}, "missing_timestamp"),
    ({"timestamp": "bad"}, "invalid_measurement"),
    ({"timestamp": -1}, "invalid_timestamp"),
    ({"timestamp": 9999999999999}, "invalid_timestamp"),
    ({"latitude": float("nan")}, "invalid_coordinates"),
    ({"longitude": 181}, "invalid_coordinates"),
    ({"accuracy": None}, "invalid_measurement"),
    ({"accuracy": -1}, "invalid_coordinates"),
    ({"source_device_id": "unrelated-device"}, "unknown_source"),
    ({"source_device_id": []}, "unknown_source"),
    ({"availability": 0}, "location_unavailable"),
    ({"availability": 2, "timestamp": None}, "no_location_report"),
])
async def test_invalid_measurements_never_publish_coordinates(manager, bad, reason):
    manager._accept("child-1", fix(**bad))
    assert manager.current("child-1") == {}
    assert manager.state("child-1").invalid_reason == reason
    assert manager.quality("child-1") == ("no_location" if reason == "no_location_report" else "invalid")


async def test_regression_and_conflicting_same_timestamp_do_not_replace_fix(manager):
    baseline = fix(age=10)
    manager._accept("child-1", baseline)
    manager._accept("child-1", fix(age=20))
    assert manager.state("child-1").invalid_reason == "timestamp_regressed"
    assert manager.state("child-1").fix["timestamp"] == baseline["timestamp"]
    manager._accept("child-1", dict(baseline, latitude=1))
    assert manager.state("child-1").invalid_reason == "conflicting_measurement"
    manager._accept("child-1", baseline)
    assert manager.quality("child-1") == "fresh"
    manager._accept("child-1", fix(age=20, source_device_id="device-2"))
    assert manager.state("child-1").invalid_reason == "timestamp_regressed"
    manager._accept("child-1", fix(source_device_id="device-2", battery_level=10))
    assert manager.current("child-1")["source_device_name"] == "Test Tablet"
    battery = FamilyLinkBatteryLevelSensor(manager.coordinator, "child-1", "Test Child")
    assert battery.native_value == 10
    assert battery.available


async def test_expiry_changes_actual_tracker_state_without_policy_poll(manager, hass, freezer):
    manager.max_age = 30
    manager.interval = 3600
    manager._accept("child-1", fix())
    tracker = FamilyLinkDeviceTracker(manager.coordinator, "child-1", "Test Child")
    tracker.hass = hass
    tracker.entity_id = "device_tracker.test_location"
    await tracker.async_added_to_hass()
    tracker.async_write_ha_state()
    assert hass.states.get(tracker.entity_id).attributes["latitude"] == 0
    manager._publish()
    # An unrelated policy failure or cached policy row cannot extend a GPS fix.
    manager.coordinator.last_update_success = False
    manager.coordinator.data["children_data"][0]["location"] = fix()
    freezer.tick(timedelta(seconds=31))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    state = hass.states.get(tracker.entity_id)
    assert state.state == STATE_UNKNOWN
    assert "latitude" not in state.attributes
    assert state.attributes["last_known_latitude"] == 0
    assert state.attributes["location_quality"] == "stale"
    battery = FamilyLinkBatteryLevelSensor(manager.coordinator, "child-1", "Test Child")
    assert battery.native_value is None
    assert not battery.available
    await tracker.async_remove()


async def test_status_exposes_quality_and_error_independently(manager):
    assert manager.quality("child-1") == "no_location"
    manager._accept("child-1", fix())
    state = manager.state("child-1")
    state.last_error = "device_unreachable"
    state.refresh_state = "failed"
    sensor = FamilyLinkLocationStatusSensor(manager.coordinator, "child-1", "Test Child")
    assert sensor.available
    assert sensor.native_value == "fresh"
    assert sensor.extra_state_attributes["last_error"] == "device_unreachable"
    assert sensor.unique_id == "familylink_child-1_location_status"


@pytest.mark.parametrize("reply,code", [
    ({"refresh_status": 2}, "quota_exhausted"),
    ({"refresh_status": 4}, "no_capable_device"),
    ({"availability": 3}, "missing_consent"),
    ({"reachability": 1}, "device_unreachable"),
    ({"refresh_timeout_ms": "bad"}, "invalid_refresh_session"),
    ({"min_success_timestamp": "nan"}, "invalid_refresh_session"),
])
async def test_refresh_failure_and_cooldown(manager, reply, code):
    manager.coordinator.client.async_get_location.side_effect = [fix(age=600), fix(age=600, **reply)]
    with pytest.raises(LocationError, match=code):
        await manager.refresh("child-1")
    assert manager.state("child-1").last_error == code
    assert manager.state("child-1").refresh_state == "failed"
    with pytest.raises(LocationError, match="cooldown"):
        await manager.refresh("child-1")
    assert manager.coordinator.client.async_get_location.await_count == 2
    await manager._run("child-1", manual=False)
    assert manager.state("child-1").last_error == code


async def test_same_cached_timestamp_does_not_confirm_phone_contact(manager, monkeypatch):
    monkeypatch.setattr("custom_components.familylink.location.FOLLOWUP_SECONDS", .001)
    cached = fix(age=10, refresh_timeout_ms=1)
    manager.coordinator.client.async_get_location.return_value = cached
    with pytest.raises(LocationError, match="no_new_fix"):
        await manager.refresh("child-1")
    assert manager.quality("child-1") == "fresh"
    assert manager.state("child-1").last_error == "no_new_fix"
    assert manager.state("child-1").last_completed is None


async def test_followup_reads_cache_until_new_timestamp(manager, monkeypatch):
    monkeypatch.setattr("custom_components.familylink.location.FOLLOWUP_SECONDS", 0)
    manager.coordinator.client.async_get_location.side_effect = [fix(age=600), fix(age=600), fix()]
    await manager.refresh("child-1")
    assert [c.kwargs["mode"] for c in manager.coordinator.client.async_get_location.await_args_list] == [
        "DO_NOT_REFRESH", "FORCE", "DO_NOT_REFRESH"]
    assert manager.state("child-1").refresh_state == "succeeded"


async def test_new_timestamp_below_session_minimum_is_not_success(manager, monkeypatch):
    monkeypatch.setattr("custom_components.familylink.location.FOLLOWUP_SECONDS", .001)
    manager.coordinator.client.async_get_location.side_effect = [fix(age=600), fix(
        min_success_timestamp=int(time.time() * 1000) + 60000, refresh_timeout_ms=1), fix()]
    with pytest.raises(LocationError, match="no_new_fix"):
        await manager.refresh("child-1")


async def test_automatic_force_does_not_confirm_a_fix_from_before_the_request(manager, monkeypatch):
    monkeypatch.setattr("custom_components.familylink.location.FOLLOWUP_SECONDS", .001)
    manager.auto_refresh = True
    manager.max_age = 60
    older_fix = fix(age=15)
    manager.coordinator.client.async_get_location.side_effect = [
        fix(age=600),
        dict(older_fix, min_success_timestamp=older_fix["timestamp"], refresh_timeout_ms=1),
        older_fix,
    ]
    await manager._run("child-1", manual=False)
    assert manager.coordinator.client.async_get_location.await_args_list[1].kwargs["mode"] == "FORCE"
    assert manager.quality("child-1") == "fresh"
    assert manager.state("child-1").last_error == "no_new_fix"


async def test_rereading_the_same_fresh_fix_does_not_clear_a_failed_refresh(manager):
    cached = fix(age=10)
    read = manager.coordinator.client.async_get_location
    read.side_effect = [cached, LocationError("network_error"), cached, fix()]
    with pytest.raises(LocationError, match="network_error"):
        await manager.refresh("child-1")

    state = manager.state("child-1")
    state.next_attempt = 0
    await manager._run("child-1", manual=False)
    assert state.refresh_state == "failed"
    assert state.last_error == "network_error"

    await manager._run("child-1", manual=False)
    assert state.refresh_state == "idle"
    assert state.last_error is None


@pytest.mark.parametrize("error", [AuthenticationError("secret"), SessionExpiredError("secret"), LocationError("network_error")])
async def test_safe_failure_logging_and_recovery(manager, error, caplog):
    manager.coordinator.client.async_get_location.side_effect = error
    await manager._run("child-1", manual=False)
    state = manager.state("child-1")
    assert state.last_error in {"auth_expired", "network_error"}
    state.next_attempt = 0
    await manager._run("child-1", manual=False)
    assert caplog.text.count("location check failed") == 1
    assert "secret" not in caplog.text
    if isinstance(error, (AuthenticationError, SessionExpiredError)):
        manager.coordinator._create_auth_notification.assert_awaited()
    state.next_attempt = 0
    manager.coordinator.client.async_get_location.side_effect = None
    await manager._run("child-1", manual=False)
    assert state.last_error is None
    assert state.refresh_state == "idle"
    assert "location recovered" in caplog.text


async def test_overlapping_requests_are_rejected_and_unload_cancels_work(manager):
    entered = asyncio.Event()
    async def waiting(**kwargs):
        entered.set()
        await asyncio.Event().wait()
    manager.coordinator.client.async_get_location.side_effect = waiting
    manager.start()
    await entered.wait()
    manager._tick()
    with pytest.raises(LocationError, match="refresh_in_progress"):
        await manager.refresh("child-1")
    assert manager.coordinator.client.async_get_location.await_count == 1
    await manager.async_cleanup()
    assert not manager.tasks
    with pytest.raises(LocationError, match="location_tracking_disabled"):
        await manager.refresh("child-1")


async def test_total_request_timeout_is_bounded(manager, monkeypatch):
    monkeypatch.setattr("custom_components.familylink.location.MAX_REFRESH_SECONDS", .001)
    async def waiting(**kwargs):
        await asyncio.Event().wait()
    manager.coordinator.client.async_get_location.side_effect = waiting
    with pytest.raises(LocationError, match="request_timeout"):
        await manager.refresh("child-1")
    assert not manager.tasks


async def test_unknown_child_and_disabled_master_do_no_io(manager):
    with pytest.raises(LocationError, match="unknown_child"):
        await manager.refresh("other-child")
    manager.coordinator._location_tracking_enabled = False
    with pytest.raises(LocationError, match="location_tracking_disabled"):
        await manager.refresh("child-1")
    manager.coordinator.client.async_get_location.assert_not_awaited()


@pytest.mark.parametrize("target", [{"entity_id": "sensor.missing"}, {"entity_id": "sensor.target", "child_id": "other-child"}])
async def test_bad_service_target_never_fans_out(manager, hass, target):
    await async_setup_services(hass, manager.coordinator)
    hass.states.async_set("sensor.target", "fresh", {"child_id": "child-1"})
    with pytest.raises(HomeAssistantError, match="target"):
        await hass.services.async_call(DOMAIN, "refresh_location", target, blocking=True)
    manager.coordinator.client.async_get_location.assert_not_awaited()


@pytest.mark.parametrize("google_age", ["bad", "nan", -1])
async def test_bad_google_threshold_uses_conservative_default(manager, google_age):
    manager.auto_refresh = True
    manager.max_age = 60
    manager.coordinator.client.async_get_location.side_effect = [fix(age=600, freshness_threshold_ms=google_age), fix()]
    await manager._run("child-1", manual=False)
    assert manager.coordinator.client.async_get_location.await_args_list[1].kwargs["mode"] == "FORCE"


async def test_closed_scheduler_does_not_restart_requests(manager):
    await manager.async_cleanup()
    manager._tick()
    manager.coordinator.client.async_get_location.assert_not_awaited()


async def test_location_interval_is_independent(manager, hass, freezer, monkeypatch):
    create_background_task = hass.async_create_background_task

    def legacy_create_background_task(coro, name):
        return create_background_task(coro, name)

    monkeypatch.setattr(hass, "async_create_background_task", legacy_create_background_task)
    manager.interval = 30
    assert manager.coordinator.update_interval != timedelta(seconds=30)
    manager.start()
    await asyncio.gather(*manager.tasks.values())
    freezer.tick(timedelta(seconds=31))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    if manager.tasks:
        await asyncio.gather(*manager.tasks.values())
    assert manager.coordinator.client.async_get_location.await_count == 2
    assert all(c.kwargs["mode"] == "DO_NOT_REFRESH" for c in manager.coordinator.client.async_get_location.await_args_list)


async def test_boolean_coordinates_are_not_a_measurement(manager):
    manager._accept("child-1", fix(latitude=True))
    assert manager.state("child-1").invalid_reason == "invalid_coordinates"
    assert not manager.current("child-1")


async def test_empty_service_target_is_not_all_children(manager, hass):
    await async_setup_services(hass, manager.coordinator)
    with pytest.raises(HomeAssistantError, match="target"):
        await hass.services.async_call(DOMAIN, "refresh_location", {"child_id": ""}, blocking=True)
    manager.coordinator.data = {}
    with pytest.raises(HomeAssistantError, match="No supervised children"):
        await hass.services.async_call(DOMAIN, "refresh_location", {}, blocking=True)
    manager.coordinator.client.async_get_location.assert_not_awaited()


async def test_provider_failure_is_visible_even_with_a_fresh_fix(manager):
    manager.coordinator.client.async_get_location.side_effect = [fix(age=600), fix(reachability=1)]
    with pytest.raises(LocationError, match="device_unreachable"):
        await manager.refresh("child-1")
    assert manager.quality("child-1") == "fresh"
    assert manager.state("child-1").refresh_state == "failed"
    assert manager.state("child-1").last_completed is None
