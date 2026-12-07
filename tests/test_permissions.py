"""Regression tests for Family Link write permissions and explicit targeting."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import entity_registry
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.familylink import async_setup_services
from custom_components.familylink.const import CONF_ALLOWED_USERS, DOMAIN, SERVICE_BLOCK_APP
from custom_components.familylink.permissions import async_check_entity_action
from conftest import TEST_CHILD_ID


@pytest.fixture
async def configured_service(hass, harness_coordinator, monkeypatch):
	"""Register a service and one child entity owned by its config entry."""
	entry = MockConfigEntry(domain=DOMAIN, options={CONF_ALLOWED_USERS: ["parent"]})
	entry.add_to_hass(hass)
	harness_coordinator.entry = entry
	await async_setup_services(hass, harness_coordinator)
	registry = entity_registry.async_get(hass)
	entity = registry.async_get_or_create("sensor", DOMAIN, "child-usage", config_entry=entry)
	other = MockConfigEntry(domain=DOMAIN)
	other.add_to_hass(hass)
	other_entity = registry.async_get_or_create("sensor", DOMAIN, "other-usage", config_entry=other)
	for entity_id in (entity.entity_id, other_entity.entity_id, "sensor.unregistered"):
		hass.states.async_set(entity_id, "10", {"child_id": TEST_CHILD_ID})
	parent = SimpleNamespace(id="parent", is_admin=False, permissions=Mock())
	parent.permissions.check_entity.return_value = True
	users = {
		"parent": parent,
		"guest": SimpleNamespace(id="guest", is_admin=False),
		"admin": SimpleNamespace(id="admin", is_admin=True),
	}
	monkeypatch.setattr(hass.auth, "async_get_user", AsyncMock(side_effect=users.get))
	return SimpleNamespace(
		entity=entity.entity_id, other=other_entity.entity_id, parent=parent, coordinator=harness_coordinator,
	)


async def _block_app(hass, user_id=None, **target):
	await hass.services.async_call(
		DOMAIN, SERVICE_BLOCK_APP, {"package_name": "com.example.app", **target},
		blocking=True, context=Context(user_id=user_id),
	)


async def test_named_child_can_be_controlled_by_authorized_user(hass, configured_service):
	"""Permissions are checked against the entity used to scope the API write."""
	setup = configured_service
	await _block_app(hass, "parent", entity_id=setup.entity)
	setup.parent.permissions.check_entity.assert_called_once_with(setup.entity, POLICY_CONTROL)
	setup.coordinator.client.async_block_app.assert_awaited_once_with(
		"com.example.app", account_id=TEST_CHILD_ID
	)


@pytest.mark.parametrize("case", ["raw", "batch", "mixed", "other", "unregistered", "missing_state", "no_child", "denied", "guest", "unknown"])
async def test_service_refuses_unscoped_or_unauthorized_users(hass, configured_service, case):
	setup = configured_service
	user_id = case if case in {"guest", "unknown"} else "parent"
	target = {"entity_id": setup.entity}
	if case == "raw":
		target = {"child_id": TEST_CHILD_ID}
	elif case == "batch":
		target = {"all_children": True}
	elif case == "mixed":
		target["child_id"] = TEST_CHILD_ID
	elif case == "other":
		target["entity_id"] = setup.other
	elif case == "unregistered":
		target["entity_id"] = "sensor.unregistered"
	elif case == "missing_state":
		hass.states.async_remove(setup.entity)
	elif case == "no_child":
		hass.states.async_set(setup.entity, "10")
	elif case == "denied":
		setup.parent.permissions.check_entity.return_value = False

	with pytest.raises(Unauthorized):
		await _block_app(hass, user_id, **target)
	setup.coordinator.client.async_block_app.assert_not_awaited()
	setup.coordinator.client.async_get_all_supervised_children.assert_not_awaited()


@pytest.mark.parametrize("target", [
	{}, {"child_id": ""}, {"child_id": "  "}, {"child_id": "None"},
	{"child_id": TEST_CHILD_ID, "all_children": True},
	{"entity_id": "sensor.missing"}, {"entity_id": "sensor.no_child"},
	{"entity_id": "sensor.unregistered", "child_id": "different-child"},
])
async def test_first_party_app_calls_require_a_clear_target(hass, configured_service, target):
	hass.states.async_set("sensor.no_child", "10")
	with pytest.raises(HomeAssistantError, match="target|Select one child"):
		await _block_app(hass, "admin", **target)
	configured_service.coordinator.client.async_block_app.assert_not_awaited()
	configured_service.coordinator.client.async_get_all_supervised_children.assert_not_awaited()


@pytest.mark.parametrize(("user_id", "allowed"), [
	("admin", True), ("parent", True), (None, True), ("guest", False), ("unknown", False),
])
async def test_entity_actions_respect_the_allowlist(hass, configured_service, user_id, allowed):
	entity = SimpleNamespace(
		_context=Context(user_id=user_id), hass=hass, coordinator=configured_service.coordinator,
		entity_id=configured_service.entity,
	)
	if allowed:
		await async_check_entity_action(entity)
	else:
		with pytest.raises(Unauthorized):
			await async_check_entity_action(entity)


async def test_unconfigured_allowlist_preserves_ha_entity_permissions(hass, configured_service):
	entry = configured_service.coordinator.entry
	hass.config_entries.async_update_entry(entry, options={CONF_ALLOWED_USERS: []})
	entity = SimpleNamespace(
		_context=Context(user_id="guest"), hass=hass, coordinator=configured_service.coordinator,
		entity_id=configured_service.entity,
	)
	await async_check_entity_action(entity)
	hass.auth.async_get_user.assert_not_awaited()
