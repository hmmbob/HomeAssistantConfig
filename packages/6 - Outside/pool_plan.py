"""Plan winter circulation in local 15:00 windows. All intervals are [start, end)."""

import base64
import json
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

LOCAL = ZoneInfo("Europe/Amsterdam")
Q = 900


def limit(temp):
    """Longest idle time in quarters during uninterrupted frost."""
    if temp <= -4:
        return 8
    if temp <= -2.5:
        return 12
    if temp < -1:
        return 16
    return 0


def optimize(costs, limits, target, idle):
    """Keep the best path for each (credited quarters, idle quarters) pair.

    Idle -2 is warm/off, -1 is the first quarter of an unfinished run,
    0 is running with the minimum duration met. Once the target is met,
    extra quarters can only be justified by a frost constraint.
    Rank by duration, then total price, then start times.
    """
    paths = {(0, idle or -2): (0, 0, ())}
    for i, (price, cap) in enumerate(zip(costs, limits, strict=True)):
        following = {}

        def keep(gap, candidate):
            key = (min(candidate[0], target), gap)
            if key not in following or candidate < following[key]:
                following[key] = candidate

        for (_, gap), path in paths.items():
            used, cost, slots = path
            # Warm time never counts towards the next frost pause.
            if gap != -1 and (not cap or gap < cap):
                keep(max(0, gap) + 1 if cap else -2, path)
            # A stopped pump must complete two consecutive quarters.
            running = gap in (-1, 0)
            keep(0 if running else -1, (used + 1, cost + price, slots + (i,)))
        paths = following

    # A new run may not be cut short at the window boundary.
    return min(path for (credit, gap), path in paths.items()
               if credit == target and gap != -1)[2]


def plan(data):
    now, start, end = data["now"], data["start"], data["end"]
    # Allow for sensor and relay latency at a quarter boundary. An already
    # started block belongs to HA's restorable timer and stays committed.
    locked = max(now, data["locked"])
    first = min(end, (locked + Q - 1 - 90) // Q * Q)
    n = (end - first) // Q
    done = data["hours"]
    if now - start < 90:
        done = 0  # history_stats can still show the previous window
    committed = max(0, locked - now)
    remaining = max(0, 120 - round((done or 0) * 60 + committed / 60))
    if done is None:
        remaining = 0  # wait for recorder, still enforce frost
    # Recorder can lag by a minute. Do not schedule another block for that.
    if remaining % 15 == 1:
        remaining -= 1
    target = min(n, (remaining + 14) // 15)
    prices = {int(datetime.fromisoformat(p["time"]).timestamp()): round(p["price"] * 10**7)
              for p in data["prices"] if isinstance(p.get("price"), (float, int))}
    weather = {int(t): temp for t, temp in data["forecast"]}
    observed = data["temperature"]
    cold = data["since"]
    stopped = max(data["stopped"], data["locked"])
    idle = max(0, (first - max(cold, stopped) + Q - 1) // Q) if cold else 0
    slots = list(range(first, end, Q))
    limits = []
    for t in slots:
        temp = weather.get(t // 3600 * 3600, observed)
        # Local readings refine this clock hour. Carrying the current
        # forecast across the next hour would postpone a predicted thaw.
        if t // 3600 == now // 3600:
            temp = min(temp, observed)
        limits.append(limit(temp))

    # Unpublished prices: defer unknown quarters until they are needed.
    missing = max(prices.values(), default=0) + 10**7
    costs = [prices.get(t, missing + n - i) for i, t in enumerate(slots)]
    if not n or (n == 1 and not any(limits)):
        chosen = ()
    elif n == 1:
        # A required frost round can straddle 15:00. HA counts its tail
        # against the new window and always runs the full 30 minutes.
        chosen = (0,) if idle >= limits[0] else ()
    else:
        chosen = optimize(costs, limits, target, idle)

    blocks = []
    for i in chosen:
        t = slots[i]
        if blocks and blocks[-1][1] == t:
            blocks[-1][1] += Q
        else:
            blocks.append([t, t + Q])

    if n == 1 and blocks:
        blocks[0][1] += Q

    # Top up an irregular manual run to the minute, preserving the minimum.
    if not any(limits):
        surplus = (len(chosen) * 15 - remaining) * 60
        for block in reversed(blocks):
            trim = min(surplus, block[1] - block[0] - 1800)
            if trim > 0:
                block[1] -= trim
                surplus -= trim

    def clock(timestamp):
        return datetime.fromtimestamp(timestamp, LOCAL).strftime("%H:%M")

    return dict(mode="vorst" if any(limits) else "prijs", gemaakt=now, einde=end,
                start=blocks[0][0] if blocks else 0, stop=blocks[0][1] if blocks else 0,
                tijdvakken=blocks,  # absolute timestamps for dashboard price and forecast lookups
                blokken=[f"{clock(a)} - {clock(b)}" for a, b in blocks],
                prijzen_volledig=all(t in prices for t in slots),
                verwachting_volledig=all(t // 3600 * 3600 in weather for t in slots),
                resterend_minuten=remaining if done is not None else None)


if __name__ == "__main__":
    print(json.dumps(plan(json.loads(base64.b64decode(sys.argv[1])))))
