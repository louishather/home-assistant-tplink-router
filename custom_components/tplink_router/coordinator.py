from __future__ import annotations
import hashlib
import asyncio
import logging
from datetime import timedelta, datetime
from logging import Logger
from collections.abc import Callable
from typing import Any, Type
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from tplinkrouterc6u import (
    VPN,
    TplinkRouterProvider,
    AbstractRouter,
    Firmware,
    Status,
    RepeaterStatus,
    Connection,
    LTEStatus,
    SMS,
    ServingCell,
    VpnClientStatus,
    VPNStatus,
    PortStatus,
    RouterPortStatus,
    IPv4Reservation,
    MeshNode,
    MeshApClients,
    AccessControlStatus,
    BlockedDevice,
)
try:
    from tplinkrouterc6u import IPv4DHCPLease
except ImportError:  # pragma: no cover - older tplinkrouterc6u without DHCP leases
    IPv4DHCPLease = Any  # type: ignore[misc, assignment]
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.update_coordinator import UpdateFailed
from .const import (
    DOMAIN,
    DEFAULT_NAME,
    DEFAULT_SCAN_PAUSE,
    DEFAULT_OFFLINE_TIMEOUT,
)
from homeassistant.exceptions import HomeAssistantError
from tplinkrouterc6u import ClientError as RouterResponseError
from .utils import safe_call, is_retryable_error, _is_network_error
from .wifi_password import (
    WIFI_PASSWORD_POLL_EVERY,
    collect_wifi_passwords,
)


# Fork: get_status() extra requests that lean status turns off for good. These are the library's
# own "supported" flags (C6U family); it sets them to False itself when a router rejects one.
LEAN_STATUS_OFF_FLAGS = ("_smart_network", "_wan_ipv4_dynamic", "_internet_status")
# CPU/memory: read on the slow poll only, so the CPU and memory sensors keep working.
LEAN_STATUS_PERF_FLAG = "_perf_status"


def apply_lean_status(router: AbstractRouter) -> None:
    """Turn off the optional get_status() requests the client has (no-op for other clients)."""
    for flag in LEAN_STATUS_OFF_FLAGS:
        if hasattr(router, flag):
            setattr(router, flag, False)


class SessionTakenOver(Exception):
    """Fork: the held login stopped working, most likely because someone else logged in."""


def supports_led_control(router: AbstractRouter) -> bool:
    """Return True when the client exposes LED get/set methods (e.g. TL-SG108E)."""
    return hasattr(router, "led_status") and hasattr(router, "set_led")


# get_access_control() is two HTTP reads; refresh enable/mode less often than the blacklist.
ACCESS_CONTROL_STATUS_POLL_EVERY = 3


def supports_access_control(router: AbstractRouter) -> bool:
    """Return True when the client exposes the full Access Control blacklist API."""
    return all(
        hasattr(router, name)
        for name in (
            "get_blocked_devices",
            "block_device",
            "unblock_device",
            "get_access_control",
            "set_access_control",
        )
    )


def collect_mesh_nodes(router: AbstractRouter, logger: Logger) -> list[MeshNode] | None:
    """Return the EasyMesh node list, or None when this client can never provide one.

    None is the "stop asking" signal, matching how the other optional payloads in
    collect_status are gated. It covers both an older tplinkrouterc6u without the
    method and a client that implements the abstract default, so neither case logs
    a warning on every poll. A transient failure returns an empty list instead, so
    polling resumes on the next cycle.
    """
    getter = getattr(router, "get_mesh_nodes", None)
    if getter is None:
        return None
    try:
        return getter()
    except NotImplementedError:
        return None
    except Exception:
        logger.warning("TPLink Router failed to fetch mesh nodes", exc_info=True)
        return []


