"""A chart's line is broken where its readings stop (a sensor offline), not bridged by a straight line across the time it has none."""

from lib.charts import BIG, Axes, _draw_lines, runs
from lib.specs import Line


class Recording:
    """A canvas that keeps what is drawn on it."""

    def __init__(self):
        self.width, self.height, self.panels, self.current = 400, 300, 0, ()
        self.lines, self.polygons, self.dots = [], [], []

    def line(self, points, colour, width, **_):
        self.lines.append(points)

    def polygon(self, points, *_a, **_k):
        self.polygons.append(points)

    def dot(self, *a, **_k):
        self.dots.append(a)


def test_a_line_is_drawn_in_two_where_its_readings_stop_for_a_while():
    xs = [*range(0, 3600, 60), *range(3 * 3600, 4 * 3600, 60)]   # a minute's readings, then none for two hours, then again
    canvas = Recording()
    ax = Axes(canvas, [0, 0, 1, 1], 0, 4 * 3600)
    line = Line("VOC", xs, [100.0] * len(xs), low=[90.0] * len(xs), high=[110.0] * len(xs))
    _draw_lines(ax, [line], BIG)
    ax.draw()
    assert len(canvas.lines) == 2 and [len(p) for p in canvas.lines] == [60, 60]
    assert len(canvas.polygons) == 2                                                  # the band too
    assert canvas.lines[0][-1][0] < canvas.lines[1][0][0] - 0.4 * canvas.width        # nothing drawn across the hours between


def test_a_line_runs_on_through_uneven_readings_and_breaks_only_at_a_gap_of_several_of_its_spacings():
    assert runs([0, 60, 120, 180]) == [(0, 4)]
    assert runs([0, 60, 120, 180, 210, 300]) == [(0, 6)]                        # a little uneven: one line
    assert runs([0, 3600, 7200, 10800, 11100, 11400, 11700, 12000, 12300]) == [(0, 9)]   # hourly older readings, five-minutely newer: one line
    assert runs([0, 300, 600, 900, 4500, 4800, 5100]) == [(0, 4), (4, 7)]     # an hour with none: two
    assert runs([0, 300, 600, 900, 8100, 15300, 15600, 15900]) == [(0, 4), (4, 5), (5, 8)]   # one reading alone in a long outage: no bridge
    assert runs([0, 300, 600, 900, 8100, 8400, 15600, 15900, 16200]) == [(0, 4), (4, 6), (6, 9)]   # nor two
    assert runs([5]) == [(0, 1)]
