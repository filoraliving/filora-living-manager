"""Filora Living Manager: licence, updates, backup and rollback for Filora Home."""
from __future__ import annotations
import base64, io, json, logging, shutil, time, zipfile, hashlib
from datetime import timedelta
from pathlib import Path

from aiohttp import ClientError
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.components import persistent_notification as pn

from .const import *

_LOGGER = logging.getLogger(__name__)
PLATFORMS = ["update", "sensor"]


def _b64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def verify_token(token: str):
    """Return payload if the signature is valid and the token is within grace, else None."""
    try:
        body, sig = token.split(".")
        Ed25519PublicKey.from_public_bytes(base64.b64decode(PUBLIC_KEY_B64)).verify(_b64u(sig), body.encode())
        p = json.loads(_b64u(body))
        return p if time.time() <= p["grace_until"] else None
    except Exception:  # noqa: BLE001
        return None


class Manager:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        self.hass, self.entry = hass, entry
        self.session = async_get_clientsession(hass)
        self.api = entry.data.get(CONF_API, API)
        self.token: str | None = entry.data.get("token")
        self.coordinator = DataUpdateCoordinator(
            hass, _LOGGER, name=DOMAIN, update_method=self.refresh,
            update_interval=timedelta(hours=CHECK_HOURS))

    @property
    def channel(self):
        return self.entry.options.get(CONF_CHANNEL, "stable")

    @property
    def pkg_dir(self) -> Path:
        return Path(self.hass.config.path("custom_components", PACKAGE))

    @property
    def backup_dir(self) -> Path:
        return Path(self.hass.config.path("filora_backups"))

    def installed_version(self):
        try:
            return json.loads((self.pkg_dir / "manifest.json").read_text())["version"]
        except Exception:  # noqa: BLE001
            return None

    async def activate(self):
        from homeassistant.helpers.instance_id import async_get as _iid
        r = await self.session.post(f"{self.api}/v1/activate", json={
            "key": self.entry.data[CONF_KEY], "home_id": await _iid(self.hass)})
        data = await r.json()
        if r.status != 200:
            raise UpdateFailed(data.get("error", "activation_failed"))
        self.token = data["token"]
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, "token": self.token})

    async def refresh(self):
        try:
            await self.activate()
            r = await self.session.get(f"{self.api}/v1/releases/{self.channel}/latest")
            latest = await r.json() if r.status == 200 else {}
        except (ClientError, TimeoutError) as err:
            # offline: keep working on the stored token while within grace
            if self.token and verify_token(self.token):
                return {"latest": None, "licence": verify_token(self.token), "offline": True}
            raise UpdateFailed(str(err)) from err
        return {"latest": latest, "licence": verify_token(self.token), "offline": False}

    async def install(self):
        data = self.coordinator.data or {}
        latest = (data.get("latest") or {})
        if not latest.get("version"):
            raise UpdateFailed("no_release")
        r = await self.session.get(f"{self.api}/v1/files/{latest['file']}", headers={"Authorization": f"Bearer {self.token}"})
        if r.status != 200:
            raise UpdateFailed(f"download_{r.status}")
        blob = await r.read()
        if latest.get("sha256") and hashlib.sha256(blob).hexdigest() != latest["sha256"]:
            raise UpdateFailed("checksum_mismatch")
        await self.hass.async_add_executor_job(self._swap, blob, latest["version"])
        pn.async_create(self.hass, f"Filora Home {latest['version']} is installed. Restart to finish (a backup of the previous version is kept for rollback).", title="Filora Living", notification_id="filora_update")

    def _swap(self, blob: bytes, version: str):
        self.backup_dir.mkdir(exist_ok=True)
        if self.pkg_dir.exists():
            dest = self.backup_dir / f"{PACKAGE}-{self.installed_version() or 'unknown'}"
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(self.pkg_dir, dest)
        tmp = self.pkg_dir.with_name(PACKAGE + "_new")
        if tmp.exists():
            shutil.rmtree(tmp)
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            z.extractall(tmp)
        if not (tmp / "manifest.json").exists():
            shutil.rmtree(tmp)
            raise UpdateFailed("bad_package")
        if self.pkg_dir.exists():
            shutil.rmtree(self.pkg_dir)
        tmp.rename(self.pkg_dir)

    def _rollback(self):
        backups = sorted(self.backup_dir.glob(f"{PACKAGE}-*"), key=lambda p: p.stat().st_mtime) if self.backup_dir.exists() else []
        if not backups:
            raise UpdateFailed("no_backup")
        if self.pkg_dir.exists():
            shutil.rmtree(self.pkg_dir)
        shutil.copytree(backups[-1], self.pkg_dir)
        return backups[-1].name

    async def rollback(self):
        name = await self.hass.async_add_executor_job(self._rollback)
        pn.async_create(self.hass, f"Rolled back to {name}. Restart to finish.", title="Filora Living", notification_id="filora_update")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    mgr = Manager(hass, entry)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = mgr
    await mgr.coordinator.async_config_entry_first_refresh()

    async def _check(call: ServiceCall): await mgr.coordinator.async_request_refresh()
    async def _install(call: ServiceCall): await mgr.install()
    async def _rollback(call: ServiceCall): await mgr.rollback()
    hass.services.async_register(DOMAIN, "check_update", _check)
    hass.services.async_register(DOMAIN, "install_update", _install)
    hass.services.async_register(DOMAIN, "rollback", _rollback)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(lambda h, e: h.config_entries.async_reload(e.entry_id)))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return ok
