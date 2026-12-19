"""Application configuration: load, validate, migrate and save.

The file is plain JSON so it can be provisioned by IT tooling. Credentials
(API keys, tokens, passwords, client secrets) are kept in the operating
system's credential store (Windows Credential Manager, macOS Keychain, Secret
Service on Linux) whenever one is available; the JSON then only holds a
``"__keyring__"`` marker.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import socket
import tempfile
import uuid
from pathlib import Path
from typing import Any

from croniter import croniter

from . import plugins
from .devices.catalog import LEGACY_ANALYZER_NAMES, find_profile

log = logging.getLogger("labsync.config")

CONFIG_VERSION = 2
KEYRING_MARKER = "__keyring__"
KEYRING_SERVICE = "LabSync"
# Simulation mode keeps its own copies of keys and passwords, so a key entered while simulating
# (a test environment's setup code, say) never replaces the one live deliveries use.
SIMULATION_KEYRING_SERVICE = "LabSync-Simulation"
SECRET_FIELDS = ("api_key", "token", "password", "client_secret")

TRANSPORT_TYPES = ("tcp_server", "tcp_client", "serial")
DESTINATION_TYPES = ("http", "fhir", "hl7_mllp", "file")  # built in; plugins can add more
IMAGING_DESTINATION_TYPES = ("dicom", "dicomweb")  # built in; plugins can add more
THEMES = ("system", "light", "dark")
SCHEDULE_MODES = ("realtime", "interval", "cron")
AUTH_METHODS = ("none", "api_key", "bearer", "basic", "oauth2")


def default_config() -> dict[str, Any]:
    return {
        "config_version": CONFIG_VERSION,
        "instance_id": f"LABSYNC-{socket.gethostname()[:20].upper()}",
        "app_name": "LabSync",
        "auto_start": True,
        "start_minimized": False,
        "minimize_to_tray": True,
        "check_updates": True,
        "log_level": "INFO",
        "retention_days": 0,
        "theme": "system",
        "list_text_size": "normal",  # small, normal, large, larger (on top of the screen's scaling)
        "instruments_view": "grid",  # Instruments page: "grid" (cards) or "list"
        "devices": [],
        "destinations": [],
        "orders": {"provider": "none", "url": "", "timeout": 10, "auth": {"method": "none"}},
        "imaging": default_imaging(),
        "plugins": plugins.default_plugin_settings(),
    }


def default_imaging() -> dict[str, Any]:
    """The imaging module: a DICOM storage node that forwards images to one or more destinations."""
    return {
        "enabled": False,
        "ae_title": "LABSYNC",
        "port": 11113,  # avoids 104 and 11112, which PACS and cloud PACS communicators commonly use
        "bind_address": "0.0.0.0",
        "accept_unknown_nodes": False,
        "local_nodes": [],  # [{"name", "ae_title", "ip"}] added on site
        # [{"id", "type": "dicom"|"dicomweb"|<plugin type>, "name", "enabled", ...}], see new_imaging_destination
        "destinations": [],
        "batch_max_instances": 10,
        "batch_max_bytes": 40 * 1024 * 1024,  # stays under the common 50 MB reverse-proxy upload limit
        "parallel_sends": 3,  # requests in flight at once per HTTPS destination (C-STORE always 1)
        "request_timeout_seconds": 300,
        "hold_retry_days": 7,
        "retention_days": 7,  # delivered images are deleted after this; undelivered never
        "min_free_disk_mb": 2048,  # refuse new images below this much free space
    }


def new_device(profile_id: str = "generic_astm", name: str = "", port: int = 5000) -> dict[str, Any]:
    profile = find_profile(profile_id)
    transport: dict[str, Any] = {"type": "tcp_server", "host": "0.0.0.0", "port": port}
    if profile and profile.transport == "serial":
        transport = {"type": "serial", "port": "COM1" if os.name == "nt" else "/dev/ttyUSB0", **profile.serial}
    return {
        "id": f"dev-{uuid.uuid4().hex[:8]}",
        "name": name or (profile.label if profile else "Analyzer"),
        "profile": profile_id,
        "enabled": True,
        "transport": transport,
        "options": {},
    }


def new_destination(dest_type: str = "http", name: str = "") -> dict[str, Any]:
    labels = {"http": "REST endpoint", "fhir": "FHIR server", "hl7_mllp": "LIS (HL7)", "file": "Export folder"}
    owner = None if dest_type in labels else plugins.lab_destination_owner({}, dest_type, only_enabled=False)
    if dest_type not in labels and owner is None:
        raise ValueError(f"unknown destination type {dest_type!r}")
    base: dict[str, Any] = {
        "id": f"dst-{uuid.uuid4().hex[:8]}",
        "name": name or labels.get(dest_type) or owner[0].lab_destination_types[dest_type],
        "type": dest_type,
        "enabled": True,
        "schedule": {"mode": "realtime", "interval_minutes": 15, "cron": "0 * * * *"},
        "devices": [],
        "include_qc": False,
        "max_attempts": 0,
    }
    if dest_type == "http":
        base.update({"url": "", "method": "POST", "payload_format": "labsync", "timeout": 30, "verify_tls": True,
                     "ca_bundle": "", "headers": {}, "batch_size": 1, "include_attachments": False,
                     "auth": {"method": "none"}})
    elif dest_type == "fhir":
        base.update({"url": "", "timeout": 30, "verify_tls": True, "ca_bundle": "", "headers": {},
                     "auth": {"method": "none"}})
    elif dest_type == "hl7_mllp":
        base.update({"host": "", "port": 2575, "timeout": 30, "hl7_version": "2.5.1", "receiving_app": "",
                     "receiving_facility": "", "sending_facility": ""})
    elif dest_type == "file":
        base.update({"folder": "", "format": "json"})
    elif owner is not None:
        extra = owner[0].new_lab_destination(dest_type)
        if name:
            extra.pop("name", None)
        base.update(extra)
    return base


def new_imaging_destination(dest_type: str = "dicom", name: str = "") -> dict[str, Any]:
    base: dict[str, Any] = {"id": f"img-{uuid.uuid4().hex[:6]}", "type": dest_type, "enabled": True}
    if dest_type == "dicom":
        base.update(name=name or "DICOM node", ae_title="", host="", port=104)
    elif dest_type == "dicomweb":
        base.update(name=name or "DICOMweb server", url="", verify_tls=True, ca_bundle="", headers={},
                    auth={"method": "none"})
    else:
        owner = plugins.imaging_destination_owner({}, dest_type, only_enabled=False)
        if owner is None:
            raise ValueError(f"unknown imaging destination type {dest_type!r}")
        base.update(owner[0].new_imaging_destination(dest_type))
        base["id"] = dest_type if dest_type.isidentifier() else base["id"]
        if name:
            base["name"] = name
    return base


class ConfigError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------


class SecretStore:
    def __init__(self, enabled: bool = True, service: str | None = None):
        if service is None:
            from . import paths

            service = SIMULATION_KEYRING_SERVICE if paths.simulation_active() else KEYRING_SERVICE
        self.service = service
        self._kr = None
        if enabled and not os.environ.get("LABSYNC_NO_KEYRING"):
            try:
                import keyring
                from keyring.backends import fail

                backend = keyring.get_keyring()
                if not isinstance(backend, fail.Keyring) and "null" not in type(backend).__name__.lower():
                    self._kr = keyring
            except Exception:  # pragma: no cover - depends on the OS
                self._kr = None

    @property
    def available(self) -> bool:
        return self._kr is not None

    def get(self, key: str) -> str:
        if self._kr is None:
            return ""
        try:
            return self._kr.get_password(self.service, key) or ""
        except Exception:
            log.warning("could not read secret %s from the credential store", key)
            return ""

    def set(self, key: str, value: str) -> bool:
        if self._kr is None:
            return False
        try:
            if value:
                self._kr.set_password(self.service, key, value)
            else:
                try:
                    self._kr.delete_password(self.service, key)
                except Exception:
                    pass
            return True
        except Exception:
            log.warning("could not store secret %s in the credential store", key)
            return False


def _secret_slots(cfg: dict[str, Any]):
    """Yield (container dict, field name, keyring key) for every secret-bearing field."""
    for dest in cfg.get("destinations", []):
        auth = dest.get("auth") or {}
        for f in SECRET_FIELDS:
            if f in auth:
                yield auth, f, f"{dest.get('id')}:{f}"
    orders_auth = (cfg.get("orders") or {}).get("auth") or {}
    for f in SECRET_FIELDS:
        if f in orders_auth:
            yield orders_auth, f, f"orders:{f}"
    for dest in (cfg.get("imaging") or {}).get("destinations") or []:
        auth = dest.get("auth") or {}
        for f in SECRET_FIELDS:
            if f in auth:
                yield auth, f, f"imaging:{dest.get('id')}:{f}"
    yield from plugins.secret_slots(cfg)


# ---------------------------------------------------------------------------
# Migration from LabSync 1.x
# ---------------------------------------------------------------------------


def migrate_v1(old: dict[str, Any]) -> dict[str, Any]:
    cfg = default_config()
    cfg["instance_id"] = old.get("instance_id") or cfg["instance_id"]
    cfg["app_name"] = old.get("app_name") or "LabSync"
    cfg["auto_start"] = bool(old.get("auto_start", False))
    profile = LEGACY_ANALYZER_NAMES.get(old.get("analyzer_type", ""), "generic_astm")
    dev = new_device(profile, port=int(old.get("port", 5000)))
    dev["transport"] = {"type": "tcp_server", "host": "0.0.0.0", "port": int(old.get("port", 5000))}
    if old.get("analyzer_type"):
        dev["options"]["legacy_analyzer_type"] = old["analyzer_type"]
    cfg["devices"].append(dev)
    ext = old.get("external_server") or {}
    if ext.get("url"):
        dest = new_destination("http", "External server")
        dest["enabled"] = bool(ext.get("enabled", False))
        dest["url"] = ext["url"].rstrip("/") + ("/" + ext["endpoint_path"].lstrip("/") if ext.get("endpoint_path") else "")
        dest["method"] = str(ext.get("http_method", "POST")).upper()
        dest["payload_format"] = "legacy"  # keep the exact JSON shape existing servers expect
        method = ext.get("auth_method", "api_key")
        auth: dict[str, Any] = {"method": "none"}
        if method == "api_key" and ext.get("api_key"):
            auth = {"method": "api_key", "header": ext.get("api_key_header", "X-API-Key"), "api_key": ext["api_key"]}
        elif method == "bearer_token":
            auth = {"method": "bearer", "token": ext.get("bearer_token", "")}
        elif method == "basic_auth":
            auth = {"method": "basic", "username": ext.get("username", ""), "password": ext.get("password", "")}
        elif method == "oauth2":
            auth = {"method": "oauth2", "token_url": ext.get("oauth2_token_url", ""), "client_id": ext.get("client_id", ""),
                    "client_secret": ext.get("client_secret", ""), "scope": ext.get("scope", "")}
        elif method == "custom_header":
            dest["headers"] = {ext.get("custom_header_name", "X-Custom"): ext.get("custom_header_value", "")}
        dest["auth"] = auth
        freq = ext.get("sync_frequency", "realtime")
        if freq == "cron":
            dest["schedule"] = {"mode": "cron", "cron": ext.get("cron_expression") or ext.get("cron_schedule") or "0 * * * *"}
        elif freq == "scheduled":
            h, m = int(ext.get("scheduled_hour", 0) or 0), int(ext.get("scheduled_minute", 0) or 0)
            dest["schedule"] = {"mode": "cron", "cron": f"{m} {h} * * *"}
        else:
            dest["schedule"] = {"mode": "realtime"}
        cfg["destinations"].append(dest)
    return cfg


def migrate_sections(raw: dict[str, Any]) -> dict[str, Any]:
    """Settings written by the first imaging build: a top-level ``serenity`` section and
    ``send_to_serenity``/``dicom_destinations`` under imaging. Both now belong to the
    Serenity plugin and the imaging destinations list."""
    raw = copy.deepcopy(raw)
    old = raw.pop("serenity", None)
    if isinstance(old, dict):
        pl = raw.setdefault("plugins", {})
        current = pl.get("serenity") or {}
        settings = {k: v for k, v in old.items() if k != "enabled"}
        settings["enabled"] = bool(old.get("url") and old.get("enabled", True))
        pl["serenity"] = {**settings, **current}
    img = raw.get("imaging")
    if isinstance(img, dict) and ("send_to_serenity" in img or "dicom_destinations" in img):
        dests = list(img.get("destinations") or [])
        paired = bool(((raw.get("plugins") or {}).get("serenity") or {}).get("enabled"))
        if img.pop("send_to_serenity", False) and paired and not any(d.get("type") == "serenity" for d in dests):
            dests.append({"id": "serenity", "type": "serenity", "name": "Serenity", "enabled": True})
        for d in img.pop("dicom_destinations", None) or []:
            dests.append({**d, "type": "dicom"})
        img["destinations"] = dests
    return raw


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate(cfg: dict[str, Any]) -> list[str]:
    """Return a list of human-readable problems; empty means valid."""
    problems: list[str] = []
    ids: set[str] = set()
    listen: dict[tuple[str, int], str] = {}
    for dev in cfg.get("devices", []):
        name = dev.get("name") or dev.get("id")
        if not dev.get("id"):
            problems.append(f"device {name!r} has no id")
        elif dev["id"] in ids:
            problems.append(f"duplicate id {dev['id']!r}")
        ids.add(dev.get("id", ""))
        if find_profile(dev.get("profile", "")) is None:
            problems.append(f"device {name!r}: unknown profile {dev.get('profile')!r}")
        t = dev.get("transport") or {}
        ttype = t.get("type")
        if ttype not in TRANSPORT_TYPES:
            problems.append(f"device {name!r}: transport type must be one of {', '.join(TRANSPORT_TYPES)}")
        elif ttype in ("tcp_server", "tcp_client"):
            try:
                port = int(t.get("port", 0))
                if not 1 <= port <= 65535:
                    raise ValueError
            except (TypeError, ValueError):
                problems.append(f"device {name!r}: port must be 1-65535")
                port = 0
            if ttype == "tcp_client" and not t.get("host"):
                problems.append(f"device {name!r}: analyzer host/IP is required for a client connection")
            if ttype == "tcp_server" and dev.get("enabled", True) and port:
                key = (t.get("host") or "0.0.0.0", port)
                if key in listen:
                    problems.append(f"devices {listen[key]!r} and {name!r} both listen on port {port}")
                listen[key] = name
        elif ttype == "serial" and not t.get("port"):
            problems.append(f"device {name!r}: serial port is required")
    for dest in cfg.get("destinations", []):
        name = dest.get("name") or dest.get("id")
        if dest.get("id") in ids:
            problems.append(f"duplicate id {dest.get('id')!r}")
        ids.add(dest.get("id", ""))
        dtype = dest.get("type")
        if dtype not in DESTINATION_TYPES:
            owner = plugins.lab_destination_owner(cfg, dtype or "", only_enabled=False)
            if owner is None:
                problems.append(f"destination {name!r}: type must be one of {', '.join(DESTINATION_TYPES)}")
                continue
            if "plugins" in cfg and not plugins.is_enabled(cfg, owner[0].id):
                problems.append(f"destination {name!r}: turn on the {owner[0].name} integration first "
                                "(Settings > Integrations)")
        if dtype in ("http", "fhir"):
            url = str(dest.get("url", ""))
            if not url.startswith(("http://", "https://")):
                problems.append(f"destination {name!r}: URL must start with http:// or https://")
            auth = dest.get("auth") or {}
            if auth.get("method", "none") not in AUTH_METHODS:
                problems.append(f"destination {name!r}: unknown auth method {auth.get('method')!r}")
            if auth.get("method") == "oauth2" and not auth.get("token_url"):
                problems.append(f"destination {name!r}: OAuth2 token URL is required")
        elif dtype == "hl7_mllp" and not dest.get("host"):
            problems.append(f"destination {name!r}: host is required")
        elif dtype == "file" and not dest.get("folder"):
            problems.append(f"destination {name!r}: folder is required")
        sched = dest.get("schedule") or {}
        mode = sched.get("mode", "realtime")
        if mode not in SCHEDULE_MODES:
            problems.append(f"destination {name!r}: schedule must be realtime, interval or cron")
        elif mode == "cron" and not croniter.is_valid(str(sched.get("cron", ""))):
            problems.append(f"destination {name!r}: invalid cron expression {sched.get('cron')!r}")
        elif mode == "interval":
            try:
                if float(sched.get("interval_minutes", 0)) <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                problems.append(f"destination {name!r}: interval must be a positive number of minutes")
    problems.extend(_validate_imaging(cfg, listen))
    for plugin, settings in plugins.enabled(cfg):
        problems.extend(plugin.validate(settings))
    return problems


def _same_instruments(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """True when two destinations both take results from at least one instrument (no list = every instrument)."""
    da, db = set(a.get("devices") or []), set(b.get("devices") or [])
    return not da or not db or bool(da & db)


def delivery_notes(cfg: dict[str, Any]) -> list[str]:
    """Warnings about where results go that don't stop saving.

    - an integration is set up (paired) but no destination sends results to it;
    - results reach an integration's platform twice: through the integration's own
      destination and through a REST/FHIR destination pointed at the same server.
    """
    notes: list[str] = []
    dests = [d for d in cfg.get("destinations") or [] if d.get("enabled", True)]
    for plugin, settings in plugins.enabled(cfg):
        if not plugin.lab_destination_types or not plugin.configured(settings):
            continue
        own = [d for d in dests if d.get("type") in plugin.lab_destination_types]
        web = [d for d in dests if d.get("type") in ("http", "fhir") and plugin.reaches(str(d.get("url", "")), settings)]
        if not own and not web:
            notes.append(f"{plugin.name} is set up under Settings > Integrations, but no results go to it yet. "
                         f"Add a destination of type {plugin.name} under Delivery.")
        for o in own:
            for w in web:
                if _same_instruments(o, w):
                    notes.append(f"Results will reach {plugin.name} twice: through the {o.get('name')!r} destination "
                                 f"and through {w.get('name')!r}, which points at the same server. Turn one of them "
                                 f"off; the {plugin.name} destination is the usual choice.")
    return notes


def add_destinations_for_setup(cfg: dict[str, Any], plugin_id: str) -> list[str]:
    """An integration was just set up: add its result and image destinations, as people expect after pairing.

    A results destination is not added when an enabled REST/FHIR destination already sends to the same server
    (results would arrive twice). Returns the names of what was added.
    """
    plugin = plugins.get(plugin_id)
    if plugin is None:
        return []
    settings = plugins.settings_for(cfg, plugin_id)
    added: list[str] = []
    dests = cfg.setdefault("destinations", [])
    already = any(d.get("type") in plugin.lab_destination_types or
                  (d.get("enabled", True) and d.get("type") in ("http", "fhir") and
                   plugin.reaches(str(d.get("url", "")), settings))
                  for d in dests)
    if not already:
        for dtype in plugin.lab_destination_types:
            dests.append(new_destination(dtype))
            added.append(f"{dests[-1]['name']} (results)")
            break
    if plugin.imaging_destination_types:
        img = cfg.setdefault("imaging", default_imaging())
        idests = img.setdefault("destinations", [])
        for dtype in plugin.imaging_destination_types:
            if not any(d.get("type") == dtype for d in idests):
                idests.append(new_imaging_destination(dtype))
                added.append(f"{idests[-1].get('name', plugin.name)} (images)")
    return added


def _validate_imaging(cfg: dict[str, Any], listen: dict[tuple[str, int], str]) -> list[str]:
    img = cfg.get("imaging") or {}
    if not img.get("enabled"):
        return []
    problems: list[str] = []
    ae = str(img.get("ae_title") or "").strip()
    if not ae or len(ae) > 16 or "\\" in ae or any(ord(c) < 32 or ord(c) > 126 for c in ae):
        problems.append("imaging: AE title must be 1-16 plain characters")
    try:
        port = int(img.get("port", 0))
        if not 1 <= port <= 65535:
            raise ValueError
    except (TypeError, ValueError):
        problems.append("imaging: DICOM port must be 1-65535")
        return problems
    for (_host, p), name in listen.items():
        if p == port:
            problems.append(f"imaging: DICOM port {port} is also used by instrument {name!r}")
    problems.extend(validate_imaging_destinations(cfg, img.get("destinations") or []))
    return problems


def validate_imaging_destinations(cfg: dict[str, Any], dests: list[dict[str, Any]]) -> list[str]:
    problems = []
    seen: set[str] = set()
    for d in dests:
        name = d.get("name") or d.get("id")
        if not d.get("id") or d["id"] in seen:
            problems.append(f"imaging: destination {name!r} needs a unique id")
        seen.add(d.get("id", ""))
        dtype = d.get("type", "dicom")
        if dtype == "dicom":
            if not d.get("host") or not d.get("ae_title") or not d.get("port"):
                problems.append(f"imaging: destination {name!r} needs AE title, host and port")
        elif dtype == "dicomweb":
            if not str(d.get("url", "")).startswith(("http://", "https://")):
                problems.append(f"imaging: destination {name!r}: URL must start with http:// or https://")
        else:
            owner = plugins.imaging_destination_owner(cfg, dtype, only_enabled=False)
            if owner is None:
                problems.append(f"imaging: destination {name!r} has unknown type {dtype!r}")
            elif "plugins" in cfg and not plugins.is_enabled(cfg, owner[0].id):
                problems.append(f"imaging: destination {name!r}: turn on the {owner[0].name} integration first")
    return problems


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


class ConfigManager:
    def __init__(self, path: Path, secrets: SecretStore | None = None):
        self.path = Path(path)
        self.secrets = secrets or SecretStore()
        self.data: dict[str, Any] = default_config()
        self.migrated_from: int | None = None
        self.unresolved_secrets: set[str] = set()

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            self.data = default_config()
            self.save()
            return self.data
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            backup = self.path.with_suffix(".corrupt.json")
            try:
                self.path.replace(backup)
            except OSError:
                pass
            log.error("configuration file was unreadable (%s); a backup was kept at %s", exc, backup)
            self.data = default_config()
            self.save()
            return self.data
        if int(raw.get("config_version", 1)) < 2:
            backup = self.path.with_name("config.v1.backup.json")
            if not backup.exists():
                backup.write_text(json.dumps(raw, indent=2), encoding="utf-8")
            raw = migrate_v1(raw)
            self.migrated_from = 1
            log.info("migrated configuration from LabSync 1.x (backup at %s)", backup)
        raw = migrate_sections(raw)
        merged = default_config()
        merged.update(raw)
        # Sections added after a file was written get their new keys' defaults
        merged["imaging"] = {**default_imaging(), **(raw.get("imaging") if isinstance(raw.get("imaging"), dict) else {})}
        merged_plugins = plugins.default_plugin_settings()
        for pid, settings in (raw.get("plugins") or {}).items():
            if isinstance(settings, dict):
                merged_plugins[pid] = {**merged_plugins.get(pid, {"enabled": False}), **settings}
        merged["plugins"] = merged_plugins
        self.data = merged
        self._resolve_secrets(self.data)
        if self.migrated_from:
            self.save()
        return self.data

    def _resolve_secrets(self, cfg: dict[str, Any]) -> None:
        for container, f, key in _secret_slots(cfg):
            if container.get(f) == KEYRING_MARKER:
                value = self.secrets.get(key)
                container[f] = value
                if not value:
                    self.unresolved_secrets.add(key)
                    log.warning("secret %s is not in this account's credential store; deliveries that need it"
                                " are held until it is entered again", key)

    def save(self, data: dict[str, Any] | None = None) -> None:
        if data is not None:
            self.data = data
        to_disk = copy.deepcopy(self.data)
        for container, f, key in _secret_slots(to_disk):
            value = container.get(f) or ""
            if value and value != KEYRING_MARKER and self.secrets.set(key, value):
                container[f] = KEYRING_MARKER
                self.unresolved_secrets.discard(key)
            elif not value and key in self.unresolved_secrets:
                # It was in the credential store but could not be read this time (another account, a
                # service, a locked store). Keep pointing at it rather than erase it from the file.
                container[f] = KEYRING_MARKER
        to_disk["config_version"] = CONFIG_VERSION
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".config-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(to_disk, fh, indent=2)
            if os.name != "nt":
                os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self.data)
