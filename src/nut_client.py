from __future__ import annotations

import logging
import socket
from dataclasses import dataclass, field
from typing import Optional

log = logging.getLogger(__name__)


@dataclass
class UpsStatus:
    battery_charge: Optional[float] = None   # percent
    battery_runtime: Optional[float] = None  # seconds
    ups_status: str = ""                      # e.g. "OL", "OB", "OB LB"
    input_voltage: Optional[float] = None
    output_voltage: Optional[float] = None
    ups_load: Optional[float] = None          # percent
    raw: dict[str, str] = field(default_factory=dict)

    @property
    def on_battery(self) -> bool:
        return "OB" in self.ups_status

    @property
    def online(self) -> bool:
        return "OL" in self.ups_status

    @property
    def low_battery(self) -> bool:
        return "LB" in self.ups_status

    @property
    def charging(self) -> bool:
        return "CHRG" in self.ups_status


class NutClientError(Exception):
    pass


class NutClient:
    def __init__(self, host: str, port: int = 3493, username: str = "", password: str = ""):
        self.host = host
        self.port = port
        self.username = username
        self.password = password

    def _send_command(self, sock: socket.socket, cmd: str) -> str:
        # Redact credentials from debug output
        display_cmd = cmd if not cmd.startswith(("USERNAME ", "PASSWORD ")) else cmd.split()[0] + " ***"
        log.debug("NUT >> %s", display_cmd)
        sock.sendall((cmd + "\n").encode())
        response = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            response += chunk
            # NUT responses end with \n; multi-line end with "END LIST ..."
            decoded = response.decode(errors="replace")
            if decoded.endswith("\n"):
                if not cmd.startswith("LIST"):
                    break
                if "END LIST" in decoded:
                    break
        result = response.decode(errors="replace").strip()
        log.debug("NUT << %s", result[:500] if len(result) > 500 else result)
        return result

    def get_status(self, ups_name: str) -> UpsStatus:
        log.debug("NUT connecting to %s:%s", self.host, self.port)
        try:
            with socket.create_connection((self.host, self.port), timeout=10) as sock:
                if self.username:
                    resp = self._send_command(sock, f"USERNAME {self.username}")
                    if not resp.startswith("OK"):
                        raise NutClientError(f"Auth username rejected: {resp}")
                if self.password:
                    resp = self._send_command(sock, f"PASSWORD {self.password}")
                    if not resp.startswith("OK"):
                        raise NutClientError(f"Auth password rejected: {resp}")

                resp = self._send_command(sock, f"LIST VAR {ups_name}")

            status = self._parse_list_var(resp)
            log.debug(
                "NUT status: ups=%s status=%s battery=%s%% runtime=%ss load=%s%%",
                ups_name, status.ups_status, status.battery_charge,
                status.battery_runtime, status.ups_load,
            )
            return status
        except (OSError, socket.timeout) as e:
            raise NutClientError(f"Cannot connect to NUT at {self.host}:{self.port}: {e}") from e

    def _parse_list_var(self, response: str) -> UpsStatus:
        raw: dict[str, str] = {}
        for line in response.splitlines():
            # VAR <ups> <key> "<value>"
            if line.startswith("VAR "):
                parts = line.split(" ", 3)
                if len(parts) == 4:
                    key = parts[2]
                    value = parts[3].strip('"')
                    raw[key] = value

        def get_float(key: str) -> Optional[float]:
            v = raw.get(key)
            if v is not None:
                try:
                    return float(v)
                except ValueError:
                    pass
            return None

        return UpsStatus(
            battery_charge=get_float("battery.charge"),
            battery_runtime=get_float("battery.runtime"),
            ups_status=raw.get("ups.status", ""),
            input_voltage=get_float("input.voltage"),
            output_voltage=get_float("output.voltage"),
            ups_load=get_float("ups.load"),
            raw=raw,
        )
