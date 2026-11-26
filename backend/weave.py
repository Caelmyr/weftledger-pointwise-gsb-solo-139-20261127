import math

import numpy as np
from scipy import ndimage

from .calibration import read_scale
from .media import crop_photo, grayscale
from .signal import fundamental_candidate, period_peaks, period_profile, standardize
from .values import angle_delta, bounded_integer, choice, finite_list, percentiles, quantize, region, robust_spread

AXES = ('warp', 'weft', 'both')
ANGLE_SCAN = np.r_[-24:-4:4, -4:5:2, 8:25:4]


def texture_direction(gray):
    if max(gray.shape) > 500:
        ratio = 500 / max(gray.shape)
        selected = ndimage.zoom(gray, ratio, order=1, prefilter=False)
    else:
        selected = gray
    dy = ndimage.gaussian_filter(selected, 0.85, order=(1, 0))
    dx = ndimage.gaussian_filter(selected, 0.85, order=(0, 1))
    magnitude = np.hypot(dx, dy)
    floor = np.percentile(magnitude, 65)
    support = (magnitude > floor) & (magnitude > 0.005)
    if not support.any():
        return {'dominant_deg': None, 'gradient_energy': 0.0, 'concentration': 0.0}
    normal = np.arctan2(dy[support], dx[support])
    weight = magnitude[support]
    x = np.dot(np.cos(4 * normal), weight)
    y = np.dot(np.sin(4 * normal), weight)
    strength = math.hypot(x, y) / float(weight.sum())
    angle = math.degrees(math.atan2(y, x)) / 4
    return {
        'dominant_deg': quantize(angle, 2),
        'gradient_energy': quantize(np.median(weight)),
        'concentration': quantize(strength),
    }


