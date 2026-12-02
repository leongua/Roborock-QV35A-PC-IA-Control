import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import server.stats as st

now = 1_000_000
boxes = {1: (10000, 10000, 12000, 12000), 2: (20000, 20000, 21000, 21000), 3: (30000, 30000, 31000, 31000)}


def sweep(x0, y0, x1, y1):
    pts = []
    y = y0
    forward = True
    while y <= y1:
        row = [[x, y] for x in range(x0, x1 + 1, 200)]
        pts += row if forward else row[::-1]
        forward = not forward
        y += 200
    return json.dumps([pts])


across = json.dumps([[[20000, 20500], [21000, 20500]]])
paths = [
    (now - 86400 * 2, sweep(10000, 10000, 12000, 12000)),
    (now - 86400 * 10, sweep(10000, 10000, 12000, 12000)),
    (now - 86400 * 1, across),
]
out = st.build_neglected(paths, boxes, {1: "Soggiorno"}, 7, now)
rooms = {r["id"]: r for r in out["rooms"]}
assert rooms[1]["days_since"] == 2.0 and not rooms[1]["neglected"], rooms[1]
assert rooms[3]["days_since"] is None and rooms[3]["name"] == "Stanza 3"
assert 3 in out["ids"] and 1 not in out["ids"]
print("attraversamento stanza 2:", rooms[2]["days_since"])
assert 1 in st.build_neglected(paths, boxes, {}, 1, now)["ids"]
assert st.build_neglected([], {}, {}, 7, now) == {"days": 7, "rooms": [], "ids": []}
print("TUTTO OK")
