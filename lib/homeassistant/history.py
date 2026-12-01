"""Home Assistant's recorded states ([(when, value)], oldest first, as client.states_of reads them) told as ecobot-mcp's stretches of time,
for either device: `rollup` cuts them into buckets on the clock (a value, the lowest and the highest of each), `ranges_of` into the
5-minute stretches centred on each mark that the bands of ecobot-mcp's 5-minute readings are kept for.

A value holds until the next; a None is no value (the sensor was unavailable, or its device had stopped reporting: client.cut), so a
time without one has no bucket and no range, rather than the value before it carried through.
"""

from bisect import bisect_left, bisect_right


def rollup(states: list[tuple[float, float | None]], mode: str, start: float, end: float, width: int,
           until: float) -> dict[int, tuple[float, float, float]]:
    """{bucket start: (value, lowest, highest)} for each bucket of `width` seconds from the one holding `start` to the one holding `end`,
    told from `states` ([(when, value)], oldest first; a value holds until the next, and a None is no value: the sensor was unavailable,
    or had stopped reporting). A bucket the reading had no value in at all is left out, one it had a value in for only part of is told
    from that part, and one still going at `until` (now) is told only as far as it has gone. The value is the mean over the time
    ("mean"), the highest ("max") or the last ("last")."""
    out: dict[int, tuple[float, float, float]] = {}
    times = [t for t, _ in states]
    for b in range(int(start // width) * width, int(end // width) * width + 1, width):
        b_end = min(b + width, until)
        if b_end <= b:
            break
        i = bisect_right(times, b) - 1                      # the state held as the bucket began
        value = states[i][1] if i >= 0 else None
        at, area, covered = b, 0.0, 0.0
        low = high = last = value
        j = i + 1
        while j < len(states) and times[j] < b_end:
            t, v = states[j]
            if value is not None:
                area, covered = area + value * (t - at), covered + (t - at)
            at, value = t, v
            if v is not None:
                low, high, last = (v if low is None else min(low, v)), (v if high is None else max(high, v)), v
            j += 1
        if low is None:
            continue
        if value is not None and b_end > at:
            area, covered = area + value * (b_end - at), covered + (b_end - at)
        told = (area / covered if covered else last) if mode == "mean" else high if mode == "max" else last
        out[b] = (told, low, high)
    return out


def ranges_of(states: list[tuple[float, float | None]], start: float, end: float, width: int) -> dict[int, tuple[int, float, float]]:
    """{mark: (readings, lowest, highest)} for each mark (a multiple of `width`) whose `width` seconds centred on it fall within
    [start, end] and in which the sensor had a value: the states changed to in that time, and the one it held as it began (a None is no
    value: the sensor was unavailable, and nothing is carried across it). Fewer than two readings count as two."""
    half = width // 2
    times = [t for t, _ in states]
    out = {}
    for mark in range(int(start // width + 1) * width, int(end // width) * width + 1, width):
        lo_t, hi_t = mark - half, mark + half
        if hi_t > end:
            break
        before = bisect_left(times, lo_t)
        inside = [v for _, v in states[before:bisect_left(times, hi_t)] if v is not None]
        if before and states[before - 1][1] is not None:   # what it held as the stretch began (None: it had no value)
            inside.append(states[before - 1][1])
        if inside:
            out[mark] = (max(2, len(inside)), min(inside), max(inside))
    return out


__all__ = ["ranges_of", "rollup"]
