"""Filora Living Manager: licence, updates, backup and rollback for Filora Home."""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import logging
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

from aiohttp import ClientError, ClientTimeout
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from homeassistant.components import persistent_notification as pn
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import updater
from .const import *  # noqa: F403

_LOGGER = logging.getLogger(__name__)
PLATFORMS = ["update", "sensor"]
RUN = f"{DOMAIN}_run"  # facts about this run of the hub; they survive a reload of this integration, not a restart

WORDS = {
    "no_release": "There is no newer version for this home.", "changed": "The offered version changed. Read what is new and try again.",
    "scene_running": "A scene is running. Try again in a minute.", "busy": "An update is already being installed.", "offline": "The update service could not be reached.",
    "not_signed": "The update is not signed by Filora Living and was refused.", "bad_release": "The update is not valid and was refused.",
    "withdrawn": "This version was withdrawn.", "checksum_mismatch": "The download was damaged and was refused.", "bad_package": "The download was damaged and was refused.",
    "self_test": "The new version did not pass its own test and was refused.", "downgrade": "This version is not newer than the installed one.",
    "snapshot_failed": "No safe copy of the current version could be made, so nothing was changed.", "swap_failed": "The files could not be replaced. The previous version is still in place.",
    "finish_first": "The last update is not finished yet. Restart the hub and open Filora Home once.", "no_backup": "There is no earlier version to go back to.",
}


def _b64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def verify_signed(text: str):
    """Content of "<body>.<signature>" when Filora Living signed it, else None."""
    try:
        body, sig = text.split(".")
        Ed25519PublicKey.from_public_bytes(base64.b64decode(PUBLIC_KEY_B64)).verify(_b64u(sig), body.encode())
        return json.loads(_b64u(body))
    except Exception:  # noqa: BLE001
        return None


def verify_token(token: str):
    """Return payload if the signature is valid and the token is within grace, else None."""
    p = verify_signed(token)
    try:
        return p if time.time() <= p["grace_until"] else None
    except (KeyError, TypeError):  # not a licence token
        return None