def collect_mesh_clients(
    router: AbstractRouter, logger: Logger
) -> list[MeshApClients] | None:
    """Return EasyMesh AP client lists, or None when this client can never provide them.

    Same None / list contract as collect_mesh_nodes: unsupported (missing method or
    abstract NotImplementedError) stops polling; a transient failure returns [] so
    the next cycle retries. Each successful call may hit the router once per AP.
    """
    getter = getattr(router, "get_mesh_clients", None)
    if getter is None:
        return None
    try:
        return getter()
    except NotImplementedError:
        return None
    except Exception:
        logger.warning("TPLink Router failed to fetch mesh clients", exc_info=True)
        return []


def enrich_status_with_mesh_clients(
    status: Status, mesh_ap_list: list[MeshApClients] | None
) -> None:
    """Copy EasyMesh AP name and client signal onto matching get_status() devices."""
    if not mesh_ap_list:
        return
    devices_by_mac = {device.macaddr: device for device in status.devices}
    for ap in mesh_ap_list:
        for client in ap.clients:
            mesh_client_device = devices_by_mac.get(client.macaddr)
            if not mesh_client_device:
                continue
            mesh_client_device.ap_name = ap.name
            if client.signal is not None:
                mesh_client_device.signal = client.signal


def collect_repeater_status(
    router: AbstractRouter,
    logger: Logger,
    default: RepeaterStatus | None = None,
) -> RepeaterStatus | None:
    """Read extender backhaul; keep *default* when a transient poll fails."""
    getter = getattr(router, "get_repeater_status", None)
    if getter is None:
        return None
    return safe_call(
        getter,
        logger,
        "fetch repeater backhaul",
        default=default,
        level=logging.DEBUG,
    )


def collect_status(
        router: AbstractRouter,
        lte_status: LTEStatus | None,
        serving_cells: list[ServingCell] | None,
        vpn_server_status: VPNStatus | None,
        vpn_client_status: VpnClientStatus | None,
        port_status: list[PortStatus | RouterPortStatus] | None,
        reservations: list[IPv4Reservation] | None,
        logger: Logger,
        mesh_nodes: list[MeshNode] | None = None,
        mesh_ap_list: list[MeshApClients] | None = None,
        led_status: bool | None = None,
        access_control: AccessControlStatus | None = None,
        blocked_devices: list[BlockedDevice] | None = None,
        poll_access_control_status: bool = True,
        repeater_status: RepeaterStatus | None = None,
        dhcp_leases: list[IPv4DHCPLease] | None = None,
        slow: bool = True,
) -> tuple[Status, LTEStatus | None, list[ServingCell] | None, VPNStatus | None,
           VpnClientStatus | None, list[PortStatus | RouterPortStatus] | None, list[SMS] | None,
           list[IPv4Reservation] | None, list[MeshNode] | None, list[MeshApClients] | None, bool | None,
           AccessControlStatus | None, list[BlockedDevice] | None, list[IPv4DHCPLease] | None,
           RepeaterStatus | None]:
    """Gather all status data from the router; a failing SMS fetch must not break the update.

    Fork: with slow=False only status/clients, LTE and SMS are read; everything else is passed
    back unchanged (the slow poll interval reads it).
    """
    status = router.get_status()
    sms_list = None
    if lte_status is not None:
        lte_status = router.get_lte_status()
    if serving_cells is not None:
        serving_cells = router.get_lte_serving_cells()
    if not slow:
        sms_list = None
        if hasattr(router, "get_sms") and lte_status is not None:
            sms_list = safe_call(router.get_sms, logger, "fetch SMS")
        # Fork: mesh clients are slow data; keep ap_name/signal from the last read on fresh status.
        if mesh_ap_list:
            enrich_status_with_mesh_clients(status, mesh_ap_list)
        return (
            status, lte_status, serving_cells, vpn_server_status, vpn_client_status, port_status,
            sms_list, reservations, mesh_nodes, mesh_ap_list, led_status, access_control,
            blocked_devices, dhcp_leases, repeater_status,
        )
    if vpn_server_status is not None:
        vpn_server_status = router.get_vpn_status()
    if vpn_client_status is not None:
        vpn_client_status = router.get_vpn_client_status()
    if port_status is not None:
        port_status = router.get_port_status()
    if mesh_nodes is not None:
        mesh_nodes = collect_mesh_nodes(router, logger)
    # Independent of mesh_nodes: tplinkrouterc6u 5.44+ no longer fills ap_name/signal
    # in get_status(); merge from get_mesh_clients when the user opted in at setup.
    if mesh_ap_list is not None:
        mesh_ap_list = collect_mesh_clients(router, logger)
        enrich_status_with_mesh_clients(status, mesh_ap_list)
    if hasattr(router, "get_sms") and lte_status is not None:
        sms_list = safe_call(router.get_sms, logger, "fetch SMS")
    if reservations is not None:
        reservations = safe_call(router.get_ipv4_reservations, logger, "fetch IPv4 reservations")
    # Keep the last known leases when one poll fails; None (disabled/unsupported) is never asked for.
    if dhcp_leases is not None:
        dhcp_leases = safe_call(
            router.get_ipv4_dhcp_leases, logger, "fetch IPv4 DHCP leases", default=dhcp_leases
        )
    if led_status is not None:
        led_status = safe_call(
            router.led_status, logger, "fetch LED status", level=logging.DEBUG
        )
    # Keep the last known Access Control state when one poll fails, so the
    # switches stay in place; None (unsupported) is never asked for.
    # Blacklist is polled every cycle (Blocked switches); enable/mode less often
    # because get_access_control() is two HTTP reads on the router.
    if access_control is not None and poll_access_control_status:
        access_control = safe_call(
            router.get_access_control, logger, "fetch Access Control status", default=access_control
        )
    if blocked_devices is not None:
        blocked_devices = safe_call(
            router.get_blocked_devices, logger, "fetch blocked devices", default=blocked_devices
        )
    repeater_status = collect_repeater_status(
        router, logger, default=repeater_status
    )
    return (
        status,
        lte_status,
        serving_cells,
        vpn_server_status,
        vpn_client_status,
        port_status,
        sms_list,
        reservations,
        mesh_nodes,
        mesh_ap_list,
        led_status,
        access_control,
        blocked_devices,
        dhcp_leases,
        repeater_status,
    )


