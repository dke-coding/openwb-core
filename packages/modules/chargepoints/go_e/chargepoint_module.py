"""
openWB software2 Chargepoint Module: go-eCharger (HOMEfix/Gemini, API v2)

Implements the AbstractChargepoint interface for go-e Charger using the local
HTTP API v2 (firmware 050.x+). Supports HOMEfix and Gemini hardware v3+.

Prerequisites on the go-e charger:
- Settings -> Internet -> Advanced Settings -> "Local HTTP API v2" ON
- Static IP recommended (DHCP reservation)

Reference: https://github.com/goecharger/go-eCharger-API-v2
License: GPLv3 (same as openWB software2)

Changelog (dke fork):
- 2026-12-22 v1.0.3 (code review 2026-12-21):
  * FIX stale values after an outage: once ErrorTimerContext lets the
    exception through (timeout + 10 s), get_values left the block
    before store.set, and the core kept calculating with the last
    measured values. Now the error state is stored in every cycle in
    which the charger has been unreachable for longer than the timeout.
  * FIX switch_phases no longer releases charging by itself. The charger
    stays at frc=1 until the core sends the next current with
    set_current; before, it resumed with the previous amp value.
  * FIX interrupt_cp is no longer cancelled by the set_current call of
    the same control cycle. The release afterwards happens only if the
    core still wants current.
  * FIX car null/0/5 (internal error/error) is no longer reported as
    "plugged in": plug_state None keeps the last known value.
  * FIX missing or null `eto` gives imported None (last meter reading is
    kept) instead of 0.
  * ADD warnings in fault_state for `car` errors, `err` and for values
    the charger rejected in /api/set. If it rejects `amp`, charging is
    stopped, because it would continue with the previous current.
- 2026-08-05 M1 v1.0.2:
  * FIX: `exported` added to parse_status output. Required positional
    arg of ChargepointState in core 2.2.1 (82510a223) -- the HEAD of
    Release has a default, the installed commit does not. Lesson:
    verify API contracts against the INSTALLED commit, not branch HEAD.
  * HARDEN: get_values pre-initializes chargepoint_state and guards
    store.set, so a swallowed parse error can no longer cascade into
    a NameError.
- 2026-08-04 M1/Gate 0:
  * FIX power scaling: nrg[11] is Watt in API v2 (was multiplied by 10,
    a leftover from API v1 where nrg[11] is 0.01 kW). Verified against
    go-e apikeys doc, evcc StatusResponse2 and live per-phase sums.
  * ADD evse_current from `acu` ("Mit wie vielen Ampere darf das Auto
    derzeit laden?"). Core 2.2.x requires this value in
    control/ev/ev.py:_check_phase_switch_conditions when
    auto_phase_switch is enabled; None crashes every control cycle
    with TypeError. Mapped like openwb_pro maps `offered_current`.
  * USE measured per-phase powers nrg[7..9] instead of letting the
    core derive P = U * I (measured values are consistent with
    nrg[11], derived ones are not).
"""

import threading
import time
from typing import Any, Dict, List, Optional

from helpermodules.utils.error_handling import CP_ERROR, ErrorTimerContext
from modules.chargepoints.go_e.config import GoE
from modules.common.abstract_chargepoint import AbstractChargepoint
from modules.common.abstract_device import DeviceDescriptor
from modules.common.component_context import SingleComponentUpdateContext
from modules.common.fault_state import ComponentInfo, FaultState
from modules.common.store import get_chargepoint_value_store
from modules.common.component_state import ChargepointState
from modules.common import req


# go-e API constants
CAR_STATE_READY = 1       # Charger ready, no vehicle connected
CAR_STATE_CHARGING = 2    # Vehicle charging
CAR_STATE_WAIT_CAR = 3    # Waiting for vehicle (plug connected, not charging)
CAR_STATE_COMPLETE = 4    # Charging complete, vehicle still connected
CAR_STATE_ERROR = 5       # Error state

PSM_1P = 1                # Phase switch mode: 1-phase
PSM_3P = 2                # Phase switch mode: 3-phase

FRC_NEUTRAL = 0           # Force state: neutral (charger decides)
FRC_OFF = 1               # Force state: do not charge
FRC_ON = 2                # Force state: force charging

# Names of the `err` values, go-eCharger-API-v2 apikeys-en.md
ERR_NAMES = {
    1: "FiAc", 2: "FiDc", 3: "Phase", 4: "Overvolt", 5: "Overamp", 6: "Diode",
    7: "PpInvalid", 8: "GndInvalid", 9: "ContactorStuck", 10: "ContactorMiss",
    11: "FiUnknown", 12: "Unknown", 13: "Overtemp", 14: "NoComm",
    15: "StatusLockStuckOpen", 16: "StatusLockStuckLocked",
}

# Status keys requested from the charger. M1: added "acu".
STATUS_FILTER = "car,amp,acu,psm,frc,nrg,eto,wh,cbl,err,fwv,pha,ama,sse"


