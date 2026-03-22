from __future__ import annotations

import hashlib
import os
import secrets
from typing import Any, Optional, Union
from pathlib import Path

import yaml
from pydantic import BaseModel, Field


class NutConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 3493
    ups_name: str = "ups"
    username: str = ""
    password: str = ""
    polling_interval: int = 10


class ThresholdsConfig(BaseModel):
    brownout_duration: int = 300
    warning_battery_pct: int = 50
    critical_battery_pct: int = 20
    shutdown_battery_pct: int = 15
    shutdown_runtime_secs: int = 300
    power_stability_duration: int = 120


class ProxmoxConfig(BaseModel):
    host: str = "https://192.168.1.1:8006"
    user: str = "root@pam"
    token_name: str = ""
    token_value: str = ""
    node: str = "proxmox"
    verify_ssl: bool = False


class K3sConfig(BaseModel):
    enabled: bool = False
    api_url: str = "https://k3s-host:6443"
    token: str = ""
    verify_ssl: bool = True
    nodes: list[str] = Field(default_factory=list)


class NotificationEvents(BaseModel):
    power_outage: bool = True
    power_restored: bool = True
    battery_warning: bool = True
    battery_critical: bool = True
    shutdown_initiated: bool = True
    vm_shutdown: bool = True
    vm_started: bool = True
    k3s_drained: bool = True
    brownout_detected: bool = True
    power_stable: bool = True


class NotificationsConfig(BaseModel):
    apprise_urls: list[str] = Field(default_factory=list)
    events: NotificationEvents = Field(default_factory=NotificationEvents)


class VmsConfig(BaseModel):
    shutdown_order: Union[str, list[int]] = "auto"
    startup_delay_override: Optional[int] = None
    exclude_vmids: list[int] = Field(default_factory=list)


class AuthConfig(BaseModel):
    username: str = "admin"
    password_hash: str = ""  # empty = default password "admin", forces change
    force_password_change: bool = True
    session_secret: str = Field(default_factory=lambda: secrets.token_hex(32))


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000)
    return f"{salt}:{key.hex()}"


def verify_password(password: str, hashed: str) -> bool:
    if not hashed:
        return password == "admin"
    try:
        salt, key = hashed.split(":", 1)
        new_key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000)
        return secrets.compare_digest(new_key.hex(), key)
    except Exception:
        return False


class AppConfig(BaseModel):
    log_level: str = "INFO"
    auth: AuthConfig = Field(default_factory=AuthConfig)
    nut: NutConfig = Field(default_factory=NutConfig)
    thresholds: ThresholdsConfig = Field(default_factory=ThresholdsConfig)
    proxmox: ProxmoxConfig = Field(default_factory=ProxmoxConfig)
    k3s: K3sConfig = Field(default_factory=K3sConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    vms: VmsConfig = Field(default_factory=VmsConfig)


_config: Optional[AppConfig] = None
_config_path: str = ""
_config_file_exists: bool = False


def config_file_exists() -> bool:
    return _config_file_exists


def get_config_path() -> str:
    return os.environ.get("CONFIG_PATH", "/config/config.yaml")


def load_config(path: Optional[str] = None) -> AppConfig:
    global _config, _config_path, _config_file_exists
    path = path or get_config_path()
    _config_path = path

    if not Path(path).exists():
        _config = AppConfig()
        # Persist the generated session secret so it survives restarts
        save_config(_config)
        return _config

    with open(path) as f:
        raw = yaml.safe_load(f) or {}

    _config_file_exists = True
    _config = AppConfig.model_validate(raw)
    return _config


def get_config() -> AppConfig:
    global _config
    if _config is None:
        _config = load_config()
    return _config


def save_config(config: AppConfig) -> None:
    global _config, _config_file_exists
    path = _config_path or get_config_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)

    data = config.model_dump()
    with open(path, "w") as f:
        yaml.dump(data, f, default_flow_style=False, sort_keys=False)

    _config_file_exists = True
    _config = config
