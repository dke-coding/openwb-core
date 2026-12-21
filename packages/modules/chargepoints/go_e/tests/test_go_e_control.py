"""Tests for the control path and the error handling of the go_e module.

Unlike the other test files in this folder, this one uses the module with
the real openWB runtime classes (ErrorTimerContext, FaultState,
ChargepointState). Only HTTP, the clock, sleep and the store are replaced.
"""

import copy
import types
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlparse

import pytest
from requests.exceptions import ConnectTimeout

from helpermodules import timecheck
from modules.chargepoints.go_e import chargepoint_module as cpm
from modules.chargepoints.go_e.config import GoE
from modules.common.fault_state import FaultStateLevel

START = 1_000_000.0


class SimulatedCharger:
    """Answers /api/status and /api/set like the charger and records the
    set calls. Values are invented."""

    def __init__(self) -> None:
        self.status: Dict[str, Any] = {
            "car": 2, "amp": 16, "acu": 16, "psm": 2, "frc": 0,
            "nrg": [230, 230, 230, 0, 16, 16, 16, 3680, 3680, 3680, 0, 11040, 99, 99, 99, 0],
            "eto": 5000, "wh": 0, "cbl": 32, "err": 0, "fwv": "59.4",
            "pha": [False, False, False, True, True, True], "ama": 32, "sse": "990006",
        }
        self.reachable = True
        self.rejects: Dict[str, Any] = {}
        self.set_calls: List[tuple] = []

    def get(self, url: str, timeout: Optional[float] = None) -> types.SimpleNamespace:
        if not self.reachable:
            raise ConnectTimeout("charger unreachable", request=types.SimpleNamespace(url=url))
        parsed = urlparse(url)
        if parsed.path == "/api/status":
            answer = dict(self.status)
        else:
            answer = {}
            for key, value in parse_qsl(parsed.query):
                self.set_calls.append((key, int(value)))
                if key in self.rejects:
                    answer[key] = self.rejects[key]
                else:
                    self.status[key] = int(value)
                    answer[key] = True
        return types.SimpleNamespace(json=lambda: answer)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(timecheck, "create_timestamp", clock)
    return clock


@pytest.fixture
def charger() -> SimulatedCharger:
    return SimulatedCharger()


@pytest.fixture
def module(charger, clock, monkeypatch) -> cpm.ChargepointModule:
    monkeypatch.setattr(cpm, "time", types.SimpleNamespace(sleep=lambda seconds: None))
    config = GoE(id=5)
    config.configuration.ip_address = "192.0.2.5"
    module = cpm.ChargepointModule(config)
    module.session = charger
    stored = []
    module.store = types.SimpleNamespace(set=stored.append, stored=stored)
    return module


# --------------------------------------------------------- set_current

@pytest.mark.parametrize("current, expected", [
    pytest.param(0, [("frc", 1)], id="stop"),
    pytest.param(6, [("amp", 6), ("frc", 0)], id="minimum"),
    pytest.param(13.9, [("amp", 13), ("frc", 0)], id="rounded down"),
    pytest.param(32, [("amp", 32), ("frc", 0)], id="maximum"),
    pytest.param(40, [("amp", 32), ("frc", 0)], id="limited to 32 A"),
    pytest.param(-5, [("frc", 1)], id="negative is stop"),
])
def test_set_current(module, charger, current, expected):
    module.set_current(current)
    assert charger.set_calls == expected


def test_set_current_stops_after_error_timeout(module, charger, clock):
    charger.reachable = False
    module.set_current(16)
    charger.reachable = True
    clock.now += 61
    module.set_current(16)
    assert charger.set_calls == [("frc", 1)]


# ------------------------------------------------- outage and recovery

