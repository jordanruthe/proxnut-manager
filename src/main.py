from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

from .config import get_config, load_config, save_config, config_file_exists, AppConfig, hash_password, verify_password
from .nut_client import NutClient, NutClientError, UpsStatus
from .power_state import PowerStateMachine, PowerState
from .proxmox_manager import ProxmoxManager, VmInfo
from .k3s_manager import K3sManager
from .notification import NotificationService
from .state_store import StateStore
from .event_log import event_log

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("kubernetes.client.rest").setLevel(logging.WARNING)
log = logging.getLogger(__name__)

# ── Globals ──────────────────────────────────────────────────────────────────

_nut_client: Optional[NutClient] = None
_proxmox: Optional[ProxmoxManager] = None
_k3s: Optional[K3sManager] = None
_notifications: Optional[NotificationService] = None
_state_store: Optional[StateStore] = None
_power_sm: Optional[PowerStateMachine] = None
_last_ups_status: Optional[UpsStatus] = None
_nut_error: Optional[str] = None

_vm_cache: Optional[list] = None
_vm_cache_ts: float = 0.0
_vm_cache_refreshing: bool = False
_VM_CACHE_TTL: int = 30  # seconds

_k3s_nodes_cache: Optional[list] = None
_k3s_nodes_cache_ts: float = 0.0
_k3s_nodes_cache_refreshing: bool = False
_k3s_pods_cache: Optional[list] = None
_k3s_pods_cache_ts: float = 0.0
_k3s_pods_cache_refreshing: bool = False
_K3S_CACHE_TTL: int = 30  # seconds


def _invalidate_vm_cache() -> None:
    """Mark cache stale so the next request triggers a background refresh but still returns data."""
    global _vm_cache_ts
    _vm_cache_ts = 0.0


def _reset_vm_cache() -> None:
    """Fully clear the cache. Use when the connection config changes."""
    global _vm_cache, _vm_cache_ts, _vm_cache_refreshing
    _vm_cache = None
    _vm_cache_ts = 0.0
    _vm_cache_refreshing = False


async def _refresh_vm_cache_bg(config: AppConfig) -> None:
    global _vm_cache, _vm_cache_ts, _vm_cache_refreshing
    try:
        loop = asyncio.get_event_loop()
        vms = await loop.run_in_executor(None, _proxmox.list_vms)
        exclude = set(config.vms.exclude_vmids)
        for vm in vms:
            vm.exclude = vm.vmid in exclude
        vms = sorted(vms, key=lambda v: (not v.startup_enabled, v.boot_order, v.startup_delay))
        _vm_cache = vms
        _vm_cache_ts = time.monotonic()
        log.debug("VM cache refreshed in background")
    except Exception as e:
        log.warning("Background VM cache refresh failed: %s", e)
    finally:
        _vm_cache_refreshing = False


async def _get_cached_vms(config: AppConfig) -> list:
    global _vm_cache, _vm_cache_ts, _vm_cache_refreshing
    now = time.monotonic()

    if _vm_cache is not None:
        if (now - _vm_cache_ts) >= _VM_CACHE_TTL and not _vm_cache_refreshing:
            _vm_cache_refreshing = True
            asyncio.create_task(_refresh_vm_cache_bg(config))
        log.debug("VM cache hit (age=%.1fs)", now - _vm_cache_ts)
        return _vm_cache

    # Cold cache — kick off a refresh if not already running and return immediately.
    if not _vm_cache_refreshing:
        _vm_cache_refreshing = True
        asyncio.create_task(_refresh_vm_cache_bg(config))
    return []


async def _refresh_k3s_pods_bg() -> None:
    global _k3s_pods_cache, _k3s_pods_cache_ts, _k3s_pods_cache_refreshing
    try:
        loop = asyncio.get_event_loop()
        pods = await loop.run_in_executor(None, _k3s.list_pods)
        _k3s_pods_cache = pods
        _k3s_pods_cache_ts = time.monotonic()
        log.debug("K3s pods cache refreshed in background")
    except Exception as e:
        log.warning("Background K3s pods refresh failed: %s", e)
    finally:
        _k3s_pods_cache_refreshing = False


