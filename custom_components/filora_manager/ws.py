"""What the Filora Home panel may ask the Manager. Everybody may read; only an administrator may change anything."""
from __future__ import annotations

from pathlib import Path

import voluptuous as vol
from homeassistant.components import websocket_api

from . import updater
from .const import DOMAIN, STATIC_URL

_DONE = f"{DOMAIN}_ws"


def _mgr(hass):
    return next(iter((hass.data.get(DOMAIN) or {}).values()), None)


def _admin(connection):
    return bool(connection.user and connection.user.is_admin)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/status"})
@websocket_api.async_response
async def status(hass, connection, msg):
    mgr = _mgr(hass)
    connection.send_result(msg["id"], mgr.status(_admin(connection)) if mgr else {"ok": False})


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/action", vol.Required("do"): vol.In(("check", "install", "rollback", "restart", "mode")),
    vol.Optional("version"): str, vol.Optional("mode"): vol.In(("ask", "auto")),
})
@websocket_api.require_admin
@websocket_api.async_response
async def action(hass, connection, msg):
    mgr, do = _mgr(hass), msg["do"]
    if not mgr or (do == "install" and not msg.get("version")) or (do == "mode" and not msg.get("mode")):
        connection.send_result(msg["id"], {"ok": False, "error": "invalid"})
        return
    err = None
    try:
        if do == "check":
            await mgr.coordinator.async_refresh()
        elif do == "install":
            await mgr.install(msg["version"])
        elif do == "rollback":
            await mgr.rollback()
        elif do == "restart":
            await mgr.restart()
        else:
            mgr.set_mode(msg["mode"])
    except updater.UpdateError as e:
        err = str(e)
    connection.send_result(msg["id"], {**mgr.status(True), "ok": err is None, "error": err})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/panel_report", vol.Required("version"): str, vol.Required("ok"): bool})
@websocket_api.async_response
async def panel_report(hass, connection, msg):
    mgr = _mgr(hass)
    if mgr:
        await mgr.panel_report(msg["version"], msg["ok"])
    connection.send_result(msg["id"], {"ok": True})


async def async_register(hass):
    if hass.data.get(_DONE):
        return
    hass.data[_DONE] = True
    for cmd in (status, action, panel_report):
        websocket_api.async_register_command(hass, cmd)
    # A small watcher outside Filora Home: it still works when a new panel does not.
    from homeassistant.components.frontend import add_extra_js_url
    from homeassistant.components.http import StaticPathConfig

    await hass.http.async_register_static_paths([StaticPathConfig(STATIC_URL, str(Path(__file__).parent / "frontend"), False)])
    add_extra_js_url(hass, f"{STATIC_URL}/filora-watch.js")
