"""Safe update and rollback of Filora Home: files and rules only.

No Home Assistant imports, so everything here can be tested anywhere. All functions are blocking (run them in the
executor). The order of one update is always: check the package, test it, keep a checked copy of the current version,
swap, and remember that the new version still has to prove that it starts.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import time
import zipfile
from pathlib import Path

PACKAGE = "filora_home"
PANEL_JS = "frontend/filora-home-panel.js"
PANEL_TAG = "filora-home-panel"
REQUIRED = ("manifest.json", "__init__.py", "const.py", "panel.py", "ws.py", "features.py", "config_flow.py", PANEL_JS)
MAX_ZIP, MAX_UNPACKED, MAX_FILES = 30 * 2**20, 120 * 2**20, 500
KEEP_BACKUPS = 3
STATE_FILE = "update_state.json"
_VERSION = re.compile(r"^(\d{1,4})\.(\d{1,4})\.(\d{1,4})(?:-(beta|rc)(\d{1,3}))?$")


class UpdateError(Exception):
    """The reason is a short code; the panel has the words for it."""


# ---- versions ----
def version_key(v):
    """Sortable key, or None. 0.5.0-rc1 comes before 0.5.0."""
    m = _VERSION.match(str(v or ""))
    if not m:
        return None
    pre = {"beta": 0, "rc": 1, None: 2}[m[4]]
    return int(m[1]), int(m[2]), int(m[3]), pre, int(m[5] or 0)


def is_newer(new, old):
    a, b = version_key(new), version_key(old)
    return a is not None and (b is None or a > b)


# ---- the signed release ----
def clean_notes(notes):
    """{"en": [...], "ar": [...]} with plain text lines only."""
    out = {}
    for lang in ("en", "ar"):
        rows = (notes or {}).get(lang) if isinstance(notes, dict) else None
        out[lang] = [str(x)[:300] for x in rows if isinstance(x, str) and x.strip()][:20] if isinstance(rows, list) else []
    return out


def read_release(answer, verify):
    """What the release service offers, believed only when its signature is right.

    verify(text) returns the signed content or None. Everything used later comes from the signed part.
    """
    p = verify((answer or {}).get("signed") or "")
    if not isinstance(p, dict) or p.get("typ") != "release":
        raise UpdateError("not_signed")
    if version_key(p.get("version")) is None or not re.fullmatch(r"[0-9a-f]{64}", str(p.get("sha256") or "")):
        raise UpdateError("bad_release")
    return {"version": p["version"], "sha256": p["sha256"], "file": f"{p['version']}/{PACKAGE}.zip", "notes": clean_notes(p.get("notes"))}


# ---- the package ----
def _manifest(folder: Path):
    try:
        m = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        return m if isinstance(m, dict) else {}
    except (OSError, ValueError):
        return {}


def installed_version(pkg: Path):
    return _manifest(pkg).get("version")


def unpack(blob: bytes, sha256: str, dest: Path):
    """Unpack only a package that is exactly the signed one and stays inside its own folder."""
    if len(blob) > MAX_ZIP:
        raise UpdateError("bad_package")
    if hashlib.sha256(blob).hexdigest() != sha256:
        raise UpdateError("checksum_mismatch")
    shutil.rmtree(dest, ignore_errors=True)
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            infos = z.infolist()
            if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > MAX_UNPACKED:
                raise UpdateError("bad_package")
            for i in infos:
                parts = i.filename.replace("\\", "/").split("/")
                if i.filename.startswith("/") or ":" in i.filename or ".." in parts or stat.S_ISLNK(i.external_attr >> 16):
                    raise UpdateError("bad_package")
            dest.mkdir(parents=True)
            z.extractall(dest)
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError) as err:
        shutil.rmtree(dest, ignore_errors=True)
        raise UpdateError("bad_package") from err
    except UpdateError:
        shutil.rmtree(dest, ignore_errors=True)
        raise


def self_test(folder: Path, version: str):
    """The new version must look complete and readable before it may replace the working one."""
    m = _manifest(folder)
    if m.get("domain") != PACKAGE or m.get("version") != version:
        raise UpdateError("self_test")
    for name in REQUIRED:
        f = folder / name
        if not f.is_file() or not f.stat().st_size:
            raise UpdateError("self_test")
    try:
        for f in sorted(folder.rglob("*.py")):
            compile(f.read_bytes(), str(f), "exec")
        for f in sorted(folder.rglob("*.json")):
            json.loads(f.read_text(encoding="utf-8"))
        spec = importlib.util.spec_from_file_location("filora_home_selftest_features", folder / "features.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        rows = mod.public(frozenset())["rows"]
        js = (folder / PANEL_JS).read_text(encoding="utf-8")
    except UpdateError:
        raise
    except Exception as err:  # noqa: BLE001 - whatever is wrong, it must not be installed
        raise UpdateError("self_test") from err
    if not rows or f"customElements.define('{PANEL_TAG}'" not in js[-4000:]:
        raise UpdateError("self_test")  # a cut-off panel file has lost its last lines
    for c in folder.rglob("__pycache__"):
        shutil.rmtree(c, ignore_errors=True)


def fingerprint(folder: Path, skip_panel=False):
    """Content of every file. skip_panel leaves out what a running home reads fresh (the screen, the version number)."""
    out = {}
    for f in sorted(folder.rglob("*")):
        rel = f.relative_to(folder).as_posix()
        if not f.is_file() or "__pycache__" in rel or rel.endswith(".DS_Store"):
            continue
        if skip_panel and rel.startswith(("frontend/", "brand/")):
            continue
        data = f.read_bytes()
        if skip_panel and rel == "manifest.json":
            data = json.dumps({k: v for k, v in json.loads(data).items() if k != "version"}, sort_keys=True).encode()
        out[rel] = hashlib.sha256(data).hexdigest()
    return out


class Files:
    """The files of one home: the installed package, the kept copies and the note about the last update."""

    def __init__(self, config: str):
        self.pkg = Path(config) / "custom_components" / PACKAGE
        self.backups = Path(config) / "filora_backups"
        self.state_file = self.backups / STATE_FILE

    # -- the note
    def read_state(self):
        try:
            s = json.loads(self.state_file.read_text(encoding="utf-8"))
            return s if isinstance(s, dict) else {}
        except (OSError, ValueError):
            return {}

    def write_state(self, state):
        self.backups.mkdir(exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, self.state_file)
        return state

    # -- copies
    def snapshot(self):
        """Keep a copy of the working version, and check the copy. Returns its version (None: nothing installed yet)."""
        if not self.pkg.exists():
            return None
        ver = installed_version(self.pkg)
        if version_key(ver) is None:
            raise UpdateError("snapshot_failed")
        dest, tmp = self.backups / f"{PACKAGE}-{ver}", self.backups / "_snapshot"
        try:
            self.backups.mkdir(exist_ok=True)
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(self.pkg, tmp, ignore=shutil.ignore_patterns("__pycache__"))
            if fingerprint(tmp) != fingerprint(self.pkg):
                raise UpdateError("snapshot_failed")
            shutil.rmtree(dest, ignore_errors=True)
            tmp.rename(dest)
            os.utime(dest)
        except OSError as err:
            raise UpdateError("snapshot_failed") from err
        return ver

    def copies(self):
        """Kept versions, newest copy first."""
        if not self.backups.exists():
            return []
        rows = [p for p in self.backups.glob(f"{PACKAGE}-*") if p.is_dir() and version_key(installed_version(p))]
        return sorted(rows, key=lambda p: p.stat().st_mtime, reverse=True)

    def rollback_target(self):
        """The version that a rollback brings back: the one before the last update, else the newest older copy. Never a newer one."""
        now, copies = installed_version(self.pkg), self.copies()
        before = self.read_state().get("from")
        rows = [p for p in copies if version_key(now) is None or is_newer(now, installed_version(p))]
        return next((p for p in rows if installed_version(p) == before), rows[0] if rows else None)

    def _prune(self, keep):
        others = [p for p in self.copies() if installed_version(p) not in keep]
        for p in others[max(0, KEEP_BACKUPS - len(keep)):]:
            shutil.rmtree(p, ignore_errors=True)

    # -- the swap
    def _swap(self, new: Path):
        """Put `new` in place. If anything goes wrong the old version goes back."""
        old = self.backups / "_old"
        shutil.rmtree(old, ignore_errors=True)
        had = self.pkg.exists()
        try:
            if had:
                self.pkg.rename(old)
            self.pkg.parent.mkdir(exist_ok=True)
            new.rename(self.pkg)
        except OSError as err:
            if had and old.exists():
                shutil.rmtree(self.pkg, ignore_errors=True)
                old.rename(self.pkg)
            raise UpdateError("swap_failed") from err
        shutil.rmtree(old, ignore_errors=True)

    def recover(self):
        """The power went off in the middle of a swap: the working version is still next to the copies."""
        old = self.backups / "_old"
        if old.exists() and not self.pkg.exists():
            old.rename(self.pkg)
            return True
        return False

    def running_print(self):
        """Content that a running home keeps in memory. Taken once at the start, compared after every change."""
        return fingerprint(self.pkg, True) if self.pkg.exists() else {}

    def install(self, blob: bytes, release: dict, running: dict, now=None):
        """One complete update. Any error leaves the installed version untouched."""
        cur = installed_version(self.pkg)
        if self.read_state().get("state") == "pending":
            raise UpdateError("finish_first")
        if cur and not is_newer(release["version"], cur):
            raise UpdateError("downgrade")
        new = self.backups / "_new"
        self.backups.mkdir(exist_ok=True)
        try:
            unpack(blob, release["sha256"], new)
            self_test(new, release["version"])
            before = self.snapshot()
            restart = running != fingerprint(new, True)
            old_state = self.read_state()
            self.write_state({"state": "pending", "from": before, "to": release["version"], "at": int(now or time.time()),
                              "restart": restart, "notes": release.get("notes"), "avoid": old_state.get("avoid") or []})
            try:
                self._swap(new)
            except UpdateError:
                self.write_state(old_state)
                raise
        finally:
            shutil.rmtree(new, ignore_errors=True)
        self._prune({release["version"], before})
        return self.read_state()

    def rollback(self, running: dict, reason="asked", now=None):
        """Bring back the version from before. The version we leave is never installed automatically again."""
        src = self.rollback_target()
        if not src:
            raise UpdateError("no_backup")
        target, left = installed_version(src), installed_version(self.pkg)
        new = self.backups / "_new"
        shutil.rmtree(new, ignore_errors=True)
        try:
            shutil.copytree(src, new)
            if fingerprint(new) != fingerprint(src):
                raise UpdateError("snapshot_failed")
            restart = running != fingerprint(new, True)
            self._swap(new)
        except OSError as err:
            raise UpdateError("swap_failed") from err
        finally:
            shutil.rmtree(new, ignore_errors=True)
        old = self.read_state()
        avoid = [v for v in (old.get("avoid") or []) if v != left][-9:] + ([left] if left else [])
        return self.write_state({"state": "rolled_back", "reason": reason, "from": left, "to": target, "at": int(now or time.time()), "restart": restart, "avoid": avoid})

    def confirm(self, version):
        """The new version showed itself on a screen: the update is finished."""
        s = self.read_state()
        if s.get("state") == "pending" and s.get("to") == version:
            s["state"] = "ok"
            self.write_state(s)
            return True
        return False


# ---- when ----
SCENE_SECONDS, SCRIPT_SECONDS = 90, 900


def scene_running(now, *, until=0, scenes=(), scripts=()):
    """Is the home in the middle of something? scenes: last start times. scripts: start times of the ones running now.

    A script that has been on for a very long time is a permanent one, and must not block updates forever.
    """
    return until > now or any(0 <= now - t < SCENE_SECONDS for t in scenes) or any(now - t < SCRIPT_SECONDS for t in scripts)


def auto_install(mode, latest, installed, state):
    """Only a home that was set to automatic, and never a version that this home already had to leave."""
    return bool(mode == "auto" and latest and is_newer(latest["version"], installed) and latest["version"] not in (state.get("avoid") or [])
                and state.get("state") != "pending")


def health(*, entry_loaded, panel_registered, panel_readable):
    return bool(entry_loaded and panel_registered and panel_readable)