async def _get_cached_k3s_pods() -> Optional[list]:
    global _k3s_pods_cache, _k3s_pods_cache_ts, _k3s_pods_cache_refreshing
    now = time.monotonic()

    if _k3s_pods_cache is not None:
        if (now - _k3s_pods_cache_ts) >= _K3S_CACHE_TTL and not _k3s_pods_cache_refreshing:
            _k3s_pods_cache_refreshing = True
            asyncio.create_task(_refresh_k3s_pods_bg())
        return _k3s_pods_cache

    # Cold cache — kick off a refresh if not already running and return None immediately.
    # The htmx auto-refresh will pick up real data once the background fetch completes.
    if not _k3s_pods_cache_refreshing:
        _k3s_pods_cache_refreshing = True
        asyncio.create_task(_refresh_k3s_pods_bg())
    return None


async def _refresh_k3s_nodes_bg() -> None:
    global _k3s_nodes_cache, _k3s_nodes_cache_ts, _k3s_nodes_cache_refreshing
    try:
        loop = asyncio.get_event_loop()
        nodes = await loop.run_in_executor(None, _k3s.list_nodes)
        _k3s_nodes_cache = nodes
        _k3s_nodes_cache_ts = time.monotonic()
        log.debug("K3s nodes cache refreshed in background")
    except Exception as e:
        log.warning("Background K3s nodes refresh failed: %s", e)
    finally:
        _k3s_nodes_cache_refreshing = False


async def _get_cached_k3s_nodes() -> tuple[list, Optional[str]]:
    global _k3s_nodes_cache, _k3s_nodes_cache_ts, _k3s_nodes_cache_refreshing
    now = time.monotonic()

    if _k3s_nodes_cache is not None:
        if (now - _k3s_nodes_cache_ts) >= _K3S_CACHE_TTL and not _k3s_nodes_cache_refreshing:
            _k3s_nodes_cache_refreshing = True
            asyncio.create_task(_refresh_k3s_nodes_bg())
        return _k3s_nodes_cache, None

    # Cold cache — kick off a refresh if not already running and return immediately.
    if not _k3s_nodes_cache_refreshing:
        _k3s_nodes_cache_refreshing = True
        asyncio.create_task(_refresh_k3s_nodes_bg())
    return [], None


def _apply_log_level(config: AppConfig) -> None:
    level = getattr(logging, config.log_level.upper(), logging.INFO)
    logging.getLogger().setLevel(level)


def _reset_k3s_cache() -> None:
    """Fully clear K3s caches. Use when the connection config changes."""
    global _k3s_nodes_cache, _k3s_nodes_cache_ts, _k3s_nodes_cache_refreshing
    global _k3s_pods_cache, _k3s_pods_cache_ts, _k3s_pods_cache_refreshing
    _k3s_nodes_cache = None
    _k3s_nodes_cache_ts = 0.0
    _k3s_nodes_cache_refreshing = False
    _k3s_pods_cache = None
    _k3s_pods_cache_ts = 0.0
    _k3s_pods_cache_refreshing = False


def _build_services(config: AppConfig) -> None:
    global _nut_client, _proxmox, _k3s, _notifications, _state_store, _power_sm

    _apply_log_level(config)
    _reset_vm_cache()
    _reset_k3s_cache()
    cfg = config
    _nut_client = NutClient(
        host=cfg.nut.host,
        port=cfg.nut.port,
        username=cfg.nut.username,
        password=cfg.nut.password,
    )

    _proxmox = ProxmoxManager(
        host=cfg.proxmox.host,
        user=cfg.proxmox.user,
        token_name=cfg.proxmox.token_name,
        token_value=cfg.proxmox.token_value,
        node=cfg.proxmox.node,
        verify_ssl=cfg.proxmox.verify_ssl,
    )

    if cfg.k3s.enabled:
        _k3s = K3sManager(
            api_url=cfg.k3s.api_url,
            token=cfg.k3s.token,
            verify_ssl=cfg.k3s.verify_ssl,
            nodes=cfg.k3s.nodes,
        )

    _notifications = NotificationService(
        apprise_urls=cfg.notifications.apprise_urls,
        events_config=cfg.notifications.events,
    )

    _state_store = StateStore()

    _power_sm = PowerStateMachine(
        thresholds=cfg.thresholds,
        on_event=_handle_power_event,
    )


