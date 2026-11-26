import math

import numpy as np
from scipy import ndimage

from .calibration import read_scale
from .db import get_measurement, get_photo
from .media import crop_photo, rgb_array
from .signal import fundamental_candidate, line_samples, local_extrema, period_peaks, period_profile, smooth
from .values import ClientError, bounded_integer, choice, finite_list, mask_runs, pearson, quantize, region, robust_spread

SIGNALS = ('luma', 'red-green', 'blue-gold', 'chroma')
PROJECTIONS = {
    'luma': (0.2126, 0.7152, 0.0722),
    'red-green': (1, -1, 0),
    'blue-gold': (-0.5, -0.5, 1),
}


def print_channel(image, channel):
    samples = rgb_array(image)
    if channel == 'chroma':
        return samples.max(axis=2) - samples.min(axis=2)
    return samples @ np.asarray(PROJECTIONS[channel], dtype=np.float32)


def print_strips(array, axis, number):
    if axis == 'across':
        array = array.T
    strip_width = max(4, math.ceil(array.shape[1] / number))
    groups = []
    for start in range(0, array.shape[1], strip_width):
        stop = min(start + strip_width, array.shape[1])
        group = array[:, start:stop]
        groups.append((start, stop, np.median(group, axis=1)))
    return groups


def strip_periods(data, low, high):
    records = []
    for start, stop, profile in data:
        if np.std(profile) < 0.01:
            records.append({'start': start, 'end': stop, 'candidates': [], 'selected': None})
            continue
        scores = period_profile(smooth(profile, 2), low, high)
        peaks = period_peaks(scores, low, limit=9, lower_correlation=0.25)
        selected = fundamental_candidate(peaks, proximity=0.16, retained=0.82)
        records.append({'start': start, 'end': stop, 'candidates': peaks, 'selected': selected})
    return records


def common_period(readings):
    candidates = [row['selected'] for row in readings if row['selected']]
    if not candidates:
        return None, 0.0
    winner = None
    for entry in candidates:
        period = entry['period_px']
        allowed = max(2.0, period * 0.14)
        consistent = [item for item in candidates if abs(period - item['period_px']) <= allowed]
        consensus = sum(item['correlation'] for item in consistent)
        if winner is None or consensus > winner[0]:
            winner = consensus, consistent
    strength, supporters = winner
    return float(np.median([item['period_px'] for item in supporters])), strength / len(readings)


def mark_phase(trace, period, style):
    if period is None:
        return []
    direction = -1 if style == 'dark' else 1
    focused = smooth(trace, max(1, int(period * 0.055))) * direction
    peaks = local_extrema(focused, distance=max(2, int(period * 0.6)),
                          prominence=max(0.025, robust_spread(focused) * 0.45))
    if not peaks:
        return []
    longest = []
    for start, _ in peaks:
        path = [(start, 0.0)]
        for value, confidence in peaks:
            expected = path[-1][0] + period
            if value < expected - period * 0.30:
                continue
            if value > expected + period * 0.30:
                break
            path.append((value, confidence))
        if len(path) > len(longest):
            longest = path
    return [
        {'index': value, 'offset_px': quantize(value - longest[0][0]), 'strength': quantize(strength)}
        for value, strength in longest
    ] if len(longest) >= 2 else []


def period_overlays(roi, marks, axis):
    placements = []
    for mark in marks:
        index = mark['coordinate_px']
        if axis == 'along':
            endpoints = [[roi.left, index], [roi.right - 1, index]]
        else:
            endpoints = [[index, roi.top], [index, roi.bottom - 1]]
        placements.append({'type': 'line', 'points': endpoints, 'label': 'Print repeat'})
    return placements


