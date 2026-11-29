"""Proposed-schedule price and solar chart as inline SVG; no scripts."""
import math
from datetime import timedelta
from html import escape

from .load_model import _zone
from .review import _review_slots

_X0, _X1, _Y0, _Y1 = 58.0, 710.0, 18.0, 218.0
_VIEW = '0 0 728 255'
_EMPTY = (
    '<p class="chart-empty">Grid prices are unavailable for '
    'this draft.</p>'
)


def _series(rows, key, scale, *, nonnegative=False):
    values = []
    for row in rows:
        raw = row.get(key)
        if type(raw) not in (int, float) or (nonnegative and raw < 0):
            return None
        try:
            value = float(raw) * scale
        except OverflowError:
            return None
        if not math.isfinite(value):
            return None
        values.append(value)
    return values


def _step_path(values, x, y):
    commands = [f'M {x(0):.2f} {y(values[0]):.2f}']
    for index, value in enumerate(values):
        if index:
            commands.append(f'V {y(value):.2f}')
        commands.append(f'H {x(index + 1):.2f}')
    return ' '.join(commands)


def price_chart(report, timezone, *, show_windows):
    slots = _review_slots(report)
    rows = report['slots']
    prices = _series(rows, 'price_eur_per_kwh', 100)
    if prices is None:
        return _EMPTY
    solar = []
    missing = []
    for key, css, label in (
        ('pv_kwh', 'pv-forecast', 'Solar forecast'),
        ('pv_charge_dc_kwh', 'pv-stored', 'Solar stored in battery'),
    ):
        values = _series(rows, key, 1000, nonnegative=True)
        if values is not None:
            try:
                total = math.fsum(value / 1000 for value in values)
            except OverflowError:
                values = None
        if values is None:
            missing.append(f'{label} unavailable for this draft.')
        else:
            solar.append((css, label, values, total))
    count = len(prices)
    zone = _zone(timezone)

    def x(boundary):
        return _X0 + (_X1 - _X0) * boundary / count

    low = min(0.0, min(prices))
    high = max(0.0, max(prices))
    if low == high:
        low, high = -1.0, 1.0
    if not math.isfinite(high - low):
        return _EMPTY

    def y(price):
        return _Y1 - (_Y1 - _Y0) * ((price - low) / (high - low))

    boundaries = [
        slots[0][0] + timedelta(minutes=15 * index)
        for index in range(count)
    ]
    boundaries.append(slots[-1][1])
    local = [stamp.astimezone(zone) for stamp in boundaries]
    clock_change = (
        len({stamp.utcoffset() for stamp in local}) > 1
    )

    bands = []
    modes = set()
    if show_windows:
        index = 0
        while index < count:
            mode = slots[index][2]
            stop = index + 1
            while stop < count and slots[stop][2] == mode:
                stop += 1
            if mode in ('charge', 'hold'):
                modes.add(mode)
                first, last = local[index], local[stop]
                end_label = last.strftime('%H:%M')
                if (
                    end_label == '00:00'
                    and last.date() != first.date()
                ):
                    end_label = '24:00'
                bands.append(
                    f'<rect class="chart-band {mode}" '
                    f'x="{x(index):.2f}" y="{_Y0:.2f}" '
                    f'width="{x(stop) - x(index):.2f}" '
                    f'height="{_Y1 - _Y0:.2f}">'
                    f'<title>{mode.capitalize()} '
                    f'{first.strftime("%H:%M")}-{end_label}'
                    '</title></rect>'
                )
            index = stop

    grid = []
    for step in range(5):
        value = low + (high - low) * (step / 4)
        ty = y(value)
        grid.append(
            f'<line class="chart-grid" x1="{_X0:.2f}" '
            f'x2="{_X1:.2f}" y1="{ty:.2f}" y2="{ty:.2f}"/>'
            f'<text class="chart-tick" x="{_X0 - 6:.2f}" '
            f'y="{ty + 4:.2f}" text-anchor="end">'
            f'{escape(f"{value:.3g}")}</text>'
        )
    zero = ''
    if low < 0 < high:
        zy = y(0.0)
        zero = (
            f'<line class="chart-zero" x1="{_X0:.2f}" '
            f'x2="{_X1:.2f}" y1="{zy:.2f}" y2="{zy:.2f}"/>'
        )
    solar_plot = []
    if solar:
        peak = max(max(values) for _, _, values, _ in solar) or 1.0

        def solar_y(value):
            return _Y1 - (_Y1 - _Y0) * (value / peak)

        solar_plot.append(
            f'<text class="chart-tick" x="{_X0:.2f}" y="12">ct/kWh</text>'
            f'<text class="chart-tick chart-solar-tick" '
            f'x="{_X1 + 7:.2f}" y="12">Wh / 15 min</text>'
        )
        for fraction in (0.0, 0.25, 0.5, 0.75, 1.0):
            value = peak * fraction
            ty = solar_y(value)
            solar_plot.append(
                f'<line class="chart-axis" x1="{_X1:.2f}" '
                f'x2="{_X1 + 4:.2f}" y1="{ty:.2f}" y2="{ty:.2f}"/>'
                f'<text class="chart-tick chart-solar-tick" '
                f'x="{_X1 + 7:.2f}" y="{ty + 4:.2f}">{value:.3g}</text>'
            )
        for css, _, values, _ in solar:
            solar_plot.append(
                f'<path class="chart-solar {css}" '
                f'd="{_step_path(values, x, solar_y)}" fill="none"/>'
            )

    stride = 16 if count >= 64 else max(
        1, math.ceil(count / 5)
    )
    marks = list(range(0, count + 1, stride))
    if marks[-1] != count:
        if marks[-1] > 0 and count - marks[-1] < stride // 2:
            marks[-1] = count
        else:
            marks.append(count)
    axis = []
    for index in marks:
        tx = x(index)
        label = local[index].strftime('%H:%M')
        if (
            index == count
            and label == '00:00'
            and local[index].date() > local[0].date()
        ):
            label = '24:00'
        axis.append(
            f'<line class="chart-axis" x1="{tx:.2f}" '
            f'x2="{tx:.2f}" y1="{_Y1:.2f}" y2="{_Y1 + 4:.2f}"/>'
            f'<text class="chart-tick" x="{tx:.2f}" '
            f'y="{_Y1 + 16:.2f}" text-anchor="middle">'
            f'{escape(label)}</text>'
        )

    desc = (
        'Step line of the grid price for each 15-minute '
        f'interval, {min(prices):.2f} to {max(prices):.2f} '
        'ct/kWh'
        + (
            ', with proposed charge and hold windows shaded. '
            'The schedule list below gives exact times.'
            if bands else '.'
        )
    )
    if solar:
        desc += ' Solar series use the right axis in Wh per 15 minutes.'
        desc += ' ' + ' '.join(
            f'{label}: {total:.2f} kWh.' for _, label, _, total in solar
        )
    view = '0 0 794 255' if solar else _VIEW
    svg = (
        f'<svg class="price-chart" viewBox="{view}" '
        'role="img" aria-labelledby="price-title price-desc">'
        '<title id="price-title">Grid price and proposed '
        'schedule</title>'
        f'<desc id="price-desc">{escape(desc)}</desc>'
        + ''.join(grid)
        + zero
        + ''.join(bands)
        + f'<path class="chart-step" '
          f'd="{_step_path(prices, x, y)}" fill="none"/>'
        + ''.join(solar_plot)
        + ''.join(axis)
        + '</svg>'
    )
    legend = [
        '<span class="legend-item"><span class="swatch price">'
        '</span>Grid price</span>'
    ]
    legend.extend(
        f'<span class="legend-item"><span class="swatch {css}"></span>'
        f'{label}</span>' for css, label, _, _ in solar
    )
    for mode in ('charge', 'hold'):
        if mode in modes:
            legend.append(
                f'<span class="legend-item"><span '
                f'class="swatch {mode}"></span>Proposed '
                f'{mode}</span>'
            )
    basis = (
        'EPEX Spot Total Price (configured charges and tax), '
        'not a verified retail rate.'
        if report.get('price_basis') == 'epex_total_price'
        else
        'EPEX Spot wholesale price (net), not your retail rate.'
        if report.get('price_basis') == 'net_wholesale'
        else 'Grid price used by the planner.'
    )
    notes = []
    if clock_change:
        notes.append(
            'Local clock changes on this date; time spacing '
            'follows elapsed time.'
        )
    notes.append(
        'Chart shows the proposed schedule, not a live status.'
    )
    if solar:
        notes.append(
            'The model uses solar for household demand first; battery '
            'capacity, charge limits and losses restrict storage.'
        )
    return (
        '<h3>Grid price &amp; schedule</h3>'
        '<div class="chart-scroll" tabindex="0" role="region" '
        'aria-label="Grid price and proposed schedule chart">'
        + svg + '</div>'
        + '<p class="chart-legend">' + ''.join(legend) + '</p>'
        + f'<p class="chart-range">Min {min(prices):.2f} / max '
          f'{max(prices):.2f} ct/kWh.</p>'
        + ''.join(
            f'<p class="chart-range">{label}: {total:.2f} kWh.</p>'
            for _, label, _, total in solar
        )
        + ''.join(f'<p class="chart-note">{text}</p>' for text in missing)
        + f'<p class="chart-unit">ct/kWh. {escape(basis)}</p>'
        + f'<p class="chart-note">{escape(" ".join(notes))}</p>'
    )