async def _handle_power_event(event: str, data: dict) -> None:
    config = get_config()
    msg = f"Power event: {event} — {data}"
    log.info(msg)
    event_log.add(event, msg)

    await _notifications.send(event, data)

    if event == "power_outage":
        await _run_shutdown_sequence()

    elif event == "power_stable":
        await _run_startup_sequence()


async def _run_shutdown_sequence() -> None:
    config = get_config()
    log.info("Starting shutdown sequence")
    event_log.add("shutdown_initiated", "Shutdown sequence started", "warning")
    await _notifications.send("shutdown_initiated", {})

    # Proxmox: shut down VMs
    try:
        loop = asyncio.get_event_loop()
        vms: list[VmInfo] = await loop.run_in_executor(None, _proxmox.list_vms)
        exclude = set(config.vms.exclude_vmids)
        running = [v for v in vms if v.status == "running" and v.vmid not in exclude]

        # Snapshot for recovery
        snapshot = [{"vmid": v.vmid, "name": v.name, "vm_type": v.vm_type,
                     "boot_order": v.boot_order, "startup_delay": v.startup_delay}
                    for v in running]
        _state_store.snapshot_running_vms(snapshot)

        # Determine shutdown order
        if config.vms.shutdown_order == "auto":
            # Reverse of startup order (highest boot_order first)
            ordered = sorted(running, key=lambda v: (-v.boot_order, -v.vmid))
        elif isinstance(config.vms.shutdown_order, list):
            order_map = {vmid: i for i, vmid in enumerate(config.vms.shutdown_order)}
            ordered = sorted(running, key=lambda v: order_map.get(v.vmid, 9999))
        else:
            ordered = running

        for vm in ordered:
            try:
                await loop.run_in_executor(None, _proxmox.shutdown_vm, vm.vmid, vm.vm_type)
                msg = f"Shut down VM {vm.vmid} ({vm.name})"
                log.info(msg)
                event_log.add("vm_shutdown", msg)
                await _notifications.send("vm_shutdown", {"vmid": vm.vmid, "name": vm.name})
                await asyncio.sleep(2)  # brief pause between shutdowns
            except Exception as e:
                log.error("Failed to shut down VM %s: %s", vm.vmid, e)
                event_log.add("vm_shutdown", f"Failed to shut down VM {vm.vmid}: {e}", "error")

    except Exception as e:
        log.error("Shutdown sequence failed: %s", e)
        event_log.add("shutdown_initiated", f"Shutdown sequence error: {e}", "error")


async def _run_startup_sequence() -> None:
    config = get_config()
    log.info("Starting VM recovery sequence")
    event_log.add("power_stable", "Power stable — starting VMs", "info")

    pre_shutdown = _state_store.get_pre_shutdown_vms()
    if not pre_shutdown:
        log.info("No pre-shutdown VM snapshot found, skipping VM startup")
        return

    # Start VMs in original boot order
    ordered = sorted(pre_shutdown, key=lambda v: (v.get("boot_order", 0), v.get("vmid", 0)))

    loop = asyncio.get_event_loop()
    for vm in ordered:
        vmid = vm["vmid"]
        name = vm.get("name", str(vmid))
        vm_type = vm.get("vm_type", "qemu")
        delay = config.vms.startup_delay_override
        if delay is None:
            delay = vm.get("startup_delay", 0)

        if delay:
            log.info("Waiting %ds before starting VM %s", delay, vmid)
            await asyncio.sleep(delay)

        try:
            await loop.run_in_executor(None, _proxmox.start_vm, vmid, vm_type)
            msg = f"Started VM {vmid} ({name})"
            log.info(msg)
            event_log.add("vm_started", msg)
            await _notifications.send("vm_started", {"vmid": vmid, "name": name})
        except Exception as e:
            log.error("Failed to start VM %s: %s", vmid, e)
            event_log.add("vm_started", f"Failed to start VM {vmid}: {e}", "error")

    _state_store.clear_pre_shutdown_vms()


async def _poll_loop() -> None:
    global _last_ups_status, _nut_error

    while True:
        config = get_config()
        try:
            loop = asyncio.get_event_loop()
            status = await loop.run_in_executor(None, _nut_client.get_status, config.nut.ups_name)
            _last_ups_status = status
            _nut_error = None
            await _power_sm.update(status)
        except NutClientError as e:
            _nut_error = str(e)
            log.warning("NUT poll error: %s", e)

        await asyncio.sleep(config.nut.polling_interval)


