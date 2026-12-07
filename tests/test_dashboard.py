"""Compatibility tests for registration of the read-only dashboard card."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.familylink import dashboard


@pytest.mark.parametrize("modern", [False, True])
async def test_dashboard_registers_its_resource_once(hass, monkeypatch, modern):
	"""Use the HTTP static path API appropriate to the installed HA version."""
	hass.config.components.add("frontend")
	hass.http = SimpleNamespace(register_static_path=Mock(), async_register_static_paths=AsyncMock())
	static_config = Mock() if modern else None
	monkeypatch.setattr(dashboard, "StaticPathConfig", static_config)
	add_url = Mock()
	monkeypatch.setattr(dashboard, "add_extra_js_url", add_url)

	await dashboard.async_register_dashboard(hass)
	await dashboard.async_register_dashboard(hass)

	if modern:
		static_config.assert_called_once_with(dashboard.URL, str(dashboard.FRONTEND), cache_headers=False)
		hass.http.async_register_static_paths.assert_awaited_once_with([static_config.return_value])
		hass.http.register_static_path.assert_not_called()
	else:
		hass.http.register_static_path.assert_called_once_with(
			dashboard.URL, str(dashboard.FRONTEND), cache_headers=False
		)
		hass.http.async_register_static_paths.assert_not_awaited()
	add_url.assert_called_once()
	assert add_url.call_args.args[1].startswith(f"{dashboard.URL}/{dashboard.CARD}?v=")
