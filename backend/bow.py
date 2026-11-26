import math

import numpy as np

from .calibration import read_scale
from .media import crop_photo, grayscale
from .signal import local_extrema, parabolic_peak, smooth
from .values import ClientError, bounded_integer, bounded_number, choice, mask_runs, percentiles, point, quantize, region


def candidate_lines(profile, nominal, lower, upper, span, polarity):
    nearby = smooth(profile, max(2, min(7, span // 16)))
    transformed = 1 - nearby if polarity == 'dark' else nearby
    threshold = max(0.011, float(np.std(transformed)) * 0.26)
    peaks = local_extrema(transformed, distance=max(3, span // 12), prominence=threshold)
    candidates = []
    for index, support in peaks:
        if not lower <= index <= upper:
            continue
        offset = abs(index - nominal)
        y = parabolic_peak(transformed, index)
        confidence = float(min(0.7, support) + 0.035 - 0.09 * offset / max(1, span))
        candidates.append((y, confidence, support))
    candidates.sort(key=lambda member: (-member[1], member[0]))
    return candidates[:9]


def column_windows(gray, roi, expected_a, expected_b, number, search, polarity, gap_penalty):
    length = max(1, math.ceil(roi.width / number))
    records = []
    for begin in range(0, roi.width, length):
        end = min(begin + length, roi.width)
        center = (begin + end - 1) / 2
        absolute_x = center + roi.left
        r = (absolute_x - expected_a[0]) / (expected_b[0] - expected_a[0])
        if r < 0 or r > 1:
            continue
        y_nominal = expected_a[1] + r * (expected_b[1] - expected_a[1]) - roi.top
        lower = max(1, math.floor(y_nominal - search))
        upper = min(roi.height - 2, math.ceil(y_nominal + search))
        profile = np.median(gray[:, begin:end], axis=1)
        candidates = candidate_lines(profile, y_nominal, lower, upper, search, polarity)
        records.append({
            'x': absolute_x,
            'guess': y_nominal,
            'band': [begin + roi.left, end + roi.left],
            'candidates': [None] + candidates,
            'gap_penalty': gap_penalty,
        })
    return records


def line_changes(current, previous, nominal_gap, jump):
    if current is None or previous is None:
        return 0.022 if (current is None) != (previous is None) else 0.0
    slope = (current[0] - previous[0]) - nominal_gap
    if abs(slope) > jump:
        return math.inf
    return (abs(slope) / jump) ** 2 * 0.075


def select_curve(rows, jump):
    best = [0]
    before = [None]
    old_guess = rows[0]['guess'] if rows else None
    links = []
    for row in rows:
        available = row['candidates']
        chosen = []
        costs = []
        nominal_shift = row['guess'] - old_guess
        for member in available:
            transitions = [v + line_changes(member, previous, nominal_shift, jump) for v, previous in zip(best, before)]
            selected = int(np.argmin(transitions))
            chosen.append(selected)
            body = row['gap_penalty'] if member is None else -member[1]
            costs.append(body + transitions[selected])
        links.append(chosen)
        before, best, old_guess = available, costs, row['guess']
    index = int(np.argmin(best))
    path = []
    for row, previous in zip(reversed(rows), reversed(links)):
        path.append(row['candidates'][index])
        index = previous[index]
    return path[::-1]


def baseline_displacement(x, y, left, right, scale, axis_interval):
    curve = np.array([x, y])
    a, b = np.array(left), np.array(right)
    if scale:
        coords = np.array([scale.x_mm, scale.y_mm])
        curve, a, b = curve * coords, a * coords, b * coords
    vector = b - a
    side = curve - a
    span = np.linalg.norm(vector)
    signed = (vector[0] * side[1] - vector[1] * side[0]) / span
    result = {
        'deviation': quantize(signed, 5),
        'projected': quantize(side @ vector / span, 5),
        'percent_span': quantize(signed / span * 100, 4),
    }
    where = (x - left[0]) / axis_interval
    result['position_pct'] = quantize(where * 100, 2)
    return result


def format_curve(rows, path, roi, photo, scale, left, right):
    curve = []
    baseline_span = right[0] - left[0]
    for row, peak in zip(rows, path):
        point = {
            'x': quantize(row['x']),
            'band': row['band'],
            'y': None,
            'deviation': None,
            'contrast': None,
        }
        if peak:
            y = peak[0] + roi.top
            point['y'] = quantize(y)
            point['contrast'] = quantize(peak[2])
            point['roll_at_mm'] = quantize(scale.roll_y(photo, y)) if scale else None
            point.update(baseline_displacement(row['x'], y, left, right, scale, baseline_span))
        curve.append(point)
    return curve


def segment_result(curve, units, tolerance_pct):
    supported = mask_runs([entry['y'] is not None for entry in curve])
    groups = []
    points = []
    overlays = []
    for part, (start, end) in enumerate(supported, 1):
        rows = curve[start:end]
        real = [[row['x'], row['y']] for row in rows]
        outputs = [row['deviation'] for row in rows]
        peak = max(rows, key=lambda row: abs(row['deviation']))
        over = [row for row in rows if abs(row['percent_span']) > tolerance_pct]
        points.extend(real)
        groups.append({
            'section': part,
            'extent_x': [rows[0]['band'][0], rows[-1]['band'][1]],
            'supported_bands': len(rows),
            'difference_percentiles': percentiles(outputs),
            'peak': peak,
            'above_tolerance_count': len(over),
            'unit': units,
        })
        if len(real) > 1:
            overlays.append({'type': 'line', 'points': real, 'label': f'Bow segment {part}'})
        else:
            overlays.append({'type': 'point', 'point': real[0], 'label': f'Bow segment {part}'})
    return groups, points, overlays


def edge_anchors(request, photo, roi):
    width, height = photo['width'], photo['height']
    first = request.get('left_point') or [roi.left, roi.center[1]]
    second = request.get('right_point') or [roi.right - 1, roi.center[1]]
    left = point(first, width, height, 'Left thread endpoint')
    right = point(second, width, height, 'Right thread endpoint')
    if right[0] - left[0] < 24:
        raise ClientError('Select one end of the thread near either side of the photograph.')
    for x, y in (left, right):
        if not (roi.left <= x < roi.right and roi.top <= y < roi.bottom):
            raise ClientError('Keep both endpoints within the bow sample box.')
    return left, right


def bow_review(store, photo, request, calibration):
    roi = region(request.get('region'), photo['width'], photo['height'],
                 name='Bow sample', minimum=32, maximum_area=2_550_000)
    left, right = edge_anchors(request, photo, roi)
    total = bounded_integer(request.get('bands', 32), 'Cross-roll measurements', 6, 95)
    spread = bounded_integer(request.get('search_px', max(3, roi.height // 5)), 'Line search radius', 2, roi.height)
    snap = bounded_integer(request.get('jump_px', min(11, roi.height // 2)), 'Maximum rise between bands', 2, roi.height)
    limit = bounded_number(request.get('tolerance_pct', 2.0), 'Allowed bow as percent of width', 0.05, 35)
    step = bounded_number(request.get('gap_weight', 0.025), 'Penalty for missing evidence', 0, 0.25)
    polarity = choice(request.get('polarity', 'dark'), 'Thread contrast', ('dark', 'light'))
    gray = grayscale(crop_photo(store, photo, roi.payload()))
    rows = column_windows(gray, roi, left, right, total, spread, polarity, step)
    selected = select_curve(rows, snap)
    scale = read_scale(calibration)
    curve = format_curve(rows, selected, roi, photo, scale, left, right)
    unit = 'mm' if scale else 'px'
    groups, points, overlays = segment_result(curve, unit, limit)
    over_tolerance = [row for row in curve if row['y'] is not None and abs(row['percent_span']) > limit]
    peak = max((row for row in curve if row['y'] is not None), key=lambda row: abs(row['deviation']), default=None)
    warnings = []
    if len(points) < len(rows):
        warnings.append('The line has unsupported bands. These gaps are omitted from the profile.')
    if not scale:
        warnings.append('Save a ruler to measure bow departure in millimetres.')
    if over_tolerance:
        warnings.append('The visible weft departs from the chord above the requested limit.')
    return {
        'headline': 'Weft bow from a straight chord',
        'metrics': {
            f'Peak signed bow ({unit})': peak['deviation'] if peak else None,
            'Peak bow / width (%)': peak['percent_span'] if peak else None,
            'Supported cross-roll bands': len(points),
            'Bands over tolerance': len(over_tolerance),
            'Separate evidence runs': len(groups),
        },
        'region': roi.payload(),
        'anchor': [list(left), list(right)],
        'profile': curve,
        'tolerance_pct': limit,
        'sections': groups,
        'warnings': warnings,
        'overlays': [{'type': 'line', 'points': [list(left), list(right)], 'label': 'Straight chord'}] + overlays,
        'series': [{'label': f'Departure in {unit}', 'points': [
            {'x': record['x'], 'y': record['deviation']} for record in curve
        ]}],
    }


def bow_reading_at(photo, data, saved):
    requested = bounded_number(data.get('x'), 'Cross-roll coordinate', 0, photo['width'] - 1)
    rows = saved['profile']
    for item in rows:
        if item['band'][0] <= requested < item['band'][1]:
            return {
                'status': 'measured' if item['y'] is not None else 'unsupported',
                'requested_x': requested,
                'nearest_measured': item if item['y'] is not None else None,
                'sampling_band': item['band'],
                'anchor': saved['anchor'],
            }
    return {'status': 'outside', 'requested_x': requested, 'nearest_measured': None, 'anchor': saved['anchor']}
