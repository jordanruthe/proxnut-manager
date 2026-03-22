from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Optional, Union

log = logging.getLogger(__name__)


@dataclass
class VmInfo:
    vmid: int
    name: str
    status: str       # "running", "stopped", etc.
    vm_type: str      # "qemu" or "lxc"
    boot_order: int   # startup order (lower = earlier)
    startup_delay: int
    startup_enabled: bool
    exclude: bool = False


class ProxmoxManager:
    def __init__(self, host: str, user: str, token_name: str, token_value: str,
                 node: str, verify_ssl: bool = False):
        self.host = host
        self.user = user
        self.token_name = token_name
        self.token_value = token_value
        self.node = node
        self.verify_ssl = verify_ssl
        self._proxmox = None

    def _connect(self):
        if self._proxmox is not None:
            return self._proxmox
        try:
            from proxmoxer import ProxmoxAPI
            from urllib.parse import urlparse
            parsed = urlparse(self.host if "://" in self.host else f"https://{self.host}")
            hostname = parsed.hostname
            port = parsed.port or 8006
            log.debug("Proxmox connecting to %s:%s as %s", hostname, port, self.user)
            self._proxmox = ProxmoxAPI(
                hostname,
                port=port,
                user=self.user,
                token_name=self.token_name,
                token_value=self.token_value,
                verify_ssl=self.verify_ssl,
            )
            log.debug("Proxmox connected to %s:%s", hostname, port)
        except Exception as e:
            log.error("Failed to connect to Proxmox: %s", e)
            raise
        return self._proxmox

    def _get_startup_config(self, vm_type: str, vmid: int) -> tuple[int, int, bool]:
        """Returns (order, delay, enabled)."""
        px = self._connect()
        try:
            log.debug("Proxmox GET config %s/%s", vm_type, vmid)
            if vm_type == "qemu":
                config = px.nodes(self.node).qemu(vmid).config.get()
            else:
                config = px.nodes(self.node).lxc(vmid).config.get()

            startup_str = config.get("startup", "")
            order, delay, enabled = 0, 0, True

            if startup_str:
                for part in startup_str.split(","):
                    part = part.strip()
                    if part.startswith("order="):
                        try:
                            order = int(part.split("=", 1)[1])
                        except ValueError:
                            pass
                    elif part.startswith("up="):
                        try:
                            delay = int(part.split("=", 1)[1])
                        except ValueError:
                            pass

            # Check if onboot is set
            onboot = config.get("onboot", 0)
            enabled = bool(int(onboot))
            log.debug("Proxmox startup config %s/%s: order=%s delay=%s enabled=%s", vm_type, vmid, order, delay, enabled)
            return order, delay, enabled
        except Exception as e:
            log.warning("Could not get startup config for VMID %s: %s", vmid, e)
            return 0, 0, False

    def list_vms(self) -> list[VmInfo]:
        px = self._connect()

        log.debug("Proxmox GET nodes/%s/qemu", self.node)
        all_resources: list[tuple[str, dict]] = [
            ("qemu", vm) for vm in px.nodes(self.node).qemu.get()
        ]

        try:
            log.debug("Proxmox GET nodes/%s/lxc", self.node)
            all_resources += [("lxc", vm) for vm in px.nodes(self.node).lxc.get()]
        except Exception as e:
            log.warning("Could not list LXC containers: %s", e)

        # Fetch each VM's startup config in parallel
        vms: list[VmInfo] = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {
                pool.submit(self._get_startup_config, vm_type, vm["vmid"]): (vm_type, vm)
                for vm_type, vm in all_resources
            }
            for future in as_completed(futures):
                vm_type, vm = futures[future]
                try:
                    order, delay, enabled = future.result()
                except Exception as e:
                    log.warning("Could not get startup config for VMID %s: %s", vm["vmid"], e)
                    order, delay, enabled = 0, 0, False
                vms.append(VmInfo(
                    vmid=vm["vmid"],
                    name=vm.get("name", str(vm["vmid"])),
                    status=vm.get("status", "unknown"),
                    vm_type=vm_type,
                    boot_order=order,
                    startup_delay=delay,
                    startup_enabled=enabled,
                ))

        log.debug("Proxmox listed %d VMs/containers", len(vms))
        return sorted(vms, key=lambda v: (v.boot_order, v.vmid))

    def get_running_vmids(self) -> list[int]:
        vms = self.list_vms()
        return [v.vmid for v in vms if v.status == "running"]

    def shutdown_vm(self, vmid: int, vm_type: str = "qemu") -> None:
        px = self._connect()
        log.info("Shutting down VMID %s (%s)", vmid, vm_type)
        log.debug("Proxmox POST nodes/%s/%s/%s/status/shutdown", self.node, vm_type, vmid)
        try:
            if vm_type == "qemu":
                px.nodes(self.node).qemu(vmid).status.shutdown.post()
            else:
                px.nodes(self.node).lxc(vmid).status.shutdown.post()
            log.debug("Proxmox shutdown accepted for VMID %s", vmid)
        except Exception as e:
            log.error("Failed to shutdown VMID %s: %s", vmid, e)
            raise

    def start_vm(self, vmid: int, vm_type: str = "qemu") -> None:
        px = self._connect()
        log.info("Starting VMID %s (%s)", vmid, vm_type)
        log.debug("Proxmox POST nodes/%s/%s/%s/status/start", self.node, vm_type, vmid)
        try:
            if vm_type == "qemu":
                px.nodes(self.node).qemu(vmid).status.start.post()
            else:
                px.nodes(self.node).lxc(vmid).status.start.post()
            log.debug("Proxmox start accepted for VMID %s", vmid)
        except Exception as e:
            log.error("Failed to start VMID %s: %s", vmid, e)
            raise

    def set_startup_config(self, vmid: int, vm_type: str, order: int, delay: int, enabled: bool) -> None:
        px = self._connect()
        startup_str = f"order={order},up={delay}"
        onboot = 1 if enabled else 0
        log.debug("Proxmox PUT config %s/%s: startup=%s onboot=%s", vm_type, vmid, startup_str, onboot)
        try:
            if vm_type == "qemu":
                px.nodes(self.node).qemu(vmid).config.put(startup=startup_str, onboot=onboot)
            else:
                px.nodes(self.node).lxc(vmid).config.put(startup=startup_str, onboot=onboot)
            log.debug("Proxmox config updated for VMID %s", vmid)
        except Exception as e:
            log.error("Failed to set startup config for VMID %s: %s", vmid, e)
            raise

    def invalidate_cache(self) -> None:
        self._proxmox = None
