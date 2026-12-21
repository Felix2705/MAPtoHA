"""Data update coordinator for Bosch MAP5000."""
from datetime import timedelta
import time

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import MAP5000Client, MAP5000ConnectionError, MAP5000AuthError
from .const import (
    DEFAULT_NAME_REFRESH_INTERVAL,
    DOMAIN,
    LOGGER,
    MIN_NAME_REFRESH_COOLDOWN,
)
from .parser import normalize_siid, parse_config_dict, parse_infrastructure_dict


class MAP5000DataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching MAP5000 data."""

    def __init__(self, hass: HomeAssistant, client: MAP5000Client, update_interval: int, names_mapping: dict = None) -> None:
        """Initialize."""
        super().__init__(
            hass,
            LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=update_interval),
        )
        self.client = client
        self.file_names_mapping = dict(names_mapping or {})
        self.api_names_mapping: dict[str, str] = {}
        self.names_mapping: dict[str, str] = dict(self.file_names_mapping)
        self.areas = {}
        self.devices = {}
        self.incidents = {}
        self._last_name_refresh: float | None = None
        self._known_siids: set[str] = set()

    def get_name(self, siid: str, fallback: str = "") -> str:
        """Resolve a plain-text name for a SIID using normalized variants."""
        if not siid:
            return fallback
        clean = siid.lstrip("/")
        norm = normalize_siid(clean)
        for key in (siid, clean, norm, f"/{norm}"):
            if key in self.names_mapping and self.names_mapping[key]:
                return self.names_mapping[key]
        return fallback

    def _should_refresh_names(self, areas: dict, devices: dict, now: float) -> bool:
        """Determine whether plain-text names should be fetched from the panel."""
        if self._last_name_refresh is None:
            return True
        elapsed = now - self._last_name_refresh
        if elapsed >= DEFAULT_NAME_REFRESH_INTERVAL:
            return True
        if elapsed >= MIN_NAME_REFRESH_COOLDOWN:
            current_siids = set(areas.keys()) | set(devices.keys())
            new_siids = current_siids - self._known_siids
            if any(not self.get_name(siid) for siid in new_siids):
                return True
        return False

    async def _async_refresh_names(self, areas: dict, devices: dict) -> None:
        """Fetch plain-text area and detector names directly from the MAP5000 panel."""
        now = time.monotonic()
        self._last_name_refresh = now
        self._known_siids.update(areas.keys())
        self._known_siids.update(devices.keys())

        new_api_names: dict[str, str] = {}
        fetch_succeeded = False

        try:
            config_data = await self.client.get_config()
            if isinstance(config_data, dict):
                parse_config_dict(config_data, new_api_names)
                fetch_succeeded = True
        except Exception as err:
            LOGGER.debug("MAP5000 /config name fetch failed: %s", err)

        missing_names = any(
            not (
                siid in new_api_names
                or normalize_siid(siid) in new_api_names
            )
            for siid in (*areas.keys(), *devices.keys())
        )
        if not fetch_succeeded or not new_api_names or missing_names:
            try:
                infra_data = await self.client.get_infrastructure()
                if isinstance(infra_data, dict):
                    parse_infrastructure_dict(infra_data, new_api_names)
                    fetch_succeeded = True
            except Exception as err:
                LOGGER.debug("MAP5000 /infrastructure name fetch failed: %s", err)

        if not fetch_succeeded:
            return

        if new_api_names:
            self.api_names_mapping = new_api_names

        combined = dict(self.file_names_mapping)
        combined.update(self.api_names_mapping)
        if combined != self.names_mapping:
            self.names_mapping = combined
            LOGGER.info(
                "Updated MAP5000 plain-text names directly from panel (%d mapping keys).",
                len(self.api_names_mapping),
            )
            self._sync_device_registry_names(areas, devices)

    def _sync_device_registry_names(self, areas: dict, devices: dict) -> None:
        """Update existing Home Assistant device registry names when panel names change."""
        if self.hass is None:
            return
        dev_reg = dr.async_get(self.hass)
        for siid in (*areas.keys(), *devices.keys()):
            resolved_name = self.get_name(siid)
            if not resolved_name:
                continue
            device_entry = dev_reg.async_get_device(identifiers={(DOMAIN, siid)})
            if device_entry and device_entry.name != resolved_name:
                dev_reg.async_update_device(device_entry.id, name=resolved_name)

    async def _async_update_data(self):
        """Fetch data from MAP5000."""
        try:
            # Fetch essential data
            # MAP5000 API endpoints might return collections or require specific paths depending on /desc.
            # Assuming standard endpoints based on documentation.
            areas_data = await self.client.get_areas()
            devices_data = await self.client.get_devices()
            incidents_data = await self.client.get_incidents()

            # Process responses safely
            new_areas = self._parse_resource_list(areas_data)
            new_devices = self._parse_resource_list(devices_data)
            new_incidents = self._parse_resource_list(incidents_data)

            # If we previously had devices/areas and API suddenly returns empty lists (e.g. during panel reboot/startup),
            # treat it as a temporary update failure instead of clearing all devices.
            if self.devices and not new_devices:
                LOGGER.warning("MAP5000 API returned empty device list (panel rebooting?). Preserving previous state.")
                raise UpdateFailed("MAP5000 API returned empty device list during panel startup")

            if self.areas and not new_areas:
                LOGGER.warning("MAP5000 API returned empty areas list (panel rebooting?). Preserving previous state.")
                raise UpdateFailed("MAP5000 API returned empty areas list during panel startup")

            if self._should_refresh_names(new_areas, new_devices, time.monotonic()):
                await self._async_refresh_names(new_areas, new_devices)

            self.areas = new_areas
            self.devices = new_devices
            self.incidents = new_incidents

            return {
                "areas": self.areas,
                "devices": self.devices,
                "incidents": self.incidents,
            }
        except MAP5000AuthError as err:
            raise UpdateFailed(f"Authentication failed: {err}") from err
        except MAP5000ConnectionError as err:
            raise UpdateFailed(f"Error communicating with MAP5000: {err}") from err
        except UpdateFailed:
            raise
        except Exception as err:
            raise UpdateFailed(f"Unexpected error: {err}") from err
            
    def _parse_resource_list(self, data: dict) -> dict:
        """Parse MAP5000 resource list format into a dict keyed by @self."""
        result = {}
        if not data:
            return result
            
        items = data.get("list", [])
            
        for item in items:
            siid = item.get("@self")
            if siid:
                # Strip the leading slash for the ID
                clean_id = siid.lstrip("/")
                result[clean_id] = item
                
        return result