async def _prewarm_caches(config: AppConfig) -> None:
    global _vm_cache_refreshing, _k3s_nodes_cache_refreshing, _k3s_pods_cache_refreshing
    log.info("Pre-warming caches")
    tasks = []
    _vm_cache_refreshing = True
    tasks.append(_refresh_vm_cache_bg(config))
    if config.k3s.enabled and _k3s:
        _k3s_nodes_cache_refreshing = True
        _k3s_pods_cache_refreshing = True
        tasks.append(_refresh_k3s_nodes_bg())
        tasks.append(_refresh_k3s_pods_bg())
    await asyncio.gather(*tasks, return_exceptions=True)
    log.info("Cache pre-warm complete")


# ── App lifecycle ─────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    config = load_config()
    _build_services(config)
    asyncio.create_task(_poll_loop())
    asyncio.create_task(_prewarm_caches(config))
    event_log.add("startup", "proxnut-manager started")
    yield


app = FastAPI(title="proxnut-manager", lifespan=lifespan)
_PUBLIC_PATHS = {"/login"}


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.url.path in _PUBLIC_PATHS:
            return await call_next(request)
        if not request.session.get("user"):
            return RedirectResponse(url="/login", status_code=302)
        if request.session.get("force_password_change") and request.url.path != "/change-password":
            return RedirectResponse(url="/change-password", status_code=302)
        return await call_next(request)


class TimingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        start = time.monotonic()
        response = await call_next(request)
        ms = (time.monotonic() - start) * 1000
        client = request.client.host if request.client else "-"
        log.info('%s - "%s %s" %d %.0fms', client, request.method, request.url.path, response.status_code, ms)
        return response


app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(AuthMiddleware)
app.add_middleware(SessionMiddleware, secret_key=load_config().auth.session_secret, session_cookie="pnm_session")
app.add_middleware(TimingMiddleware)

templates_dir = os.path.join(os.path.dirname(__file__), "templates")
templates = Jinja2Templates(directory=templates_dir)


# ── Routes ────────────────────────────────────────────────────────────────────

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if request.session.get("user"):
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse("login.html", {"request": request, "error": None})


@app.post("/login", response_class=HTMLResponse)
async def login(request: Request, username: str = Form(...), password: str = Form(...)):
    config = get_config()
    if username == config.auth.username and verify_password(password, config.auth.password_hash):
        request.session["user"] = username
        request.session["force_password_change"] = config.auth.force_password_change
        if config.auth.force_password_change:
            return RedirectResponse(url="/change-password", status_code=303)
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse("login.html", {"request": request, "error": "Invalid username or password"})


@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=302)


@app.get("/change-password", response_class=HTMLResponse)
async def change_password_page(request: Request):
    return templates.TemplateResponse("change_password.html", {"request": request, "error": None})