def focused_lines(gray, axis, tilt):
    if axis == 'weft':
        gray = gray.T
    rows, columns = gray.shape
    centers = np.linspace(rows * 0.16, rows * 0.84, 5)
    radius = max(1, min(5, rows // 36))
    tangent = math.tan(math.radians(tilt))
    x = np.arange(columns)
    x_offset = (x - (columns - 1) / 2) * tangent
    lines = []
    for center in centers:
        scan = []
        for row in np.arange(-radius, radius + 1):
            y = center + row + x_offset
            valid = (y >= 0) & (y <= rows - 1)
            if valid.sum() < max(16, columns // 2):
                continue
            values = ndimage.map_coordinates(gray, [y[valid], x[valid]], order=1, mode='nearest')
            scan.append((x[valid], values))
        if not scan:
            continue
        start = max(row[0][0] for row in scan)
        stop = min(row[0][-1] for row in scan) + 1
        if stop - start < 16:
            continue
        subset = [values[start - locations[0]:stop - locations[0]] for locations, values in scan]
        lines.append((int(start), quantize(center, 3), np.median(subset, axis=0)))
    return lines


def angle_support(gray, axis, tilt, minimum, maximum):
    members = []
    for start, center, line in focused_lines(gray, axis, tilt):
        if len(line) < max(18, minimum * 2) or np.std(line) < 0.004:
            continue
        end = min(maximum, len(line) // 2)
        if end <= minimum:
            continue
        profile = period_profile(line, minimum, end)
        candidates = period_peaks(profile, minimum, limit=7, lower_correlation=0.28)
        preferred = fundamental_candidate(candidates, proximity=0.16, retained=0.85)
        if preferred:
            members.append((start, center, line, preferred, profile))
    if not members:
        return 0.0, [], 0.0
    periods = np.array([row[3]['period_px'] for row in members])
    agreement = np.median(periods)
    consistent = np.abs(periods - agreement) <= max(1.0, agreement * 0.15)
    selected = [row for good, row in zip(consistent, members) if good]
    quality = np.mean([row[3]['correlation'] for row in selected]) * len(selected) / 5
    return float(quality), selected, float(np.median(periods[consistent]))


def axis_reading(gray, window, axis, calibration, minimum, maximum, straighten):
    angles = ANGLE_SCAN if straighten else [0]
    if gray.size > 450_000:
        angles = angles[::2]
    readings = [(angle, *angle_support(gray, axis, angle, minimum, maximum)) for angle in angles]
    angle, quality, available, period = max(readings, key=lambda member: (member[1], -abs(member[0])))
    if not available:
        return {
            'axis': axis,
            'period_px': None,
            'threads_per_cm': None,
            'confidence': 0,
            'bands': [],
            'chart': [],
            'angle_deg': None,
            'spread_px': None,
        }
    scale = read_scale(calibration)
    physical = None
    if scale:
        theta = math.radians(angle)
        if axis == 'warp':
            squared = (math.cos(theta) / scale.x_mm) ** 2 + (math.sin(theta) / scale.y_mm) ** 2
        else:
            squared = (math.cos(theta) / scale.y_mm) ** 2 + (math.sin(theta) / scale.x_mm) ** 2
        normal_period = period * math.cos(theta)
        physical = 10 * math.sqrt(squared) / normal_period
    selected_periods = np.asarray([row[3]['period_px'] for row in available])
    chart_from = max(available, key=lambda row: row[3]['correlation'])
    origin, _, trace, _, _ = chart_from
    trace = standardize(trace[:500])
    bands = []
    for offset, center, values, candidate, _ in available:
        start = (offset, center)
        finish = (offset + len(values) - 1, center)
        if axis == 'weft':
            start = start[::-1]
            finish = finish[::-1]
        bands.append({
            'start': [quantize(start[0] + window.left), quantize(start[1] + window.top)],
            'end': [quantize(finish[0] + window.left), quantize(finish[1] + window.top)],
            'period_px': candidate['period_px'],
            'correlation': candidate['correlation'],
        })
    return {
        'axis': axis,
        'period_px': quantize(period, 3),
        'threads_per_cm': quantize(physical, 3) if physical is not None else None,
        'confidence': quantize(quality, 3),
        'bands': bands,
        'chart': [
            {'x': index + origin + (window.left if axis == 'warp' else window.top), 'y': item}
            for index, item in enumerate(finite_list(trace, 3))
        ],
        'angle_deg': int(angle),
        'spread_px': quantize(robust_spread(selected_periods) if len(selected_periods) > 1 else 0.0),
    }


def weave_density(store, photo, request, calibration):
    roi = region(request.get('region'), photo['width'], photo['height'], minimum=28, maximum_area=1_600_000)
    direction = choice(request.get('axis', 'both'), 'Weave direction', AXES)
    minimum = bounded_integer(request.get('min_period_px', 3), 'Minimum thread spacing', 2, 50)
    maximum = bounded_integer(request.get('max_period_px', 26), 'Maximum thread spacing', minimum + 1, 100)
    straighten = request.get('straighten', False)
    gray = grayscale(crop_photo(store, photo, roi.payload()))
    axes = ['warp', 'weft'] if direction == 'both' else [direction]
    readings = [axis_reading(gray, roi, axis, calibration, minimum, maximum, straighten) for axis in axes]
    metrics = {}
    warnings = []
    lines = [{'type': 'rect', 'rect': roi.payload(), 'label': 'Density sample'}]
    for reading in readings:
        axis = reading['axis'].capitalize()
        metrics[f'{axis} spacing (px)'] = reading['period_px']
        metrics[f'{axis} threads/cm'] = reading['threads_per_cm']
        metrics[f'{axis} confidence'] = reading['confidence']
        if not reading['bands']:
            warnings.append(f'No sustained {axis.lower()} repeat was found here.')
        elif reading['confidence'] < 0.5:
            warnings.append(f'{axis} is supported by fewer or less consistent scan bands.')
        for band in reading['bands']:
            lines.append({'type': 'line', 'points': [band['start'], band['end']], 'label': axis})
    if not calibration:
        warnings.append('Save a photo ruler for threads per centimetre.')
    return {
        'headline': 'Weave density',
        'metrics': metrics,
        'readings': readings,
        'region': roi.payload(),
        'direction': texture_direction(gray),
        'overlays': lines,
        'warnings': warnings,
        'series': [
            {'label': reading['axis'], 'points': reading['chart']} for reading in readings
            if reading['chart']
        ],
    }


def row_turning(gray, strip_count):
    step = max(12, gray.shape[0] // strip_count)
    values = []
    for start in range(0, gray.shape[0] - 10, step):
        stop = min(start + step, gray.shape[0])
        strip = gray[start:stop]
        if strip.shape[0] < 12:
            continue
        orientation = texture_direction(strip)
        orientation['top'] = start
        orientation['bottom'] = stop
        values.append(orientation)
    return values


def skew_map(store, photo, request, calibration):
    roi = region(request.get('region'), photo['width'], photo['height'], minimum=40, maximum_area=2_500_000)
    bands = bounded_integer(request.get('bands', 8), 'Skew bands', 3, 25)
    minimum = bounded_integer(request.get('confidence_pct', 22), 'Minimum direction confidence', 1, 95) / 100
    gray = grayscale(crop_photo(store, photo, roi.payload()))
    profiles = row_turning(gray, bands)
    strength = []
    accepted = []
    overlays = [{'type': 'rect', 'rect': roi.payload(), 'label': 'Skew window'}]
    for row in profiles:
        row['top'] += roi.top
        row['bottom'] += roi.top
        row['supported'] = row['dominant_deg'] is not None and row['concentration'] >= minimum
        strength.append(row['concentration'])
        if not row['supported']:
            continue
        accepted.append(row['dominant_deg'])
        y_center = (row['top'] + row['bottom'] - 1) / 2
        offset = math.tan(math.radians(row['dominant_deg'])) * roi.width * 0.18
        center = roi.center[0]
        overlays.append({
            'type': 'line',
            'points': [[center - roi.width * 0.18, y_center - offset], [center + roi.width * 0.18, y_center + offset]],
            'label': f'{row["dominant_deg"]:+.1f}°',
        })
    center = float(np.median(accepted)) if accepted else None
    turns = [angle_delta(center, value, 90) for value in accepted] if accepted else []
    series = [
        {'x': (item['top'] + item['bottom'] - 1) / 2, 'y': item['dominant_deg'] if item['supported'] else None}
        for item in profiles
    ]
    scale = read_scale(calibration)
    span = scale.calibrated_span(photo, roi.top, roi.bottom - 1) if scale else None
    return {
        'headline': 'Cross-roll skew map',
        'metrics': {
            'Supported bands': len(accepted),
            'Scanned bands': len(profiles),
            'Median direction (°)': quantize(center, 2) if center is not None else None,
            'Maximum departure (°)': quantize(max(map(abs, turns)), 2) if turns else None,
            'Median confidence': quantize(np.median(strength)) if strength else None,
        },
        'region': roi.payload(),
        'bands': profiles,
        'direction_percentiles_deg': percentiles(np.asarray(accepted)),
        'roll_span_mm': span,
        'overlays': overlays,
        'series': [{'label': 'Direction in degrees', 'points': series}],
    }
