"""Interruttori confermati dal QV 35A e copia della mappa: robot simulato."""
import asyncio
import pathlib
import sys
from types import SimpleNamespace as NS

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from roborock.exceptions import RoborockUnsupportedFeature

import server.control as ctl
from server.robot import STATUS_SWITCHES, Robot, _first_value


class FakeRobot(Robot):
    def __init__(self):
        self._lock = asyncio.Lock()
        self._rc_seq = 0
        self.sent = []
        self.state = {"carpet": {"enable": 0, "current_high": 500}}
        self._device = NS(is_connected=True, is_local_connected=True)
        outer = self

        async def send(command, params=None):
            outer.sent.append((command, params))
            if command == "get_carpet_mode":
                return [dict(outer.state["carpet"])]
            if command == "get_handle_leak_water_status":
                raise RoborockUnsupportedFeature("no")
            return ["ok"]

        self._device.v1_properties = NS(command=NS(send=send), child_lock=None, led_status=None, flow_led_status=None, mop_dryer=None)

    async def status(self):
        return {"current_map": 3}


async def main():
    robot = FakeRobot()
    for name, (_, setter) in STATUS_SWITCHES.items():
        robot.sent.clear()
        await robot.set_setting(name, True)
        assert robot.sent == [(setter, {"status": 1})], robot.sent
        assert ctl.validate_setting(name, True, {}) is True
    print("interruttori ok")

    robot.sent.clear()
    await robot.set_setting("carpet_boost", True)
    assert robot.sent[0][0] == "get_carpet_mode"
    assert robot.sent[1][1] == [{"enable": 1, "current_high": 500}], "mantiene gli altri valori"
    print("tappeti ok")

    # Ordine delle stanze, angoli, comandi nuovi
    robot.sent.clear()
    await robot.set_setting("clean_sequence", [8, 1, 7])
    await robot.set_setting("corner", True)
    await robot.skip_area()
    await robot.wash_then_charge()
    assert robot.sent == [("set_clean_sequence", [8, 1, 7]), ("set_corner_clean_mode", {"status": 1}), ("app_skip_current_cleaning_area", None), ("start_wash_then_charge", None)], robot.sent
    assert ctl.validate_setting("clean_sequence", [8, 1], {"rooms": {1, 8}}) == [8, 1]
    for bad in ([8, 8], [9], [], "8", [True]):
        try:
            ctl.validate_setting("clean_sequence", bad, {"rooms": {1, 8}})
        except ctl.ValidationError:
            continue
        raise SystemExit(f"doveva rifiutare {bad}")
    print("ordine e comandi ok")

    # Stima e copia della mappa lette dalle risposte vere del QV 35A
    real = {
        "app_get_clean_estimate_info": {"clean_estimate": {"percent": 40, "remaining_area": 840000, "remaining_time": 60}},
        "get_multi_maps_list": [{"map_info": [{"mapFlag": 0, "bak_maps": [{"mapFlag": 4, "add_time": 1774693794}]}]}],
    }

    async def read(command):
        return real.get(command)

    robot._read_raw = read
    assert await robot.estimate() == {"percent": 40, "remaining_min": 1, "remaining_m2": 0.8}
    assert await robot.map_backup_time() == 1774693794
    real.clear()
    assert await robot.estimate() is None and await robot.map_backup_time() is None
    del robot._read_raw
    print("stima e copia ok")

    assert await robot._read_raw("get_handle_leak_water_status") is None
    robot.sent.clear()
    await robot.backup_map()
    assert robot.sent == [("manual_bak_map", {"map_flag": 3})], robot.sent
    assert _first_value([{"a": 1}], "a") == 1 and _first_value({"a": 2}, "a") == 2 and _first_value(None, "a") is None
    print("TUTTO OK")


asyncio.run(main())