@app.post("/change-password", response_class=HTMLResponse)
async def change_password(request: Request, new_password: str = Form(...), confirm_password: str = Form(...)):
    if new_password != confirm_password:
        return templates.TemplateResponse("change_password.html", {
            "request": request, "error": "Passwords do not match"
        })
    if len(new_password) < 8:
        return templates.TemplateResponse("change_password.html", {
            "request": request, "error": "Password must be at least 8 characters"
        })
    config = get_config()
    config.auth.password_hash = hash_password(new_password)
    config.auth.force_password_change = False
    save_config(config)
    request.session["force_password_change"] = False
    return RedirectResponse(url="/", status_code=303)


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    if not config_file_exists():
        return RedirectResponse(url="/settings?first_run=1", status_code=302)

    config = get_config()
    k3s_nodes = []
    k3s_error = None
    pods_by_node: dict[str, int] = {}
    running_vm_count: Optional[int] = None

    gather_tasks = []
    if config.k3s.enabled and _k3s:
        gather_tasks += [_get_cached_k3s_nodes(), _get_cached_k3s_pods()]
    else:
        gather_tasks += [None, None]
    if _proxmox:
        gather_tasks.append(_get_cached_vms(config))
    else:
        gather_tasks.append(None)

    results = await asyncio.gather(*[t for t in gather_tasks if t is not None], return_exceptions=True)
    ri = iter(results)

    if config.k3s.enabled and _k3s:
        nodes_result = next(ri)
        pods_result = next(ri)
        if isinstance(nodes_result, Exception):
            k3s_error = str(nodes_result)
        else:
            k3s_nodes, k3s_error = nodes_result
        if not isinstance(pods_result, Exception) and pods_result is not None:
            for pod in pods_result:
                if pod["phase"] == "Running":
                    node = pod["node"] or ""
                    pods_by_node[node] = pods_by_node.get(node, 0) + 1

    if _proxmox:
        vms_result = next(ri)
        if not isinstance(vms_result, Exception):
            running_vm_count = sum(1 for v in vms_result if v.status == "running")

    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "ups": _last_ups_status,
        "nut_error": _nut_error,
        "power_state": _power_sm.state if _power_sm else PowerState.UNKNOWN,
        "k3s_nodes": k3s_nodes,
        "k3s_error": k3s_error,
        "k3s_enabled": config.k3s.enabled,
        "pods_by_node": pods_by_node,
        "running_vm_count": running_vm_count,
    })


@app.get("/vms", response_class=HTMLResponse)
async def vms_page(request: Request):
    config = get_config()
    vms = []
    proxmox_error = None
    try:
        vms = await _get_cached_vms(config)
    except Exception as e:
        proxmox_error = str(e)
    return templates.TemplateResponse("vms.html", {
        "request": request,
        "vms": vms,
        "proxmox_error": proxmox_error,
    })


@app.get("/vms/{vmid}/row", response_class=HTMLResponse)
async def vm_row(vmid: int, request: Request):
    config = get_config()
    loop = asyncio.get_event_loop()
    vms = await loop.run_in_executor(None, _proxmox.list_vms)
    _invalidate_vm_cache()
    vm = next((v for v in vms if v.vmid == vmid), None)
    if not vm:
        raise HTTPException(status_code=404, detail="VM not found")
    vm.exclude = vmid in set(config.vms.exclude_vmids)
    return templates.TemplateResponse("vm_row.html", {"request": request, "vm": vm})


def _build_pods_context(config, pods_raw: Optional[list]) -> dict:
    """Shared logic for both the full k8s page and the pods fragment."""
    if pods_raw is None:
        return {"pods": [], "k8s_error": None, "loading": True}
    pods = sorted(
        [p for p in pods_raw if p["phase"] == "Running"],
        key=lambda p: (p["node"] or "", p["namespace"], p["deployment"] or "", p["name"]),
    )
    return {"pods": pods, "k8s_error": None, "loading": False}


@app.get("/k8s", response_class=HTMLResponse)
async def k8s_page(request: Request):
    config = get_config()
    ctx: dict = {"pods": [], "k8s_error": None, "loading": False}

    if config.k3s.enabled and _k3s:
        ctx = _build_pods_context(config, await _get_cached_k3s_pods())

    return templates.TemplateResponse("k8s.html", {
        "request": request,
        "k3s_enabled": config.k3s.enabled,
        **ctx,
    })


@app.get("/k8s/pods", response_class=HTMLResponse)
async def k8s_pods_fragment(request: Request):
    config = get_config()
    ctx: dict = {"pods": [], "k8s_error": None, "loading": False}

    if config.k3s.enabled and _k3s:
        ctx = _build_pods_context(config, await _get_cached_k3s_pods())
    elif not config.k3s.enabled:
        ctx = {"pods": [], "k8s_error": "K3s not enabled", "loading": False}

    return templates.TemplateResponse("k8s_pods_fragment.html", {
        "request": request,
        **ctx,
    })


@app.get("/events", response_class=HTMLResponse)
async def events_page(request: Request):
    return templates.TemplateResponse("events.html", {
        "request": request,
        "events": event_log.entries(),
    })


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    config = get_config()
    return templates.TemplateResponse("settings.html", {
        "request": request,
        "config": config,
    })