@pytest.mark.parametrize("period", [5, 7, 10, 10.5, 20, 60])
def test_outage_never_keeps_measured_values(module, charger, clock, period):
    """The core calculates with the last stored values. Whatever the cycle
    period, every cycle later than 60 s after the first error has to store
    zero current. Until v1.0.2 this happened only between 60 s and 70 s;
    cycle periods that skip this window kept the measured values."""
    module.get_values()
    assert module.store.stored[-1].currents == [16, 16, 16]
    charger.reachable = False
    begin = clock.now + period
    for _ in range(30):
        clock.now += period
        module.store.stored.clear()
        module.get_values()
        if clock.now - begin > 60:
            assert len(module.store.stored) == 1
            state = module.store.stored[0]
            assert state.currents == [0, 0, 0]
            assert state.power == 0
            assert state.charge_state is False
            assert state.evse_current == 0.0
            assert state.plug_state is None
            assert state.imported is None
            assert state.exported is None
        else:
            assert module.store.stored == []
    assert module.fault_state.fault_state == FaultStateLevel.ERROR


def test_recovery_after_outage(module, charger, clock):
    charger.reachable = False
    module.get_values()
    clock.now += 100
    module.get_values()
    charger.reachable = True
    clock.now += 10
    module.get_values()
    assert module.store.stored[-1].currents == [16, 16, 16]
    assert module.client_error_context.error_timestamp is None
    assert module.fault_state.fault_state == FaultStateLevel.NO_ERROR


# ------------------------------------------------------- switch_phases

@pytest.mark.parametrize("phases, psm", [(1, 1), (3, 2)])
def test_switch_phases_leaves_charging_stopped(module, charger, phases, psm):
    module.switch_phases(phases)
    assert charger.set_calls == [("frc", 1), ("psm", psm)]
    assert charger.status["frc"] == cpm.FRC_OFF


def test_set_current_releases_after_phase_switch(module, charger):
    module.switch_phases(1)
    charger.set_calls.clear()
    module.set_current(8)
    assert charger.set_calls == [("amp", 8), ("frc", 0)]


# -------------------------------------------------------- interrupt_cp

def interrupt_with(module, charger, monkeypatch, during=None) -> List[tuple]:
    """Runs interrupt_cp and calls during() while it sleeps. Returns the
    set calls that were made during the interruption."""
    calls = []

    def sleep(seconds):
        assert seconds == 4
        assert charger.status["frc"] == cpm.FRC_OFF
        before = len(charger.set_calls)
        if during is not None:
            during()
        calls.extend(charger.set_calls[before:])

    monkeypatch.setattr(cpm, "time", types.SimpleNamespace(sleep=sleep))
    module.interrupt_cp(4)
    return calls


def test_interruption_is_not_cancelled_by_set_current(module, charger, monkeypatch):
    """process.py starts interrupt_cp and set_current in the same cycle."""
    calls = interrupt_with(module, charger, monkeypatch, lambda: module.set_current(6))
    assert calls == [("amp", 6)]
    assert charger.set_calls[-1] == ("frc", 0)


def test_interruption_is_not_cancelled_by_a_later_copy(module, charger, monkeypatch):
    """The core replaces the module by a deepcopy several times per cycle
    while the interruption thread keeps the old one."""
    copied = copy.deepcopy(module)
    copied.session = charger
    calls = interrupt_with(module, charger, monkeypatch, lambda: copied.set_current(6))
    assert calls == [("amp", 6)]
    assert charger.status["frc"] == cpm.FRC_NEUTRAL


def test_interruption_does_not_release_if_core_wants_no_current(module, charger, monkeypatch):
    module.set_current(6)
    interrupt_with(module, charger, monkeypatch, lambda: module.set_current(0))
    assert charger.status["frc"] == cpm.FRC_OFF


def test_set_current_releases_again_after_interruption(module, charger, monkeypatch):
    interrupt_with(module, charger, monkeypatch)
    assert charger.status["frc"] == cpm.FRC_OFF
    module.set_current(6)
    assert charger.status["frc"] == cpm.FRC_NEUTRAL


def test_failed_interruption_does_not_block_set_current(module, charger):
    charger.reachable = False
    module.interrupt_cp(4)
    charger.reachable = True
    module.set_current(6)
    assert charger.set_calls == [("amp", 6), ("frc", 0)]


