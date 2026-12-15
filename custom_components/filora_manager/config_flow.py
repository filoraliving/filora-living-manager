from __future__ import annotations
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.instance_id import async_get as iid
from .const import *


class FlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input:
            key = user_input[CONF_KEY].strip()
            try:
                r = await async_get_clientsession(self.hass).post(f"{API}/v1/activate", json={"key": key, "home_id": await iid(self.hass)})
                d = await r.json()
                if r.status == 200:
                    return self.async_create_entry(title="Filora Living", data={CONF_KEY: key, "token": d["token"]})
                errors["base"] = "home_limit" if d.get("error") == "home_limit" else "invalid_key"
            except Exception:  # noqa: BLE001
                errors["base"] = "cannot_connect"
        return self.async_show_form(step_id="user", data_schema=vol.Schema({vol.Required(CONF_KEY): str}), errors=errors)

    @staticmethod
    def async_get_options_flow(entry):
        return Options(entry)


class Options(config_entries.OptionsFlow):
    def __init__(self, entry):
        self._entry = entry

    async def async_step_init(self, user_input=None):
        if user_input:
            return self.async_create_entry(data=user_input)
        cur = self._entry.options
        return self.async_show_form(step_id="init", data_schema=vol.Schema({
            vol.Required(CONF_CHANNEL, default=cur.get(CONF_CHANNEL, "stable")): vol.In(["stable", "beta"]),
            vol.Required(CONF_MODE, default=cur.get(CONF_MODE, "ask")): vol.In({"ask": "Ask me", "auto": "Update automatically"}),
        }))
