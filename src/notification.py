from __future__ import annotations

import logging
from typing import Optional

log = logging.getLogger(__name__)

EVENT_TITLES = {
    "power_outage": "Power Outage",
    "power_restored": "Power Restored",
    "battery_warning": "Battery Warning",
    "battery_critical": "Battery Critical",
    "shutdown_initiated": "Shutdown Initiated",
    "vm_shutdown": "VM Shutdown",
    "vm_started": "VM Started",
    "k3s_drained": "k3s Nodes Drained",
    "brownout_detected": "Brownout Detected",
    "power_stable": "Power Stable",
}

EVENT_BODIES = {
    "power_outage": "UPS is on battery. Battery: {battery_pct:.0f}%. Runtime: {runtime_secs:.0f}s.",
    "power_restored": "Mains power has been restored. Battery: {battery_pct:.0f}%.",
    "battery_warning": "Battery level is at {battery_pct:.0f}%.",
    "battery_critical": "Battery level is critically low: {battery_pct:.0f}%.",
    "shutdown_initiated": "Initiating VM shutdown sequence.",
    "vm_shutdown": "VM {vmid} ({name}) has been shut down.",
    "vm_started": "VM {vmid} ({name}) has been started.",
    "k3s_drained": "k3s nodes have been cordoned and drained: {nodes}.",
    "brownout_detected": "Brownout detected. On battery for {elapsed_secs}s. Battery: {battery_pct:.0f}%.",
    "power_stable": "Power has been stable for {stable_for_secs}s. Restarting VMs.",
}


class NotificationService:
    def __init__(self, apprise_urls: list[str], events_config: object):
        self.apprise_urls = apprise_urls
        self.events_config = events_config
        self._apprise = None

    def _get_apprise(self):
        if self._apprise is not None:
            return self._apprise
        import apprise
        ap = apprise.Apprise()
        for url in self.apprise_urls:
            ap.add(url)
        self._apprise = ap
        return ap

    def _is_event_enabled(self, event: str) -> bool:
        return bool(getattr(self.events_config, event, False))

    def reload(self, apprise_urls: list[str], events_config: object) -> None:
        self.apprise_urls = apprise_urls
        self.events_config = events_config
        self._apprise = None

    async def send(self, event: str, data: dict) -> None:
        if not self._is_event_enabled(event):
            return
        if not self.apprise_urls:
            return

        title = EVENT_TITLES.get(event, event)
        body_template = EVENT_BODIES.get(event, str(data))

        try:
            body = body_template.format(**{k: (v or 0) for k, v in data.items()})
        except (KeyError, ValueError):
            body = str(data)

        log.info("Sending notification [%s]: %s", event, body)
        try:
            ap = self._get_apprise()
            await ap.async_notify(title=title, body=body)
        except Exception as e:
            log.error("Failed to send notification for event %s: %s", event, e)
