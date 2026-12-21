"""Fork: lean status turns off get_status() extra requests and reads CPU/memory on slow polls only."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

from custom_components.tplink_router.const import CONF_LEAN_STATUS, DEFAULT_LEAN_STATUS
from custom_components.tplink_router.coordinator import (
    LEAN_STATUS_OFF_FLAGS,
    apply_lean_status,
)

from test_coordinator import _bare_coordinator


class FakeC6U:
    """Just the library's get_status() flags; get_status() records what it would request."""

    def __init__(self, perf_fails=False):
        self._smart_network = True
        self._wan_ipv4_dynamic = True
        self._internet_status = True
        self._perf_status = True
        self.perf_fails = perf_fails
        self.perf_reads = 0
        self.extra_reads = 0
        self.host = "http://router"

    def get_status(self):
        status = SimpleNamespace(cpu_usage=None, mem_usage=None, devices=[])
        if self._perf_status:
            self.perf_reads += 1
            if self.perf_fails:
                self._perf_status = False  # what the library does when the router rejects it
            else:
                status.cpu_usage, status.mem_usage = 0.5, 0.25
        self.extra_reads += sum(getattr(self, flag) for flag in LEAN_STATUS_OFF_FLAGS)
        return status

    def authorize(self):
        pass

    def logout(self):
        pass


def _coordinator(router, lean=True):
    coord, _ = _bare_coordinator(
        slow_scan_interval_seconds=300, lean_status=lean, _perf_unsupported=False,
    )
    coord.router = router
    coord.status = None
    return coord


def test_option_is_off_by_default():
    assert CONF_LEAN_STATUS == "lean_status"
    assert DEFAULT_LEAN_STATUS is False


def test_apply_turns_off_the_extra_reads_but_not_cpu():
    router = FakeC6U()
    apply_lean_status(router)
    assert not router._smart_network and not router._wan_ipv4_dynamic
    assert not router._internet_status
    assert router._perf_status is True


def test_apply_ignores_clients_without_the_flags():
    router = Mock(spec=["get_status"])
    apply_lean_status(router)
    assert not hasattr(router, "_smart_network")


def test_cpu_is_read_on_slow_polls_and_kept_between():
    router = FakeC6U()
    coord = _coordinator(router)
    asyncio.run(coord._async_update_data())  # slow
    assert router.perf_reads == 1 and coord.status.cpu_usage == 0.5
    asyncio.run(coord._async_update_data())  # fast: no CPU read, last value kept
    assert router.perf_reads == 1
    assert coord.status.cpu_usage == 0.5 and coord.status.mem_usage == 0.25
    coord._last_slow_update = datetime.now() - timedelta(seconds=301)
    asyncio.run(coord._async_update_data())  # slow again
    assert router.perf_reads == 2
    assert router.extra_reads == 0


def test_rejected_cpu_read_is_not_asked_again():
    router = FakeC6U(perf_fails=True)
    coord = _coordinator(router)
    asyncio.run(coord._async_update_data())
    assert coord._perf_unsupported is True
    coord._last_slow_update = datetime.now() - timedelta(seconds=301)
    asyncio.run(coord._async_update_data())
    assert router.perf_reads == 1


def test_off_leaves_the_library_alone():
    router = FakeC6U()
    coord = _coordinator(router, lean=False)
    asyncio.run(coord._async_update_data())
    asyncio.run(coord._async_update_data())
    assert router.perf_reads == 2
    assert router.extra_reads == 6