def test_module_with_real_store_and_session_can_be_deepcopied(clock):
    """With a TypeError in deepcopy, control/data.py silently falls back to
    using the module by reference."""
    module = cpm.ChargepointModule(GoE(id=5))
    copied = copy.deepcopy(module)
    assert copied is not module
    assert copied.shared is module.shared


# ------------------------------------------------- rejected set values

@pytest.mark.parametrize("answer", ["value out of range", False])
def test_rejected_value_is_reported(module, charger, answer):
    charger.rejects["amp"] = answer
    module.set_current(16)
    module.get_values()
    assert module.fault_state.fault_state == FaultStateLevel.WARNING
    assert "amp=16" in module.fault_state.fault_str
    # a rejection is no communication error
    assert module.client_error_context.error_timestamp is None
    assert module.store.stored[-1].power == 11040

    charger.rejects.clear()
    module.set_current(16)
    module.get_values()
    assert module.fault_state.fault_state == FaultStateLevel.NO_ERROR


def test_rejected_amp_never_releases(module, charger):
    """The charger still holds the previous, higher current."""
    charger.rejects["amp"] = "value out of range"
    module.set_current(6)
    assert charger.set_calls == [("amp", 6), ("frc", 1)]


def test_interruption_does_not_release_if_amp_was_not_accepted(module, charger, monkeypatch):
    module.set_current(16)

    def amp_times_out():
        charger.reachable = False
        module.set_current(6)
        charger.reachable = True
    interrupt_with(module, charger, monkeypatch, amp_times_out)
    assert charger.status["amp"] == 16
    assert charger.status["frc"] == cpm.FRC_OFF


def test_rejection_is_not_shown_after_it_became_irrelevant(module, charger):
    charger.rejects["amp"] = "value out of range"
    module.set_current(16)
    module.set_current(0)
    module.get_values()
    assert module.fault_state.fault_state == FaultStateLevel.NO_ERROR

    charger.rejects["psm"] = "not possible"
    module.switch_phases(1)
    module.get_values()
    assert "psm=1" in module.fault_state.fault_str
    charger.status["car"] = 1
    module.get_values()
    assert module.fault_state.fault_state == FaultStateLevel.NO_ERROR


def test_empty_answer_is_no_rejection(module, charger):
    """The read filter of the test instance answers /api/set with {}."""
    module._api_get = lambda path: {}
    module.set_current(16)
    assert module.shared.rejected == {}


# ---------------------------------------------------- car, err and eto

@pytest.mark.parametrize("car, plug_state, charge_state, warning", [
    (1, False, False, False),
    (2, True, True, False),
    (3, True, False, False),
    (4, True, False, False),
    (None, None, False, True),
    (0, None, False, True),
    (5, None, False, True),
])
def test_car_states(module, charger, car, plug_state, charge_state, warning):
    charger.status["car"] = car
    module.get_values()
    state = module.store.stored[-1]
    assert state.plug_state is plug_state
    assert state.charge_state is charge_state
    level = FaultStateLevel.WARNING if warning else FaultStateLevel.NO_ERROR
    assert module.fault_state.fault_state == level


@pytest.mark.parametrize("err, text", [
    (10, "10 (ContactorMiss)"),
    (99, "99 (unbekannt)"),
    (None, "internen Fehler (err)"),
])
def test_err_is_reported(module, charger, err, text):
    charger.status["err"] = err
    module.get_values()
    assert module.fault_state.fault_state == FaultStateLevel.WARNING
    assert text in module.fault_state.fault_str


def test_meter_reading(module, charger):
    module.get_values()
    assert module.store.stored[-1].imported == 5000.0
    charger.status["eto"] = 0
    module.get_values()
    assert module.store.stored[-1].imported == 0.0
    charger.status["eto"] = None
    module.get_values()
    assert module.store.stored[-1].imported is None
    del charger.status["eto"]
    module.get_values()
    assert module.store.stored[-1].imported is None
