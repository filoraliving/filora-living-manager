from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.exceptions import HomeAssistantError

from . import WORDS
from .const import DOMAIN
from .updater import UpdateError


async def async_setup_entry(hass, entry, add):
    add([FiloraUpdate(hass.data[DOMAIN][entry.entry_id])])


class FiloraUpdate(UpdateEntity):
    _attr_has_entity_name = True
    _attr_name = "Filora Home update"
    _attr_supported_features = UpdateEntityFeature.INSTALL | UpdateEntityFeature.RELEASE_NOTES
    _attr_should_poll = False

    def __init__(self, mgr):
        self.mgr = mgr
        self._attr_unique_id = f"{mgr.entry.entry_id}_update"

    async def async_added_to_hass(self):
        self.async_on_remove(self.mgr.coordinator.async_add_listener(self.async_write_ha_state))

    @property
    def installed_version(self):
        return self.mgr.installed

    @property
    def latest_version(self):
        offer = self.mgr.offer  # only a signed, newer release that this home may have
        return offer["version"] if offer else self.mgr.installed

    async def async_release_notes(self):
        offer = self.mgr.offer
        if not offer:
            return None
        return "\n\n".join("\n".join(f"- {x}" for x in offer["notes"][lang]) for lang in ("en", "ar"))

    async def async_install(self, version, backup, **kw):
        try:
            await self.mgr.install(self.latest_version)
        except UpdateError as err:
            raise HomeAssistantError(WORDS.get(str(err), str(err))) from err