def parse_status(resp: Dict[str, Any], old_phases_in_use: int) -> Dict[str, Any]:
    """Pure parser for a go-e API v2 status response.

    Extracted from get_values() so the unit conversions can be pinned
    by unit tests without an openWB runtime. Returns the kwargs for
    ChargepointState plus the phases_in_use bookkeeping value.

    API v2 units (verified 2026-08-04 against
    go-eCharger-API-v2/API_KEYS_FIRMWARE/apikeys-de.md, evcc
    charger/go-e/types2.go and live per-phase measurements):
      nrg[0..2]  U L1..L3 in V
      nrg[4..6]  I L1..L3 in A
      nrg[7..9]  P L1..L3 in W
      nrg[11]    P total  in W          <-- NOT 0.01 kW (that is v1)
      eto        total energy in Wh
      acu        allowed charging current in A (None if unknown)
    """
    car = int(resp.get("car") or 0)
    # car null/0 (internal error) and 5 (error) say nothing about the plug.
    # The store does not publish plug_state None, so the last value stays.
    plug_state: Optional[bool]
    if car == CAR_STATE_READY:
        plug_state = False
    elif car in (CAR_STATE_CHARGING, CAR_STATE_WAIT_CAR, CAR_STATE_COMPLETE):
        plug_state = True
    else:
        plug_state = None
    charge_state = car == CAR_STATE_CHARGING

    nrg = resp.get("nrg") or [0] * 16
    if len(nrg) < 16:
        nrg = list(nrg) + [0] * (16 - len(nrg))

    voltages = [float(nrg[0]), float(nrg[1]), float(nrg[2])]
    currents = [float(nrg[4]), float(nrg[5]), float(nrg[6])]
    # M1 fix: nrg[11] is already Watt in API v2. The former
    # "* 10.0" produced 107 kW instead of 10.7 kW and poisoned
    # load management (raw_power_left).
    power = float(nrg[11])
    # M1 fix: use measured per-phase powers; they are consistent
    # with nrg[11], while U*I derived values are not.
    powers = [float(nrg[7]), float(nrg[8]), float(nrg[9])]

    # None is not published by the store, so the last meter reading stays.
    # A 0 here would look like a meter reset to the charge log.
    eto = resp.get("eto")
    imported = float(eto) if eto is not None else None
    # Required positional arg in core 2.2.1 (82510a223); a wallbox
    # never feeds back, so exported is constant 0.
    exported = 0.0

    # M1 fix: evse_current from `acu` (allowed charging current).
    # Core 2.2.x compares this against min/max current ranges in
    # auto phase switching; it must never be None while a vehicle
    # is charging. acu is None when the charger cannot tell (e.g.
    # no vehicle) -> map to 0.0, matching the internal chargepoint
    # which reports evse_current=0 when idle.
    acu = resp.get("acu")
    evse_current = float(acu) if acu is not None else 0.0

    pha = resp.get("pha", 0)
    if isinstance(pha, list) and len(pha) >= 3:
        phases_in_use = sum(1 for p in pha[:3] if p)
    else:
        pha_after = int(pha) & 0b00000111
        phases_in_use = bin(pha_after).count("1")

    if phases_in_use == 0:
        phases_in_use = old_phases_in_use

    ama = resp.get("ama")
    cbl = resp.get("cbl")
    max_evse_current = ama if ama else (cbl if cbl else 32)

    serial = resp.get("sse") or resp.get("fwv", "unknown")

    return {
        "power": power,
        "powers": powers,
        "currents": currents,
        "voltages": voltages,
        "imported": imported,
        "exported": exported,
        "plug_state": plug_state,
        "charge_state": charge_state,
        "phases_in_use": phases_in_use,
        "evse_current": evse_current,
        "max_evse_current": int(max_evse_current),
        "serial_number": serial,
    }


def charger_warnings(resp: Dict[str, Any]) -> List[str]:
    """Errors reported by the charger itself, as text for the user."""
    warnings = []
    car = int(resp.get("car") or 0)
    if car == 0:
        warnings.append("go-e meldet einen internen Fehler (car).")
    elif car == CAR_STATE_ERROR:
        warnings.append("go-e ist im Fehlerzustand (car=5).")
    err = resp.get("err", 0)
    if err is None:
        warnings.append("go-e meldet einen internen Fehler (err).")
    elif err:
        warnings.append(f"go-e meldet Fehler {err} ({ERR_NAMES.get(err, 'unbekannt')}).")
    return warnings