@app.post("/settings", response_class=HTMLResponse)
async def save_settings(request: Request):
    form = await request.form()

    config = get_config()

    # Log level
    log_level = form.get("log_level", "INFO").upper()
    if log_level in ("DEBUG", "INFO", "WARNING", "ERROR"):
        config.log_level = log_level

    # NUT
    config.nut.host = form.get("nut_host", config.nut.host)
    config.nut.port = int(form.get("nut_port", config.nut.port))
    config.nut.ups_name = form.get("nut_ups_name", config.nut.ups_name)
    config.nut.username = form.get("nut_username", "")
    config.nut.password = form.get("nut_password", "")
    config.nut.polling_interval = int(form.get("nut_polling_interval", config.nut.polling_interval))

    # Thresholds
    config.thresholds.brownout_duration = int(form.get("brownout_duration", config.thresholds.brownout_duration))
    config.thresholds.warning_battery_pct = int(form.get("warning_battery_pct", config.thresholds.warning_battery_pct))
    config.thresholds.critical_battery_pct = int(form.get("critical_battery_pct", config.thresholds.critical_battery_pct))
    config.thresholds.shutdown_battery_pct = int(form.get("shutdown_battery_pct", config.thresholds.shutdown_battery_pct))
    config.thresholds.shutdown_runtime_secs = int(form.get("shutdown_runtime_secs", config.thresholds.shutdown_runtime_secs))
    config.thresholds.power_stability_duration = int(form.get("power_stability_duration", config.thresholds.power_stability_duration))

    # Proxmox
    config.proxmox.host = form.get("proxmox_host", config.proxmox.host)
    config.proxmox.user = form.get("proxmox_user", config.proxmox.user)
    config.proxmox.token_name = form.get("proxmox_token_name", config.proxmox.token_name)
    if form.get("proxmox_token_value"):
        config.proxmox.token_value = form.get("proxmox_token_value")
    config.proxmox.node = form.get("proxmox_node", config.proxmox.node)
    config.proxmox.verify_ssl = form.get("proxmox_verify_ssl") == "on"

    # k3s
    config.k3s.enabled = form.get("k3s_enabled") == "on"
    config.k3s.api_url = form.get("k3s_api_url", config.k3s.api_url)
    if form.get("k3s_token"):
        config.k3s.token = form.get("k3s_token")
    config.k3s.verify_ssl = form.get("k3s_verify_ssl") == "on"
    nodes_raw = form.get("k3s_nodes", "")
    config.k3s.nodes = [n.strip() for n in nodes_raw.split(",") if n.strip()]

    # Notifications
    urls_raw = form.get("apprise_urls", "")
    config.notifications.apprise_urls = [u.strip() for u in urls_raw.splitlines() if u.strip()]
    events = config.notifications.events
    events.power_outage = form.get("event_power_outage") == "on"
    events.power_restored = form.get("event_power_restored") == "on"
    events.battery_warning = form.get("event_battery_warning") == "on"
    events.battery_critical = form.get("event_battery_critical") == "on"
    events.shutdown_initiated = form.get("event_shutdown_initiated") == "on"
    events.vm_shutdown = form.get("event_vm_shutdown") == "on"
    events.vm_started = form.get("event_vm_started") == "on"
    events.k3s_drained = form.get("event_k3s_drained") == "on"
    events.brownout_detected = form.get("event_brownout_detected") == "on"
    events.power_stable = form.get("event_power_stable") == "on"

    # VMs
    shutdown_order_raw = form.get("shutdown_order", "auto").strip()
    if shutdown_order_raw == "auto":
        config.vms.shutdown_order = "auto"
    else:
        try:
            config.vms.shutdown_order = [int(x.strip()) for x in shutdown_order_raw.split(",") if x.strip()]
        except ValueError:
            config.vms.shutdown_order = "auto"

    startup_delay_raw = form.get("startup_delay_override", "").strip()
    config.vms.startup_delay_override = int(startup_delay_raw) if startup_delay_raw else None

    exclude_raw = form.get("exclude_vmids", "").strip()
    try:
        config.vms.exclude_vmids = [int(x.strip()) for x in exclude_raw.split(",") if x.strip()]
    except ValueError:
        config.vms.exclude_vmids = []

    save_config(config)
    _build_services(config)
    event_log.add("settings", "Configuration saved and reloaded")

    return RedirectResponse(url="/settings?saved=1", status_code=303)


