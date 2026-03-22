from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

DEFAULT_PATH = "/config/state.json"


class StateStore:
    def __init__(self, path: str = DEFAULT_PATH):
        self.path = Path(path)
        self._data: dict = {}
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            try:
                with open(self.path) as f:
                    self._data = json.load(f)
            except Exception as e:
                log.warning("Could not load state file %s: %s", self.path, e)
                self._data = {}

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "w") as f:
                json.dump(self._data, f, indent=2)
        except Exception as e:
            log.error("Could not save state file %s: %s", self.path, e)

    def snapshot_running_vms(self, vm_list: list[dict]) -> None:
        """Save the list of running VMs before shutdown."""
        self._data["pre_shutdown_vms"] = vm_list
        self._save()
        log.info("Saved pre-shutdown snapshot: %d VMs", len(vm_list))

    def get_pre_shutdown_vms(self) -> list[dict]:
        return self._data.get("pre_shutdown_vms", [])

    def clear_pre_shutdown_vms(self) -> None:
        self._data.pop("pre_shutdown_vms", None)
        self._save()

    def set(self, key: str, value) -> None:
        self._data[key] = value
        self._save()

    def get(self, key: str, default=None):
        return self._data.get(key, default)