class TPLinkRouterCoordinator(DataUpdateCoordinator):
    def __init__(
            self,
            hass: HomeAssistant,
            router: AbstractRouter,
            update_interval: int,
            firmware: Firmware,
            status: Status,
            lte_status: LTEStatus | None,
            logger: Logger,
            unique_id: str,
            vpn_server_status: VPNStatus | None = None,
            vpn_client_status: VpnClientStatus | None = None,
            serving_cells: list[ServingCell] | None = None,
            port_status: list[PortStatus | RouterPortStatus] | None = None,
            retries: int = 3,
            backoff_seconds: float = 1.0,
            scan_pause_minutes: int = DEFAULT_SCAN_PAUSE,
            offline_timeout_seconds: int = DEFAULT_OFFLINE_TIMEOUT,
            failure_cooldown_seconds: int = 0,
            slow_scan_interval_seconds: int = 0,
            hold_session: bool = False,
            yield_minutes: int = 3,
            lean_status: bool = False,
            reservations: list[IPv4Reservation] | None = None,
            support_dhcp_reservations: bool = True,
            mesh_nodes: list[MeshNode] | None = None,
            mesh_ap_list: list[MeshApClients] | None = None,
            led_status: bool | None = None,
            access_control: AccessControlStatus | None = None,
            blocked_devices: list[BlockedDevice] | None = None,
            dhcp_leases: list[IPv4DHCPLease] | None = None,
            repeater_status: RepeaterStatus | None = None,
            wifi_passwords: dict[str, dict[str, Any]] | None = None,
            wifi_password_unsupported: set[str] | None = None,
    ) -> None:
        self.router = router
        # ConfigEntry.entry_id (not the flow unique_id / LAN MAC). Used in entity
        # unique_ids and as config_entry_id for device-registry lookups.
        self.unique_id = unique_id
        self.status = status
        self.tracked = {}
        self.lte_status = lte_status
        self.serving_cells = serving_cells
        self.port_status = port_status
        self.retries = retries
        self.backoff_seconds = backoff_seconds
        self.scan_pause_minutes = scan_pause_minutes
        self.offline_timeout_seconds = offline_timeout_seconds
        # Fork: after an update fails (all retries used), don't log in again until this time.
        self.failure_cooldown_seconds = failure_cooldown_seconds
        self.cooldown_until: datetime | None = None
        # Fork: read the slow data (everything but status/clients) at most this often; 0 = every poll.
        self.slow_scan_interval_seconds = slow_scan_interval_seconds
        self._last_slow_update: datetime | None = None
        self.slow_refresh_requested = False
        # Fork: held login. _session_used is when the held session last worked (None = no session).
        self.hold_session = hold_session
        self.yield_minutes = yield_minutes
        self._session_used: datetime | None = None
        self.yield_until: datetime | None = None
        self._update_interval_seconds = update_interval
        # Fork: lean status. _perf_unsupported is set once the router rejects the CPU/memory read
        # (the library then turns its flag off), so the slow poll stops asking.
        self.lean_status = lean_status
        self._perf_unsupported = False
        # list (incl. []) means "ask each poll"; None means the client cannot provide
        # a node list. Setup probes once so entities exist before the first interval.
        self.mesh_nodes: list[MeshNode] | None = mesh_nodes
        # Same None/list contract for optional EasyMesh client enrichment (ap_name/signal).
        self.mesh_ap_list: list[MeshApClients] | None = mesh_ap_list
        # None when the client has no repeater API; otherwise last successful reading.
        self.repeater_status = repeater_status
        self.led_status: bool | None = led_status
        # None means the client has no Access Control support (no entities, no polling).
        self.access_control: AccessControlStatus | None = access_control
        self.blocked_devices: list[BlockedDevice] | None = blocked_devices
        self._access_control_poll_count = 0
        # Opt-in probe from setup. None: option off, no get_wifi, or the probe
        # raised — do not poll and do not add sensors. A dict (even empty) keeps
        # polling. Keys in _wifi_password_unsupported raised before any successful
        # read and are not called again.
        self.wifi_passwords = wifi_passwords
        self._wifi_password_unsupported: set[str] = set(wifi_password_unsupported or ())
        self._wifi_password_poll_count = 0
        # Plain keyword arguments to register the device at setup: reading a
        # DeviceInfo as a dict is deprecated since it became a dataclass.
        self.device_info_kwargs: dict[str, Any] = {
            "configuration_url": router.host,
            "connections": {(CONNECTION_NETWORK_MAC, self.status.lan_macaddr)},
            "identifiers": {(DOMAIN, self.status.lan_macaddr)},
            "manufacturer": "TPLink",
            "model": firmware.model,
            "name": DEFAULT_NAME,
            "sw_version": firmware.firmware_version,
            "hw_version": firmware.hardware_version,
        }
        self.device_info = DeviceInfo(**self.device_info_kwargs)

        self.vpn_server_status = vpn_server_status
        self.vpn_client_status = vpn_client_status
        self.reservations: list[IPv4Reservation] | None = reservations
        self.support_dhcp_reservations = support_dhcp_reservations
        # list (incl. []) means "ask each poll"; None means disabled or unsupported.
        self.dhcp_leases: list[IPv4DHCPLease] | None = dhcp_leases

        self.scan_stopped_at: datetime | None = None
        # Cancels the reload scheduled after a client device was deleted.
        self.removal_reload_unsub: CALLBACK_TYPE | None = None
        self._last_update_time: datetime | None = None
        self._sms_hashes: set[str] = set()
        self.new_sms: list[SMS] = []
        self._lock = asyncio.Lock()
        # Set by async_stop() on unload/reload so in-flight polls skip new
        # authorize/request cycles and retries instead of blocking shutdown.
        self._shutting_down = False

        super().__init__(
            hass,
            logger,
            name=DOMAIN,
            update_interval=timedelta(seconds=update_interval),
        )

    def _should_stop_polling(self) -> bool:
        return self._shutting_down or bool(getattr(self.hass, "is_stopping", False))

    async def async_stop(self) -> None:
        """Stop scheduled polls and skip further router requests (unload/reload)."""
        self._shutting_down = True
        await self.async_shutdown()

    @staticmethod
    async def get_client(hass: HomeAssistant, host: str, password: str, username: str, logger: Logger,
                         verify_ssl: bool) -> AbstractRouter:
        return await hass.async_add_executor_job(TplinkRouterProvider.get_client, host, password, username,
                                                 logger, verify_ssl)

    @staticmethod
    def get_client_by_class(client_class: str) -> Type[AbstractRouter]:
        return TplinkRouterProvider.get_clients()[client_class]

    @staticmethod
    def request(router: AbstractRouter, callback: Callable):
        router.authorize()
        try:
            return callback()
        finally:
            try:
                router.logout()
            except Exception:
                # Do not block updates if logout fails.
                pass

    def _session_request(self, callback: Callable) -> Any:
        """Run callback with a login: per request (default) or a held session (fork option).

        With a held session, a request that fails on a session that worked before (and isn't a
        network error) raises SessionTakenOver: the router dropped HA's login, which on these
        single-session routers means someone else logged in. Runs in the executor, under _lock.
        """
        if getattr(self, "hold_session", False) is not True:
            return TPLinkRouterCoordinator.request(self.router, callback)
        last = self._session_used
        # A session left idle past a couple of update intervals (pauses, cooldowns) may have timed
        # out on the router; log in again instead of mistaking that for a takeover.
        idle_limit = timedelta(seconds=max(60, 2 * int(self._update_interval_seconds or 0)))
        reused = last is not None and datetime.now() - last <= idle_limit
        if not reused:
            self._session_used = None
            self.router.authorize()
        try:
            result = callback()
        except Exception as error:
            self._session_used = None
            # Only the router refusing the request itself (ClientError) counts; library checks
            # such as "reservation already exists" (plain ClientException) are real errors.
            if reused and isinstance(error, RouterResponseError) and not _is_network_error(error):
                raise SessionTakenOver(str(error)) from error
            raise
        self._session_used = datetime.now()
        return result

    def close_session(self) -> None:
        """Log out of a held session (entry unload). Runs in the executor."""
        if getattr(self, "_session_used", None) is None:
            return
        self._session_used = None
        try:
            self.router.logout()
        except Exception:
            pass

    def _check_not_yielding(self) -> None:
        yield_until = getattr(self, "yield_until", None)
        if yield_until is not None and datetime.now() < yield_until:
            raise HomeAssistantError(
                "Someone else is logged in to the router; Home Assistant is leaving it alone until "
                f"{yield_until:%H:%M:%S}. Try again after that."
            )

    async def _run_router_request(self, callback: Callable) -> Any:
        self._check_not_yielding()
        async with self._lock:
            try:
                result = await self.hass.async_add_executor_job(self._session_request, callback)
            except SessionTakenOver as error:
                minutes = int(getattr(self, "yield_minutes", 0) or 0)
                if minutes > 0:
                    self.yield_until = datetime.now() + timedelta(minutes=minutes)
                raise HomeAssistantError(
                    "Someone else is logged in to the router; Home Assistant will leave it alone "
                    f"for {minutes} min. Try again after that."
                ) from error
        # Fork: a change may affect slow data (reservations, LED, access control...): re-read it next poll.
        self.slow_refresh_requested = True
        return result

    def _lean_before_status(self, slow: bool) -> bool:
        """Lean status: allow the CPU/memory read on slow polls only. Returns whether it's allowed.

        Runs in the executor, just before get_status().
        """
        router = self.router
        if getattr(self, "lean_status", False) is not True or not hasattr(router, LEAN_STATUS_PERF_FLAG):
            return False
        apply_lean_status(router)
        allowed = slow and not getattr(self, "_perf_unsupported", False)
        setattr(router, LEAN_STATUS_PERF_FLAG, allowed)
        return allowed

    def _lean_after_status(self, status: Status, perf_allowed: bool) -> None:
        """Lean status: note a rejected CPU/memory read, and keep the last values between reads."""
        if getattr(self, "lean_status", False) is not True or not hasattr(self.router, LEAN_STATUS_PERF_FLAG):
            return
        if perf_allowed and getattr(self.router, LEAN_STATUS_PERF_FLAG) is False:
            self._perf_unsupported = True
        previous = getattr(self, "status", None)
        if previous is None or status is previous:
            return
        if status.cpu_usage is None:
            status.cpu_usage = previous.cpu_usage
        if status.mem_usage is None:
            status.mem_usage = previous.mem_usage

    def _slow_due(self) -> bool:
        interval = int(getattr(self, "slow_scan_interval_seconds", 0) or 0)
        last = getattr(self, "_last_slow_update", None)
        return (
            interval <= 0
            or last is None
            or getattr(self, "slow_refresh_requested", False)
            or datetime.now() - last >= timedelta(seconds=interval)
        )

    async def reboot(self) -> None:
        await self._run_router_request(self.router.reboot)

    async def set_wifi(self, wifi: Connection, enable: bool) -> None:
        def callback():
            self.router.set_wifi(wifi, enable)

        await self._run_router_request(callback)

    async def set_vpn_server(self, kind: VPN, enable: bool) -> None:
        def callback():
            self.router.set_vpn(kind, enable)

        await self._run_router_request(callback)

    async def set_vpn_client(self, enable: bool) -> None:
        def callback():
            self.router.set_vpn_client(enable)

        await self._run_router_request(callback)

    async def set_vpn_client_server(self, server_id, enable: bool) -> None:
        def callback():
            self.router.set_vpn_client_server(server_id, enable)

        await self._run_router_request(callback)

    async def set_vpn_client_device(self, mac: str, enable: bool) -> None:
        def callback():
            self.router.set_vpn_client_device(mac, enable)

        await self._run_router_request(callback)

    async def set_ipv4_dhcps(self, enable: bool) -> None:
        def callback():
            self.router.set_ipv4_dhcps(enable)

        await self._run_router_request(callback)

    async def set_ewan_connect(self, enable: bool) -> None:
        def callback():
            self.router.set_ewan_connect(enable)

        await self._run_router_request(callback)

    async def set_led(self, enable: bool) -> None:
        def callback():
            self.router.set_led(enable)

        await self._run_router_request(callback)

    async def add_ipv4_reservation(
        self, mac: str, ip: str, comment: str = "", enable: bool = True
    ) -> None:
        def callback():
            self.router.add_ipv4_reservation(mac, ip, comment, enable)

        await self._run_router_request(callback)
        await self.async_request_refresh()

    async def delete_ipv4_reservation(self, mac: str) -> None:
        def callback():
            self.router.delete_ipv4_reservation(mac)

        await self._run_router_request(callback)
        await self.async_request_refresh()

    async def set_access_control(self, enable: bool) -> None:
        """Turn Access Control on or off; the router's blacklist/whitelist mode is left as it is."""
        def callback():
            self.router.set_access_control(enable=enable)
            return self.router.get_access_control()

        self.access_control = await self._run_router_request(callback)
        self.async_update_listeners()

    async def block_device(self, mac: str, name: str = "") -> None:
        """Add a device to the blacklist; never turns Access Control on or changes the mode."""
        def callback():
            self.router.block_device(mac, name)
            return self.router.get_blocked_devices()

        self.blocked_devices = await self._run_router_request(callback)
        self.async_update_listeners()

    async def unblock_device(self, mac: str) -> None:
        def callback():
            self.router.unblock_device(mac)
            return self.router.get_blocked_devices()

        self.blocked_devices = await self._run_router_request(callback)
        self.async_update_listeners()

    async def send_sms(self, number: str, text: str) -> None:
        def callback():
            self.router.send_sms(number, text)

        await self._run_router_request(callback)

    async def _async_update_data(self):
        """Asynchronous update of all data, waiting out the cooldown after a failed update."""
        yield_until = getattr(self, "yield_until", None)
        if yield_until is not None:
            if datetime.now() < yield_until:
                raise UpdateFailed(
                    f"Leaving the router alone until {yield_until:%H:%M:%S}: another login took "
                    "over the session"
                )
            self.yield_until = None
        cooldown_until = getattr(self, "cooldown_until", None)
        if cooldown_until is not None:
            if datetime.now() < cooldown_until:
                # Keep entities unavailable rather than showing stale data as fresh.
                raise UpdateFailed(
                    f"Waiting until {cooldown_until:%H:%M:%S} after a failed update "
                    "before logging in to the router again"
                )
            self.cooldown_until = None
        try:
            await self._async_update_data_with_retries()
        except SessionTakenOver as error:
            minutes = int(getattr(self, "yield_minutes", 0) or 0)
            if minutes > 0:
                self.yield_until = datetime.now() + timedelta(minutes=minutes)
            self.logger.warning(
                "TPLink Router %s: another login took over the session; leaving the router alone "
                "for %s min (%s)",
                self.router.host,
                minutes,
                error,
            )
            raise UpdateFailed(
                f"Another login took over the router session; waiting {minutes} min"
            ) from error
        except Exception:
            cooldown = int(getattr(self, "failure_cooldown_seconds", 0) or 0)
            if cooldown > 0:
                self.cooldown_until = datetime.now() + timedelta(seconds=cooldown)
                self.logger.warning(
                    "TPLink Router update failed; not polling %s again for %s s",
                    self.router.host,
                    cooldown,
                )
            raise

    async def _async_update_data_with_retries(self):
        """One update: authorize, read everything, log out, retrying transient failures."""
        retries = max(1, int(self.retries))
        last_error: Exception | None = None

        slow = self._slow_due()
        # Count a password poll once per update, not once per retry.
        wifi_poll_counted = False

        def update_once():
            nonlocal wifi_poll_counted
            # Blacklist every cycle; enable/mode every Nth (get_access_control is 2 reads).
            if not slow:
                poll_ac_status = False

                def collect_fast():
                    perf_allowed = self._lean_before_status(False)
                    collected = collect_status(
                        self.router, self.lte_status, self.serving_cells, self.vpn_server_status,
                        self.vpn_client_status, self.port_status, self.reservations, self.logger,
                        self.mesh_nodes, self.mesh_ap_list, self.led_status, self.access_control,
                        self.blocked_devices, poll_access_control_status=poll_ac_status,
                        repeater_status=getattr(self, "repeater_status", None),
                        dhcp_leases=getattr(self, "dhcp_leases", None), slow=False,
                    )
                    self._lean_after_status(collected[0], perf_allowed)
                    return collected

                return self._session_request(collect_fast)
            self._access_control_poll_count += 1
            poll_ac_status = (
                self._access_control_poll_count % ACCESS_CONTROL_STATUS_POLL_EVERY == 1
            )
            # Fork: Wi-Fi passwords are slow data too. With a slow interval set, read them on
            # every slow poll; with it off (every update is slow), keep upstream's every-Nth.
            poll_wifi_passwords = False
            # getattr: tests build bare coordinators without __init__.
            if getattr(self, "wifi_passwords", None) is not None:
                if not wifi_poll_counted:
                    wifi_poll_counted = True
                    self._wifi_password_poll_count += 1
                poll_wifi_passwords = (
                    int(getattr(self, "slow_scan_interval_seconds", 0) or 0) > 0
                    or self._wifi_password_poll_count % WIFI_PASSWORD_POLL_EVERY == 1
                )

            def collect():
                perf_allowed = self._lean_before_status(True)
                collected = collect_status(
                    self.router,
                    self.lte_status,
                    self.serving_cells,
                    self.vpn_server_status,
                    self.vpn_client_status,
                    self.port_status,
                    self.reservations,
                    self.logger,
                    self.mesh_nodes,
                    self.mesh_ap_list,
                    self.led_status,
                    self.access_control,
                    self.blocked_devices,
                    poll_access_control_status=poll_ac_status,
                    repeater_status=self.repeater_status,
                    dhcp_leases=getattr(self, "dhcp_leases", None),
                )
                self._lean_after_status(collected[0], perf_allowed)
                if poll_wifi_passwords:
                    # getattr: tests build bare coordinators without __init__.
                    skip = getattr(self, "_wifi_password_unsupported", None)
                    if not isinstance(skip, set):
                        skip = set()
                        self._wifi_password_unsupported = skip
                    # None stops polling: get_wifi is missing or every call raised.
                    self.wifi_passwords = collect_wifi_passwords(
                        self.router,
                        collected[0],
                        self.logger,
                        default=self.wifi_passwords,
                        skip=skip,
                    )
                return collected

            return self._session_request(collect)

        for attempt in range(retries):
            if self._should_stop_polling():
                return
            try:
                # Hold the router lock only for the authorize/request/logout cycle,
                # not for inter-attempt backoff, so switch/reboot/SMS can proceed.
                async with self._lock:
                    if self._should_stop_polling():
                        return
                    if self.scan_stopped_at is not None:
                        # scan_pause_minutes == 0 keeps fetching paused until turned
                        # back on manually (no automatic re-enable).
                        if (
                            self.scan_pause_minutes <= 0
                            or self.scan_stopped_at > (
                                datetime.now()
                                - timedelta(minutes=self.scan_pause_minutes)
                            )
                        ):
                            return
                        self.scan_stopped_at = None

                    (
                        self.status,
                        self.lte_status,
                        self.serving_cells,
                        self.vpn_server_status,
                        self.vpn_client_status,
                        self.port_status,
                        sms_list,
                        self.reservations,
                        self.mesh_nodes,
                        self.mesh_ap_list,
                        self.led_status,
                        self.access_control,
                        self.blocked_devices,
                        self.dhcp_leases,
                        self.repeater_status,
                    ) = await self.hass.async_add_executor_job(update_once)

                if slow:
                    self._last_slow_update = datetime.now()
                    self.slow_refresh_requested = False
                if sms_list is not None:
                    self._process_sms_list(sms_list)
                self._last_update_time = datetime.now()
                return
            except SessionTakenOver:
                raise
            except Exception as error:
                if not is_retryable_error(error):
                    raise
                last_error = error
                self.logger.warning(
                    "TPLink Router request attempt %s/%s failed: %s",
                    attempt + 1,
                    retries,
                    error,
                )
                if attempt < retries - 1:
                    if self._should_stop_polling():
                        return
                    await asyncio.sleep(self.backoff_seconds * (attempt + 1))

        if last_error is not None:
            raise last_error

    def _process_sms_list(self, sms_list: list[SMS]) -> None:
        current_hashes: set[str] = set()
        new_items: list[SMS] = []
        for sms in sms_list:
            h = TPLinkRouterCoordinator._hash_item(sms)
            current_hashes.add(h)
            if self._last_update_time is not None and h not in self._sms_hashes:
                new_items.append(sms)
        # Keep only hashes present in the current mailbox to avoid unbounded growth.
        self._sms_hashes = current_hashes
        self.new_sms = new_items

    @staticmethod
    def _hash_item(sms: SMS) -> str:
        key = f"{sms.sender}|{sms.content}|{sms.received_at.isoformat()}"
        return hashlib.sha1(key.encode("utf-8")).hexdigest()