@app.get("/api/status")
async def api_status():
    config = get_config()
    return {
        "power_state": _power_sm.state if _power_sm else "UNKNOWN",
        "ups": {
            "battery_charge": _last_ups_status.battery_charge if _last_ups_status else None,
            "battery_runtime": _last_ups_status.battery_runtime if _last_ups_status else None,
            "ups_status": _last_ups_status.ups_status if _last_ups_status else "",
            "ups_load": _last_ups_status.ups_load if _last_ups_status else None,
            "on_battery": _last_ups_status.on_battery if _last_ups_status else False,
        },
        "nut_error": _nut_error,
    }


@app.get("/api/vms")
async def api_vms():
    try:
        loop = asyncio.get_event_loop()
        vms = await loop.run_in_executor(None, _proxmox.list_vms)
        return [
            {
                "vmid": v.vmid,
                "name": v.name,
                "status": v.status,
                "vm_type": v.vm_type,
                "boot_order": v.boot_order,
                "startup_delay": v.startup_delay,
                "startup_enabled": v.startup_enabled,
            }
            for v in vms
        ]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/events")
async def api_events():
    return event_log.entries()


@app.post("/api/vms/{vmid}/shutdown")
async def vm_shutdown(vmid: int):
    config = get_config()
    vms = await _get_cached_vms(config)
    vm = next((v for v in vms if v.vmid == vmid), None)
    if not vm:
        raise HTTPException(status_code=404, detail="VM not found")
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _proxmox.shutdown_vm, vmid, vm.vm_type)
    _invalidate_vm_cache()
    msg = f"Manually shut down VM {vmid} ({vm.name})"
    event_log.add("vm_shutdown", msg)
    await _notifications.send("vm_shutdown", {"vmid": vmid, "name": vm.name})
    return {"ok": True}


@app.post("/api/vms/{vmid}/start")
async def vm_start(vmid: int):
    config = get_config()
    vms = await _get_cached_vms(config)
    vm = next((v for v in vms if v.vmid == vmid), None)
    if not vm:
        raise HTTPException(status_code=404, detail="VM not found")
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _proxmox.start_vm, vmid, vm.vm_type)
    _invalidate_vm_cache()
    msg = f"Manually started VM {vmid} ({vm.name})"
    event_log.add("vm_started", msg)
    await _notifications.send("vm_started", {"vmid": vmid, "name": vm.name})
    return {"ok": True}


@app.post("/api/vms/refresh")
async def refresh_vms():
    _invalidate_vm_cache()
    return {"ok": True}


@app.post("/api/vms/{vmid}/boot-config")
async def vm_set_boot_config(vmid: int, request: Request):
    body = await request.json()
    config = get_config()
    vms = await _get_cached_vms(config)
    vm = next((v for v in vms if v.vmid == vmid), None)
    if not vm:
        raise HTTPException(status_code=404, detail="VM not found")
    order = int(body.get("boot_order", vm.boot_order))
    delay = int(body.get("startup_delay", vm.startup_delay))
    enabled = bool(body.get("startup_enabled", vm.startup_enabled))
    loop = asyncio.get_event_loop()
    try:
        await loop.run_in_executor(None, _proxmox.set_startup_config, vmid, vm.vm_type, order, delay, enabled)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    _invalidate_vm_cache()
    event_log.add("vm_config", f"Updated boot config for VM {vmid}: order={order}, delay={delay}")
    return {"ok": True}


@app.post("/api/notifications/test", response_class=HTMLResponse)
async def test_notification(request: Request):
    form = await request.form()
    urls = [u.strip() for u in form.get("apprise_urls", "").splitlines() if u.strip()]
    if not urls:
        return HTMLResponse('<span style="color:var(--red)">No Apprise URLs configured</span>')
    try:
        import apprise as apprise_lib
        ap = apprise_lib.Apprise()
        for url in urls:
            ap.add(url)
        success = await ap.async_notify(title="proxnut-manager Test", body="Notification test successful.")
        if not success:
            return HTMLResponse('<span style="color:var(--red)">Delivery failed — check your URLs</span>')
    except Exception as e:
        return HTMLResponse(f'<span style="color:var(--red)">Error: {e}</span>')
    return HTMLResponse('<span style="color:var(--green)">Sent successfully</span>')
