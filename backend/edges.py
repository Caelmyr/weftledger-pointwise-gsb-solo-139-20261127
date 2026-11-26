import itertools
import math

import numpy as np
from scipy import ndimage

from .calibration import read_scale
from .media import crop_photo, grayscale
from .signal import local_extrema, smooth
from .values import bounded_integer, bounded_number, mask_runs, percentiles, quantize, region, robust_spread


def row_edges(profile, gap, minimum_width, maximum_options=35):
    gradient = np.diff(smooth(profile, 5), prepend=float(profile[0]))
    energy = np.abs(gradient)
    threshold = max(0.013, np.percentile(energy, 83) * 1.35)
    positions = local_extrema(energy, distance=gap, prominence=threshold * 0.6, minimum=threshold)
    if energy[1] >= threshold and energy[1] > energy[2]:
        positions.append((1, float(energy[1])))
    chosen = sorted(positions, key=lambda option: -option[1])[:14]
    pairs = []
    for (left, _), (right, _) in itertools.combinations(sorted(chosen), 2):
        if right - left < minimum_width:
            continue
        a = gradient[left]
        b = gradient[right]
        if a * b >= 0:
            continue
        padding = max(gap // 2, 2)
        inside = profile[left + padding:right - padding]
        outside_l = profile[max(0, left - 2 * padding):left]
        outside_r = profile[right:min(len(profile), right + 2 * padding)]
        if min(len(inside), len(outside_l), len(outside_r)) == 0:
            continue
        local_l = float(np.median(inside[:2 * padding]) - np.median(outside_l))
        local_r = float(np.median(inside[-2 * padding:]) - np.median(outside_r))
        support = math.sqrt(abs(a * b)) + min(abs(local_l), abs(local_r)) * 0.28
        if local_l * local_r <= 0:
            support *= 0.65
        pairs.append((left, right, support))
    return sorted(pairs, key=lambda option: (-option[2], option[0]))[:maximum_options]


def transition_cost(previous, current, jump, consecutive):
    if previous is None and current is None:
        return 0.0
    if previous is None or current is None:
        return 0.13
    shift_l = abs(previous[0] - current[0])
    shift_r = abs(previous[1] - current[1])
    if max(shift_l, shift_r) > jump * consecutive:
        return math.inf
    old_width = previous[1] - previous[0]
    new_width = current[1] - current[0]
    return (shift_l + shift_r + abs(old_width - new_width) * 0.6) / (jump * 12 * consecutive)


def follow_rows(candidates, jump):
    best = None
    choices = []
    for band in candidates:
        options = [None] + band
        initial = np.array([0.08 if option is None else -float(option[2]) for option in options])
        if best is None:
            predecessor = np.zeros(len(options), dtype=np.int32)
            values = initial
        else:
            previous_options, previous_scores = best
            transitions = np.array([
                [transition_cost(previous, current, jump, 1) for previous in previous_options]
                for current in options
            ])
            transitions += previous_scores
            predecessor = transitions.argmin(axis=1)
            values = transitions.min(axis=1) + initial
        choices.append((options, predecessor))
        best = options, values
    if best is None:
        return []
    index = int(np.argmin(best[1]))
    path = []
    for options, predecessor in reversed(choices):
        path.append(options[index])
        index = int(predecessor[index])
    return path[::-1]


def margin_from_edge(profile, left, right, margin, search):
    columns = np.arange(left + margin, right - margin)
    if len(columns) < 8:
        return None
    inner = profile[columns]
    base = np.median(inner)
    spread = robust_spread(inner, base)
    severe = np.abs(inner - base) > max(0.1, 3.5 * spread)
    left_groups = [(a, b) for a, b in mask_runs(severe) if b - a >= 3 and a < search]
    right_groups = [(a, b) for a, b in mask_runs(severe) if b - a >= 3 and b >= len(columns) - search]
    usable_l = left + margin + max([b for _, b in left_groups], default=0)
    usable_r = right - margin - max([len(columns) - a for a, _ in right_groups], default=0)
    return (usable_l, usable_r) if usable_l < usable_r else None


def width_rows(gray, roi, bands, minimum_px, max_jump, margin_px, trim_lint):
    step = max(1, math.ceil(roi.height / bands))
    gap = max(3, min(18, roi.width // 45))
    profiles = []
    for start in range(0, roi.height, step):
        stop = min(start + step, roi.height)
        row = np.median(gray[start:stop], axis=0)
        local = row_edges(row, gap, minimum_px)
        profiles.append((start, stop, row, local))
    path = follow_rows([profile[3] for profile in profiles], max_jump)
    result = []
    for (start, stop, row, options), pair in zip(profiles, path):
        entry = {
            'y': quantize(roi.top + (start + stop - 1) / 2),
            'band_top': roi.top + start,
            'band_bottom': roi.top + stop,
            'candidates': len(options),
            'left_px': None,
            'right_px': None,
            'usable_left_px': None,
            'usable_right_px': None,
            'raw_width_px': None,
            'usable_width_px': None,
            'contrast': None,
        }
        if pair is not None:
            left, right, weight = pair
            usable = (left + margin_px, right - margin_px)
            if trim_lint:
                usable = margin_from_edge(row, left, right, margin_px, max(gap, roi.width // 10))
            entry.update(left_px=left + roi.left, right_px=right + roi.left,
                         raw_width_px=right - left, contrast=quantize(weight))
            if usable and usable[0] < usable[1]:
                usable_l, usable_r = usable
                entry.update(usable_left_px=usable_l + roi.left, usable_right_px=usable_r + roi.left,
                             usable_width_px=usable_r - usable_l)
        result.append(entry)
    return result


def tracks_overlays(rows):
    series = [
        ('left_px', 'Left cloth edge'), ('right_px', 'Right cloth edge'),
        ('usable_left_px', 'Left usable edge'), ('usable_right_px', 'Right usable edge'),
    ]
    result = []
    for name, label in series:
        valid = [row[name] is not None for row in rows]
        for begin, end in mask_runs(valid):
            if end - begin == 1:
                result.append({
                    'type': 'point', 'point': [rows[begin][name], rows[begin]['y']], 'label': label,
                })
            else:
                result.append({
                    'type': 'line',
                    'points': [[entry[name], entry['y']] for entry in rows[begin:end]],
                    'label': label,
                })
    return result


def grade_width(rows, scale, minimum_mm):
    valid = [row for row in rows if row['usable_width_px'] is not None]
    if not valid:
        return {'state': 'missing', 'minimum_px': None, 'median_px': None, 'under_minimum_bands': None}
    y_values = np.asarray([row['usable_width_px'] for row in valid])
    for row in rows:
        if scale:
            row['roll_width_mm'] = quantize(row['usable_width_px'] * scale.x_mm) if row['usable_width_px'] is not None else None
        else:
            row['roll_width_mm'] = None
    under = [row['roll_width_mm'] < minimum_mm for row in valid] if scale and minimum_mm else []
    if under and any(under):
        state = 'narrow'
    elif len(valid) < len(rows):
        state = 'partial'
    elif minimum_mm and not scale:
        state = 'unscaled'
    else:
        state = 'usable'
    return {
        'state': state,
        'minimum_px': int(y_values.min()),
        'median_px': quantize(np.median(y_values)),
        'minimum_mm': quantize(y_values.min() * scale.x_mm) if scale else None,
        'median_mm': quantize(np.median(y_values) * scale.x_mm) if scale else None,
        'under_minimum_bands': int(sum(under)) if under else None,
    }


def usable_width(store, photo, request, calibration):
    roi = region(request.get('region'), photo['width'], photo['height'], minimum=40, maximum_area=3_800_000)
    bands = bounded_integer(request.get('bands', 24), 'Width sample bands', 4, 100)
    minimum_fraction = bounded_number(
        request.get('min_fraction', 0.34), 'Minimum fraction between edges', 0.1, 0.9
    )
    jump = bounded_integer(request.get('max_jump_px', 40), 'Maximum edge jump', 3, roi.width)
    margin = bounded_integer(request.get('margin_px', 6), 'Edge margin', 0, roi.width // 3)
    minimum_mm = bounded_number(request.get('minimum_mm', 0), 'Required usable width', 0, 10000)
    gray = grayscale(crop_photo(store, photo, roi.payload()))
    rows = width_rows(
        gray, roi, bands, math.ceil(roi.width * minimum_fraction), jump, margin, bool(request.get('trim_lint'))
    )
    scale = read_scale(calibration)
    verdict = grade_width(rows, scale, minimum_mm)
    valid = [row for row in rows if row['usable_width_px'] is not None]
    evidence = []
    for row in rows:
        row['roll_y_mm'] = quantize(scale.roll_y(photo, row['y'])) if scale else None
        value = row.get('roll_width_mm') if scale else row['usable_width_px']
        evidence.append({'x': row['y'], 'y': value})
    return {
        'headline': 'Usable roll width',
        'metrics': {
            'Review state': verdict['state'],
            'Minimum usable width (px)': verdict['minimum_px'],
            'Minimum usable width (mm)': verdict.get('minimum_mm'),
            'Median usable width (mm)': verdict.get('median_mm'),
            'Supported bands': len(valid),
            'Bands below requested width': verdict['under_minimum_bands'],
        },
        'region': roi.payload(),
        'grade': verdict,
        'percentiles_px': percentiles([row['usable_width_px'] for row in valid]),
        'readings': rows,
        'overlays': [{'type': 'rect', 'rect': roi.payload(), 'label': 'Width window'}] + tracks_overlays(rows),
        'series': [{'label': 'Usable width (mm)' if scale else 'Usable width (px)', 'points': evidence}],
    }
