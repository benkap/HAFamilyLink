"""Register the read-only Lovelace card when Home Assistant has a frontend."""
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.core import HomeAssistant

try:
	from homeassistant.components.http import StaticPathConfig
except ImportError:  # Home Assistant 2023.10 through 2024.6
	StaticPathConfig = None

FRONTEND = Path(__file__).parent / "frontend"
URL = "/familylink_dashboard"
CARD = "familylink-usage-card.js"
REGISTERED = "familylink_dashboard_registered"


async def async_register_dashboard(hass: HomeAssistant) -> None:
	if REGISTERED in hass.data or "frontend" not in hass.config.components:
		return
	if StaticPathConfig is None:
		hass.http.register_static_path(URL, str(FRONTEND), cache_headers=False)
	else:
		await hass.http.async_register_static_paths([StaticPathConfig(URL, str(FRONTEND), cache_headers=False)])
	file_stat = await hass.async_add_executor_job((FRONTEND / CARD).stat)
	add_extra_js_url(hass, f"{URL}/{CARD}?v={file_stat.st_mtime_ns}")
	hass.data[REGISTERED] = True
