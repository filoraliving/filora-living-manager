import time
from homeassistant.components.sensor import SensorEntity
from .const import DOMAIN
from . import verify_token


async def async_setup_entry(hass, entry, add):
    add([Licence(hass.data[DOMAIN][entry.entry_id])])


class Licence(SensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Filora licence"
    _attr_should_poll = False

    def __init__(self, mgr):
        self.mgr = mgr
        self._attr_unique_id = f"{mgr.entry.entry_id}_licence"

    async def async_added_to_hass(self):
        self.async_on_remove(self.mgr.coordinator.async_add_listener(self.async_write_ha_state))

    @property
    def native_value(self):
        p = verify_token(self.mgr.token or "")
        if not p:
            return "expired"
        return "active" if time.time() <= p["exp"] else "grace"

    @property
    def extra_state_attributes(self):
        p = verify_token(self.mgr.token or "") or {}
        out = {"entitlements": p.get("ent", []), "perpetual": p.get("perpetual", []), "valid_until": p.get("exp"), "grace_until": p.get("grace_until"), "channel": self.mgr.channel}
        f = self.mgr.features
        if f is not None:
            have = f.active_entitlements(self.native_value, out)
            out.update(packages=f.packages_of(have), features=f.unlocked_keys(have))
        return out