class SharedState:
    """State that has to survive the control cycle.

    The core works on a deepcopy of the chargepoint and creates a new one
    several times per cycle (control/data.py), so attributes set on a copy
    are lost. interrupt_cp runs in a thread that can outlive its copy.
    All copies therefore share this object. The lock also requires it: a
    lock cannot be deep-copied, and the core would silently fall back to
    using the module by reference.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cp_interrupted = False
        self.release_allowed = False
        self.rejected: Dict[str, str] = {}

    def __deepcopy__(self, memo) -> "SharedState":
        return self


class ChargepointModule(AbstractChargepoint):
    def __init__(self, config: GoE) -> None:
        self.config = config
        self.store = get_chargepoint_value_store(self.config.id)
        self.fault_state = FaultState(ComponentInfo(
            self.config.id, "Ladepunkt", "chargepoint"))
        self.client_error_context = ErrorTimerContext(
            f"openWB/set/chargepoint/{self.config.id}/get/error_timestamp",
            CP_ERROR, hide_exception=True)
        self.session = req.get_http_session()
        self.old_phases_in_use = 3
        self.shared = SharedState()

    # -------- HTTP helpers --------

    def _api_url(self, path: str) -> str:
        ip = self.config.configuration.ip_address
        return f"http://{ip}/api/{path}"

    def _api_get(self, path: str) -> dict:
        timeout = self.config.configuration.timeout
        return self.session.get(self._api_url(path), timeout=timeout).json()

    def _api_set(self, key: str, value: int) -> bool:
        """Set one key. The charger answers {"key": true} or {"key": "<reason>"}.
        Returns False if the charger rejected the value.

        A rejection is only recorded and shown by get_values. It is no
        communication error and must not start the error timer. A missing
        key is not treated as a rejection.
        """
        resp = self._api_get(f"set?{key}={value}")
        answer = resp.get(key) if isinstance(resp, dict) else None
        if answer is False or isinstance(answer, str):
            self.shared.rejected[key] = f"go-e hat {key}={value} abgelehnt: {answer}"
            return False
        self.shared.rejected.pop(key, None)
        return True

    # -------- AbstractChargepoint interface --------

    def set_current(self, current: float) -> None:
        """Set target charging current in A (typ. 0 or 6..32)."""
        if self.client_error_context.error_counter_exceeded():
            current = 0
        with SingleComponentUpdateContext(self.fault_state, update_always=False):
            with self.client_error_context:
                amp = max(0, min(32, int(current)))
                with self.shared.lock:
                    # Until the charger has accepted amp it still holds the
                    # previous, possibly higher value: never release then.
                    self.shared.release_allowed = False
                    if amp == 0:
                        self.shared.rejected.pop("amp", None)
                        self._api_set("frc", FRC_OFF)
                    elif not self._api_set("amp", amp):
                        self._api_set("frc", FRC_OFF)
                    else:
                        self.shared.release_allowed = True
                        # interrupt_cp releases the charger itself
                        if not self.shared.cp_interrupted:
                            self._api_set("frc", FRC_NEUTRAL)

    def get_values(self) -> None:
        with SingleComponentUpdateContext(self.fault_state):
            try:
                chargepoint_state = self._request_values()
            except Exception:
                # ErrorTimerContext hides exceptions until timeout + 10 s
                self.store.set(self._error_state())
                raise
            if chargepoint_state is not None:
                self.store.set(chargepoint_state)
            elif self.client_error_context.error_counter_exceeded():
                self.store.set(self._error_state())

    def _request_values(self) -> Optional[ChargepointState]:
        """Returns None if client_error_context hides an exception."""
        with self.client_error_context:
            resp = self._api_get(f"status?filter={STATUS_FILTER}")

            parsed = parse_status(resp, self.old_phases_in_use)
            chargepoint_state = ChargepointState(**parsed)
            self.old_phases_in_use = parsed["phases_in_use"]
            if parsed["plug_state"] is False:
                # psm is sent only at a phase switch, so a rejection would
                # otherwise be shown long after the charging session
                self.shared.rejected.clear()
            warnings = charger_warnings(resp) + list(self.shared.rejected.values())
            if warnings:
                self.fault_state.warning(" ".join(warnings))

            self.client_error_context.reset_error_counter()
            return chargepoint_state
        return None

    def _error_state(self) -> ChargepointState:
        """No current and no power; plug state and meter reading are kept."""
        return ChargepointState(
            plug_state=None, charge_state=False,
            imported=None, exported=None,
            currents=[0]*3, phases_in_use=self.old_phases_in_use,
            power=0, evse_current=0.0)

    def switch_phases(self, phases_to_use: int) -> None:
        """Leaves charging stopped; the next set_current releases it."""
        with SingleComponentUpdateContext(self.fault_state, update_always=False):
            with self.client_error_context:
                psm = PSM_1P if phases_to_use == 1 else PSM_3P
                self._api_set("frc", FRC_OFF)
                time.sleep(1)
                self._api_set("psm", psm)
                # The core waits for this thread before it sends a current
                time.sleep(2)

    def interrupt_cp(self, duration: int) -> None:
        with SingleComponentUpdateContext(self.fault_state, update_always=False):
            with self.client_error_context:
                with self.shared.lock:
                    self._api_set("frc", FRC_OFF)
                    self.shared.cp_interrupted = True
                time.sleep(duration)
                with self.shared.lock:
                    self.shared.cp_interrupted = False
                    if self.shared.release_allowed:
                        self._api_set("frc", FRC_NEUTRAL)

    def clear_rfid(self) -> None:
        """No-op: go-e manages RFID tags internally via its own UI."""
        pass


chargepoint_descriptor = DeviceDescriptor(configuration_factory=GoE)