def load_features(pkg_dir: Path):
    """The features table of the installed Filora Home (its features.py), or None when it has none yet.

    There is only one table; the Manager never keeps a copy. Runs in the executor.
    """
    try:
        spec = importlib.util.spec_from_file_location("filora_home_features", pkg_dir / "features.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:  # noqa: BLE001 - older or missing package
        return None


class Manager:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        self.hass, self.entry = hass, entry
        self.features = None
        self.session = async_get_clientsession(hass)
        self.api = entry.data.get(CONF_API, API)
        self.token: str | None = entry.data.get("token")
        self.files = updater.Files(hass.config.path())
        self.state, self.installed, self.back = {}, None, None
        self.version: str | None = None  # this Manager's own version, from its manifest
        self.run = hass.data.setdefault(RUN, {"lock": asyncio.Lock(), "print": None, "changed": False, "hub_ok": False, "checking": False})
        self.loaded_channel = self.channel
        self.coordinator = DataUpdateCoordinator(
            hass, _LOGGER, name=DOMAIN, update_method=self.refresh,
            update_interval=timedelta(hours=CHECK_HOURS))

    @property
    def channel(self):
        return self.entry.options.get(CONF_CHANNEL, "stable")

    @property
    def mode(self):
        return "auto" if self.entry.options.get(CONF_MODE) == "auto" else "ask"

    async def _do(self, fn, *args):
        return await self.hass.async_add_executor_job(fn, *args)

    # ---- what is installed ----
    def _look(self):
        target = self.files.rollback_target()
        return (self.files.read_state(), updater.installed_version(self.files.pkg),
                updater.installed_version(target) if target else None, load_features(self.files.pkg), updater.installed_version(Path(__file__).parent))

    async def look(self):
        self.state, self.installed, self.back, self.features, self.version = await self._do(self._look)

    def report(self):
        """?v=<installed Filora Home>&m=<this Manager>, so the owner sees which version each home runs. Only what is known."""
        q = urlencode({k: x for k, x in (("v", self.installed), ("m", self.version)) if x})
        return "?" + q if q else ""

    async def prepare(self):
        """First thing after a start: finish an interrupted swap and remember what this run has in memory."""
        if await self._do(self.files.recover):
            _LOGGER.error("An update was interrupted. The previous Filora Home was put back; restart to load it")
            self.notify("The last update was interrupted and the previous version was put back. Restart to finish.")
        if self.run["print"] is None:
            self.run["print"] = await self._do(self.files.running_print)
        await self.look()

    @property
    def restart_needed(self):
        return bool(self.run["changed"] and self.state.get("restart"))

    def notify(self, text):
        pn.async_create(self.hass, text, title="Filora Living", notification_id="filora_update")

    # ---- the licence service ----
    async def activate(self):
        from homeassistant.helpers.instance_id import async_get as _iid
        r = await self.session.post(f"{self.api}/v1/activate", timeout=ClientTimeout(total=30), json={
            "key": self.entry.data[CONF_KEY], "home_id": await _iid(self.hass)})
        data = await r.json()
        if r.status != 200:
            raise UpdateFailed(data.get("error", "activation_failed"))
        self.token = data["token"]
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, "token": self.token})

    async def refresh(self):
        await self.look()
        if self.state.get("state") == "pending" and self.run["hub_ok"] and time.time() - self.state.get("at", 0) > CONFIRM_SECONDS:
            await self._do(self.files.confirm, self.state.get("to"))
            await self.look()
        answer, latest, problem = {}, None, None
        try:
            await self.activate()
            r = await self.session.get(f"{self.api}/v1/releases/{self.channel}/latest{self.report()}", timeout=ClientTimeout(total=30), headers={"Authorization": f"Bearer {self.token}"})
            answer = await r.json() if r.status == 200 else {}
        except (ClientError, TimeoutError, asyncio.TimeoutError, ValueError) as err:
            # offline: keep working on the stored token while within grace
            if self.token and verify_token(self.token):
                return {"latest": None, "withdrawn": [], "problem": "offline", "licence": verify_token(self.token), "offline": True}
            raise UpdateFailed(str(err)) from err
        if answer.get("version"):
            try:
                latest = updater.read_release(answer, verify_signed)
            except updater.UpdateError as err:
                problem = str(err)
                _LOGGER.warning("The offered Filora Home release was refused: %s", problem)
        gone = [str(v) for v in answer.get("withdrawn") or []] if isinstance(answer.get("withdrawn"), list) else []
        return {"latest": latest, "withdrawn": gone, "problem": problem, "licence": verify_token(self.token), "offline": False}

    @property
    def offer(self):
        """The release this home may install now, or None."""
        latest = (self.coordinator.data or {}).get("latest")
        return latest if latest and updater.is_newer(latest["version"], self.installed) else None

    # ---- when ----
    def scene_running(self):
        now, home = time.time(), self.hass.data.get(PACKAGE) or {}
        scenes = [t.timestamp() for t in (dt_util.parse_datetime(s.state) for s in self.hass.states.async_all("scene")) if t]
        scripts = [s.last_changed.timestamp() for s in self.hass.states.async_all("script") if s.state == "on"]
        return bool(home.get("locks_busy")) or updater.scene_running(now, until=home.get("scene_until", 0), scenes=scenes, scripts=scripts)

    # ---- update and rollback ----
    async def install(self, version=None):
        """Install the newest release. version: the one the person read about; another one is never installed instead."""
        if self.run["lock"].locked():
            raise updater.UpdateError("busy")
        async with self.run["lock"]:
            await self.coordinator.async_refresh()  # always install the newest release, never a stale one
            data, rel = self.coordinator.data or {}, self.offer
            if not self.coordinator.last_update_success or data.get("offline"):
                raise updater.UpdateError("offline")
            if not rel:
                raise updater.UpdateError(data.get("problem") or "no_release")
            if version and version != rel["version"]:
                raise updater.UpdateError("changed")
            if self.scene_running():
                raise updater.UpdateError("scene_running")
            try:
                r = await self.session.get(f"{self.api}/v1/files/{rel['file']}", timeout=ClientTimeout(total=300), headers={"Authorization": f"Bearer {self.token}"})
                if r.status != 200:
                    raise updater.UpdateError("withdrawn" if r.status == 410 else "offline")
                blob = await r.content.read(updater.MAX_ZIP + 1) if r.content_length is None else await r.read()
            except (ClientError, TimeoutError, asyncio.TimeoutError) as err:
                raise updater.UpdateError("offline") from err
            if self.scene_running():  # one may have started during the download
                raise updater.UpdateError("scene_running")
            await self._do(self.files.install, blob, rel, self.run["print"])
            self.run["hub_ok"] = False
            await self._changed(f"Filora Home {rel['version']} is installed.")

    async def rollback(self, reason="asked"):
        if self.run["lock"].locked():
            raise updater.UpdateError("busy")
        async with self.run["lock"]:
            if reason == "asked" and self.scene_running():
                raise updater.UpdateError("scene_running")
            state = await self._do(self.files.rollback, self.run["print"], reason)
            await self._changed(f"Filora Home went back to version {state['to']}.")

    async def _changed(self, text):
        """Files were replaced. When only the screen changed, loading it again is enough; otherwise the hub must restart."""
        self.run["changed"] = True
        await self.look()
        self.notify(text + (" Restart the hub to finish." if self.restart_needed else ""))
        if not self.restart_needed:
            for e in self.hass.config_entries.async_entries(PACKAGE):
                if e.state is ConfigEntryState.LOADED:
                    await self.hass.config_entries.async_reload(e.entry_id)
            self.hass.async_create_task(self.check_health())
        self.coordinator.async_update_listeners()

    async def restart(self):
        if self.scene_running():
            raise updater.UpdateError("scene_running")
        await self.hass.services.async_call("homeassistant", "restart", {}, blocking=False)

    # ---- does the new version start? ----
    def _panel_readable(self):
        try:
            return updater.PANEL_TAG in (self.files.pkg / updater.PANEL_JS).read_text(encoding="utf-8")[-4000:]
        except (OSError, ValueError):
            return False

    async def _healthy(self):
        entries = [e for e in self.hass.config_entries.async_entries(PACKAGE) if not e.disabled_by]
        if not entries:
            return True  # Filora Home is not set up (yet): there is nothing that has to start
        readable = await self._do(self._panel_readable)  # a file is never read in the hub's main loop
        return updater.health(entry_loaded=any(e.state is ConfigEntryState.LOADED for e in entries),
                              panel_registered=PANEL_PATH in (self.hass.data.get("frontend_panels") or {}), panel_readable=readable)

    async def check_health(self, *_):
        """After an update: if Filora Home does not start, put the previous version back by itself."""
        if self.state.get("state") != "pending" or self.restart_needed or self.run["checking"]:
            return
        self.run["checking"] = True
        try:
            for _try in range(HEALTH_TRIES):
                if await self._healthy():
                    self.run["hub_ok"] = True
                    return
                await asyncio.sleep(HEALTH_WAIT)
            await self.undo("health")
        finally:
            self.run["checking"] = False

    async def undo(self, reason):
        """Automatic rollback. It happens once per update: afterwards the update is no longer open."""
        _LOGGER.error("Filora Home %s did not start (%s); going back to the previous version", self.state.get("to"), reason)
        try:
            await self.rollback(reason)
        except updater.UpdateError as err:
            _LOGGER.error("The automatic rollback was not possible: %s", err)
            self.notify("The last update did not start and the previous version could not be put back. Please contact Filora Living.")
            return
        self.notify("The last update did not start, so the previous version was put back.")
        if self.restart_needed:  # the panel is not there to ask anybody
            await self.hass.services.async_call("homeassistant", "restart", {}, blocking=False)

    async def panel_report(self, version, ok):
        """A screen in the home says whether the new panel really shows."""
        if self.state.get("state") != "pending" or self.restart_needed or version != self.state.get("to"):
            return
        if ok:
            await self._do(self.files.confirm, version)
            await self.look()
        elif not self.run["lock"].locked():
            await self.undo("panel")

    # ---- automatic homes ----
    async def auto(self, *_):
        if dt_util.now().hour not in AUTO_HOURS or self.run["lock"].locked() or self.scene_running():
            return
        if updater.auto_install(self.mode, self.offer, self.installed, self.state):
            try:
                await self.install()
            except updater.UpdateError as err:
                _LOGGER.warning("The automatic update was not installed: %s", err)

    # ---- for the panel ----
    def status(self, admin):
        data, rel, s = self.coordinator.data or {}, self.offer, self.state
        return {
            "ok": True, "admin": admin, "current": self.installed, "new": rel["version"] if rel else None, "notes": rel["notes"] if rel else None,
            "state": s.get("state"), "to": s.get("to"), "from": s.get("from"), "reason": s.get("reason"), "restart": self.restart_needed, "back": self.back,
            "mode": self.mode, "withdrawn": self.installed in (data.get("withdrawn") or []), "problem": data.get("problem"), "busy": self.run["lock"].locked(),
        }

    def set_mode(self, mode):
        self.hass.config_entries.async_update_entry(self.entry, options={**self.entry.options, CONF_MODE: mode})


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from . import ws

    mgr = Manager(hass, entry)
    # These come before the licence service is asked: an update must be checked even when the internet is down.
    await mgr.prepare()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = mgr
    await ws.async_register(hass)
    entry.async_on_unload(async_at_started(hass, mgr.check_health))
    await mgr.coordinator.async_config_entry_first_refresh()

    async def _guard(work):
        try:
            await work
        except updater.UpdateError as err:
            raise HomeAssistantError(WORDS.get(str(err), str(err))) from err

    async def _check(call: ServiceCall): await mgr.coordinator.async_request_refresh()
    async def _install(call: ServiceCall): await _guard(mgr.install())
    async def _rollback(call: ServiceCall): await _guard(mgr.rollback())
    hass.services.async_register(DOMAIN, "check_update", _check)
    hass.services.async_register(DOMAIN, "install_update", _install)
    hass.services.async_register(DOMAIN, "rollback", _rollback)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(async_track_time_interval(hass, mgr.auto, timedelta(minutes=30)))

    async def _options(h, e):
        if mgr.channel != mgr.loaded_channel:
            await h.config_entries.async_reload(e.entry_id)

    entry.async_on_unload(entry.add_update_listener(_options))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return ok
