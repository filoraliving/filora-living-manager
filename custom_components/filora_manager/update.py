from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from .const import DOMAIN


async def async_setup_entry(hass, entry, add):
    add([FiloraUpdate(hass.data[DOMAIN][entry.entry_id])])


class FiloraUpdate(UpdateEntity):
    _attr_has_entity_name = True
    _attr_name = "Filora Home update"
    _attr_supported_features = UpdateEntityFeature.INSTALL
    _attr_should_poll = False

    def __init__(self, mgr):
        self.mgr = mgr
        self._attr_unique_id = f"{mgr.entry.entry_id}_update"

    async def async_added_to_hass(self):
        self.async_on_remove(self.mgr.coordinator.async_add_listener(self.async_write_ha_state))

    @property
    def installed_version(self):
        return self.mgr.installed_version()

    @property
    def latest_version(self):
        l = (self.mgr.coordinator.data or {}).get("latest") or {}
        return l.get("version") or self.installed_version

    async def async_install(self, version, backup, **kw):
        await self.mgr.install()