def print_repeat(store, photo, request, calibration):
    roi = region(request.get('region'), photo['width'], photo['height'], minimum=32, maximum_area=3_500_000)
    axis = choice(request.get('axis', 'along'), 'Print repeat direction', ('along', 'across'))
    channel = choice(request.get('signal', 'luma'), 'Print color signal', SIGNALS)
    number = bounded_integer(request.get('bands', 5), 'Print sample bands', 1, 12)
    style = choice(request.get('motif', 'dark'), 'Print mark', ('dark', 'light'))
    axis_size = roi.height if axis == 'along' else roi.width
    low = bounded_integer(request.get('min_period_px', 12), 'Minimum repeat', 4, max(4, axis_size // 3))
    high = bounded_integer(request.get('max_period_px', min(190, axis_size // 2)), 'Maximum repeat', low + 1, axis_size - 1)
    array = print_channel(crop_photo(store, photo, roi.payload()), channel)
    traces = print_strips(array, axis, number)
    strips = strip_periods(traces, low, high)
    length, confidence = common_period(strips)
    selected = [trace for (_, _, trace), row in zip(traces, strips) if row['selected'] is not None]
    combined = np.median(selected, axis=0) if selected else np.median([row[2] for row in traces], axis=0)
    marks = mark_phase(combined, length, style)
    scale = read_scale(calibration)
    origin_px = roi.top if axis == 'along' else roi.left
    for mark in marks:
        coordinate = mark.pop('index') + origin_px
        mark['coordinate_px'] = coordinate
        mark['position_mm'] = quantize(scale.roll_y(photo, coordinate)) if scale and axis == 'along' else None
    period_mm = length * (scale.y_mm if axis == 'along' else scale.x_mm) if length and scale else None
    period_phase = marks[0]['position_mm'] if marks and period_mm else None
    span = scale.calibrated_span(photo, roi.top, roi.bottom - 1) if scale and axis == 'along' else None
    reference = marks[0]['coordinate_px'] if marks else None
    chart = line_samples(np.arange(len(combined)) + origin_px, combined)
    return {
        'headline': 'Print repeat and motif position',
        'metrics': {
            'Pattern spacing (px)': quantize(length, 3) if length else None,
            'Pattern spacing (mm)': quantize(period_mm, 3) if period_mm else None,
            'Pattern confidence': quantize(confidence, 3),
            'Visible repeats': len(marks),
            'First matching motif (mm)': period_phase,
        },
        'region': roi.payload(),
        'axis': axis,
        'signal': channel,
        'period_px': quantize(length, 6) if length else None,
        'period_mm': quantize(period_mm, 6) if period_mm else None,
        'phase_mm': period_phase,
        'phase_coordinate_px': reference,
        'roll_span_mm': span,
        'photo_hash': photo['content_hash'],
        'calibration_revision': calibration['revision'] if calibration else None,
        'supported_bands': strips,
        'marks': marks,
        'trace': chart,
        'overlays': [{'type': 'rect', 'rect': roi.payload(), 'label': 'Pattern sample'}] + period_overlays(roi, marks, axis),
        'series': [{'label': 'Print brightness', 'points': [{'x': item['at'], 'y': item['value']} for item in chart]}],
    }


def pattern_source(db, roll_id, measurement_id):
    measurement = get_measurement(db, measurement_id, roll_id, 'pattern')
    result = measurement['result']
    if (
        result['axis'] != 'along'
        or result['period_mm'] is None
        or result['phase_mm'] is None
        or not result['roll_span_mm']
    ):
        raise ClientError('Use a saved calibrated along-roll print repeat with identifiable motifs.')
    reference = get_photo(db, measurement['photo_id'], roll_id)
    return {
        'measurement_id': measurement_id,
        'photo_id': reference['id'],
        'label': measurement['label'],
        'repeat_mm': result['period_mm'],
        'phase_mm': result['phase_mm'],
        'span_mm': result['roll_span_mm'],
        'marks': result['marks'],
        'capture_direction': reference['direction'],
        'calibration_revision': result['calibration_revision'],
    }


def score_template(template, target, phases):
    template = np.asarray(template, dtype=np.float64)
    matches = []
    for offset in phases:
        read = target[offset:offset + len(template)]
        strength = pearson(template, read)
        matches.append(np.nan if strength is None else strength)
    return np.array(matches)


def print_compare(store, photo, other, request):
    if not other:
        raise ClientError('Choose a second photo for a print comparison.')
    definition = region(request.get('region'), photo['width'], photo['height'], minimum=14, maximum_area=700000)
    target = region(request.get('second_region'), other['width'], other['height'], minimum=16, maximum_area=1900000)
    channel = choice(request.get('signal', 'luma'), 'Print color signal', SIGNALS)
    step = bounded_integer(request.get('stride', 1), 'Search sampling', 1, 15)
    axis = choice(request.get('axis', 'along'), 'Repeat direction', ('along', 'across'))
    first = print_channel(crop_photo(store, photo, definition.payload()), channel)
    second = print_channel(crop_photo(store, other, target.payload()), channel)
    if axis == 'across':
        first, second = first.T, second.T
    template = np.mean(first, axis=1)
    seek = np.mean(second, axis=1)
    if template.size > seek.size:
        raise ClientError('Draw a longer search region in the second photo.')
    phases = np.arange(0, len(seek) - len(template) + 1, step)
    scores = score_template(template, seek, phases)
    minimum = 0.48
    found = []
    for start, stop in mask_runs(np.isfinite(scores) & (scores >= minimum)):
        best = start + int(np.argmax(scores[start:stop]))
        index = int(phases[best])
        offset = target.top if axis == 'along' else target.left
        found.append({
            'coordinate_px': offset + index,
            'search_run': [offset + int(phases[start]), offset + int(phases[stop - 1])],
            'match': quantize(scores[best]),
        })
    found.sort(key=lambda match: (-match['match'], match['coordinate_px']))
    chart = finite_list(scores, 3)
    return {
        'headline': 'Compare print swatches',
        'metrics': {'Matched regions': len(found), 'Strongest match': found[0]['match'] if found else None},
        'reference_region': definition.payload(),
        'search_region': target.payload(),
        'matches': found,
        'overlays': [{'type': 'rect', 'rect': definition.payload(), 'label': 'Print template'}],
        'series': [{'label': 'Motif match', 'points': [
            {'x': int(offset), 'y': score} for offset, score in zip(phases, chart)
        ]}],
    }
