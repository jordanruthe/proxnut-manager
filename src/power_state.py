from __future__ import annotations

import asyncio
import logging
import time
from enum import Enum
from typing import Callable, Awaitable, Optional

from .nut_client import UpsStatus
from .config import ThresholdsConfig

log = logging.getLogger(__name__)


class PowerState(str, Enum):
    ONLINE = "ONLINE"
    BROWNOUT = "BROWNOUT"
    OUTAGE = "OUTAGE"
    RECOVERING = "RECOVERING"
    UNKNOWN = "UNKNOWN"


EventCallback = Callable[[str, dict], Awaitable[None]]


class PowerStateMachine:
    def __init__(self, thresholds: ThresholdsConfig, on_event: EventCallback):
        self.thresholds = thresholds
        self.on_event = on_event
        self.state = PowerState.UNKNOWN

        # Timestamps for duration tracking
        self._on_battery_since: Optional[float] = None
        self._power_restored_at: Optional[float] = None

        # Track which notifications have been sent to avoid spam
        self._warning_sent = False
        self._critical_sent = False
        self._shutdown_triggered = False
        self._recovery_triggered = False

        self.last_status: Optional[UpsStatus] = None

    async def update(self, status: UpsStatus) -> None:
        self.last_status = status
        prev_state = self.state

        if status.on_battery:
            await self._handle_on_battery(status)
        else:
            await self._handle_on_line(status)

        if self.state != prev_state:
            log.info("Power state: %s → %s", prev_state, self.state)

        # Battery level notifications (regardless of state transitions)
        if status.on_battery and status.battery_charge is not None:
            await self._check_battery_notifications(status)

    async def _handle_on_battery(self, status: UpsStatus) -> None:
        now = time.monotonic()

        if self._on_battery_since is None:
            self._on_battery_since = now
            self._power_restored_at = None
            self._recovery_triggered = False

        elapsed = now - self._on_battery_since

        # Check if this should escalate from BROWNOUT to OUTAGE
        is_outage = (
            elapsed >= self.thresholds.brownout_duration
            or status.input_voltage == 0
            or (status.battery_charge is not None
                and status.battery_charge <= self.thresholds.shutdown_battery_pct)
            or (status.battery_runtime is not None
                and status.battery_runtime <= self.thresholds.shutdown_runtime_secs)
        )

        if is_outage:
            if self.state != PowerState.OUTAGE:
                self.state = PowerState.OUTAGE
                if not self._shutdown_triggered:
                    self._shutdown_triggered = True
                    await self.on_event("power_outage", {
                        "battery_pct": status.battery_charge,
                        "runtime_secs": status.battery_runtime,
                        "elapsed_secs": int(elapsed),
                    })
        else:
            if self.state not in (PowerState.BROWNOUT, PowerState.OUTAGE):
                self.state = PowerState.BROWNOUT
                await self.on_event("brownout_detected", {
                    "battery_pct": status.battery_charge,
                    "elapsed_secs": int(elapsed),
                })

    async def _handle_on_line(self, status: UpsStatus) -> None:
        now = time.monotonic()
        prev_was_on_battery = self._on_battery_since is not None

        # Reset on-battery tracking
        self._on_battery_since = None
        self._warning_sent = False
        self._critical_sent = False
        self._shutdown_triggered = False

        if prev_was_on_battery and self.state in (PowerState.BROWNOUT, PowerState.OUTAGE):
            if self._power_restored_at is None:
                self._power_restored_at = now
                self.state = PowerState.RECOVERING
                await self.on_event("power_restored", {
                    "battery_pct": status.battery_charge,
                })

            stability_elapsed = now - self._power_restored_at
            if stability_elapsed >= self.thresholds.power_stability_duration:
                if not self._recovery_triggered:
                    self._recovery_triggered = True
                    self._power_restored_at = None
                    self.state = PowerState.ONLINE
                    await self.on_event("power_stable", {
                        "battery_pct": status.battery_charge,
                        "stable_for_secs": int(stability_elapsed),
                    })
        else:
            if self.state != PowerState.ONLINE:
                self.state = PowerState.ONLINE

    async def _check_battery_notifications(self, status: UpsStatus) -> None:
        pct = status.battery_charge
        if pct is None:
            return

        if pct <= self.thresholds.critical_battery_pct and not self._critical_sent:
            self._critical_sent = True
            await self.on_event("battery_critical", {"battery_pct": pct})
        elif pct <= self.thresholds.warning_battery_pct and not self._warning_sent:
            self._warning_sent = True
            await self.on_event("battery_warning", {"battery_pct": pct})

    def reset(self) -> None:
        self.state = PowerState.UNKNOWN
        self._on_battery_since = None
        self._power_restored_at = None
        self._warning_sent = False
        self._critical_sent = False
        self._shutdown_triggered = False
        self._recovery_triggered = False
