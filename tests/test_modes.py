"""Regole delle modalita': confronto con le 96 combinazioni provate sul QV 35A."""
import itertools
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import server.robot as r

FANS = [101, 102, 103, 104, 108, 105]
WATERS = [200, 201, 202, 203]
ROUTES = [300, 301, 303, 304]


def accepted_on_robot(fan, water, route):
    """Esito misurato sul robot reale."""
    if water == 200:
        return route in (300, 304) and fan != 105
    if route in (301, 303):
        return fan == 105
    return fan != 108


def main():
    count = 0
    for fan, water, route in itertools.product(FANS, WATERS, ROUTES):
        modes = {"fan": fan, "water": water, "route": route}
        assert (r.modes_conflict(modes) is None) == accepted_on_robot(fan, water, route), modes
        count += accepted_on_robot(fan, water, route)
    assert count == 46, count

    # Qualunque scelta singola, partendo da qualunque stato valido, deve dare una combinazione accettata
    valid = [dict(fan=f, water=w, route=o) for f, w, o in itertools.product(FANS, WATERS, ROUTES) if accepted_on_robot(f, w, o)]
    options = {"fan": FANS, "water": WATERS, "route": ROUTES}
    for state, kind in itertools.product(valid, options):
        for code in options[kind]:
            result = r.merge_modes(state, {kind: code})
            assert accepted_on_robot(result["fan"], result["water"], result["route"]), (state, kind, code, result)
            assert result[kind] == code, (state, kind, code, result)

    # Uscita dall'Automatico verso ogni valore
    smart = dict(r.MODE_SMART)
    for kind, values in options.items():
        for code in values:
            result = r.merge_modes(smart, {kind: code})
            assert accepted_on_robot(result["fan"], result["water"], result["route"]), (kind, code, result)
            assert result[kind] == code
    assert r.merge_modes(smart, {"route": 303}) == {"fan": 105, "water": 203, "route": 303}
    print("TUTTO OK")


main()
