"""Authorize changes made by Family Link services and entity controls.

Adapted from noiwid/HAFamilyLink's MIT-licensed service and user permissions.
"""
from __future__ import annotations

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import entity_registry

from .const import CONF_ALLOWED_USERS, DOMAIN


async def async_verify_service_call(
	hass: HomeAssistant, entry: ConfigEntry, call: ServiceCall,
) -> None:
	"""Let admins act and scope other user-initiated calls to their entity."""
	context = call.context
	user = await hass.auth.async_get_user(context.user_id)
	if user is not None and user.is_admin:
		return
	allowed = entry.options.get(CONF_ALLOWED_USERS, [])
	if user is None or (allowed and user.id not in allowed):
		raise Unauthorized(context=context, permission=POLICY_CONTROL)

	entity_id = call.data.get("entity_id")
	if not entity_id or {"child_id", "device_id"} & call.data.keys() or call.data.get("all_children"):
		raise Unauthorized(context=context, entity_id=entity_id, permission=POLICY_CONTROL)

	registered = entity_registry.async_get(hass).async_get(entity_id)
	state = hass.states.get(entity_id)
	if (
		registered is None or registered.platform != DOMAIN
		or registered.config_entry_id != entry.entry_id
		or state is None or not state.attributes.get("child_id")
		or not user.permissions.check_entity(entity_id, POLICY_CONTROL)
	):
		raise Unauthorized(context=context, entity_id=entity_id, permission=POLICY_CONTROL)


async def async_check_entity_action(entity) -> None:
	"""Apply the entry's optional allowlist to button and switch actions."""
	context = entity._context
	if context is None or context.user_id is None:
		return
	allowed = entity.coordinator.entry.options.get(CONF_ALLOWED_USERS, [])
	if not allowed:
		return
	user = await entity.hass.auth.async_get_user(context.user_id)
	if user is None or (not user.is_admin and user.id not in allowed):
		raise Unauthorized(context=context, entity_id=entity.entity_id, permission=POLICY_CONTROL)
