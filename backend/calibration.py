from dataclasses import dataclass
import math

import numpy as np

from .db import get_calibration, log_event, now, pack
from .values import ClientError, bounded_number, distance, item_list, mapping, point, quantize, required_text

MAX_RELATIVE_SPREAD = 0.22


@dataclass(frozen=True)
class Scale:
    x_mm: float
    y_mm: float
    error: float

    def length(self, first, second):
        return math.hypot((second[0] - first[0]) * self.x_mm, (second[1] - first[1]) * self.y_mm)

    def roll_y(self, photo, y):
        return photo['origin_mm'] + photo['direction'] * y * self.y_mm

    def calibrated_span(self, photo, top, bottom):
        values = sorted((self.roll_y(photo, top), self.roll_y(photo, bottom)))
        return [quantize(value) for value in values]


def calibration_entry(request, photo):
    label = required_text(request.get('label'), 'Ruler label', 100, optional=True) or 'Photo ruler'
    submitted = item_list(request.get('anchors'), 'Ruler segments', 1, 12)
    anchors = []
    for index, candidate in enumerate(submitted, 1):
        anchor = mapping(candidate, 'Ruler segment')
        first = point(anchor.get('first'), photo['width'], photo['height'], f'Ruler {index} start')
        second = point(anchor.get('second'), photo['width'], photo['height'], f'Ruler {index} end')
        if distance(first, second) < 4:
            raise ClientError(f'Ruler segment {index} must span at least four pixels.')
        anchors.append({
            'first': list(first),
            'second': list(second),
            'length_mm': bounded_number(anchor.get('length_mm'), f'Ruler {index} length', 0.02, 10000),
        })
    return label, anchors


def fit_calibration(anchors):
    deltas = np.array([
        [abs(entry['second'][0] - entry['first'][0]), abs(entry['second'][1] - entry['first'][1])]
        for entry in anchors
    ])
    known = np.array([entry['length_mm'] for entry in anchors])
    lengths = np.linalg.norm(deltas, axis=1)
    normalized = deltas / lengths[:, None]
    angular_span = float(np.ptp(normalized[:, 0] ** 2))
    if len(anchors) >= 2 and angular_span > 0.43:
        matrix = (deltas / known[:, None]) ** 2
        coefficients, _, rank, _ = np.linalg.lstsq(matrix, np.ones(len(anchors)), rcond=None)
        if rank != 2 or (coefficients <= 0).any():
            raise ClientError('The ruler lengths do not support one consistent X/Y scale.')
        x_mm, y_mm = np.sqrt(coefficients)
        mode = 'directional'
    else:
        x_mm = y_mm = float(np.median(known / lengths))
        mode = 'uniform'
    computed = np.linalg.norm(deltas * [x_mm, y_mm], axis=1)
    residual = np.abs(computed - known) / known
    error = float(np.max(residual))
    if error > MAX_RELATIVE_SPREAD:
        raise ClientError('The ruler segments disagree by more than 22%. Check their ends and lengths.')
    if max(x_mm, y_mm) / min(x_mm, y_mm) > 5:
        raise ClientError('The fitted X and Y scales differ by more than 5×.')
    labels = []
    for length, target, prediction in zip(lengths, known, computed):
        labels.append({
            'pixels': quantize(length),
            'reference_mm': quantize(target),
            'measured_mm': quantize(prediction),
            'residual_mm': quantize(prediction - target),
        })
    return {
        'mode': mode,
        'x_mm_per_px': quantize(x_mm, 9),
        'y_mm_per_px': quantize(y_mm, 9),
        'relative_error': quantize(error, 8),
        'segments': labels,
        'total_anchor_count': len(anchors),
    }


def save_calibration(db, photo, request):
    label, anchors = calibration_entry(request, photo)
    fit = fit_calibration(anchors)
    previous = get_calibration(db, photo['id'])
    expected = request.get('revision', 0)
    actual = previous['revision'] if previous else 0
    if not isinstance(expected, int) or isinstance(expected, bool) or expected != actual:
        raise ClientError('The photo scale changed. Reload it and try again.', 409)
    db.execute(
        '''INSERT INTO calibrations(photo_id,label,anchors,model,revision,updated) VALUES(?,?,?,?,?,?)
           ON CONFLICT(photo_id) DO UPDATE SET label=excluded.label,anchors=excluded.anchors,
                model=excluded.model,revision=excluded.revision,updated=excluded.updated''',
        (photo['id'], label, pack(anchors), pack(fit), actual + 1, now()),
    )
    log_event(db, photo['roll_id'], photo['id'], 'photo-calibrated', {
        'scale_revision': actual + 1,
        'x_mm_per_px': fit['x_mm_per_px'],
        'y_mm_per_px': fit['y_mm_per_px'],
    })
    return get_calibration(db, photo['id'])


def read_scale(calibration, required=False):
    if calibration is None:
        if required:
            raise ClientError('Calibrate this photograph before assigning millimetre positions.', 409)
        return None
    model = calibration['model']
    return Scale(model['x_mm_per_px'], model['y_mm_per_px'], model['relative_error'])


def physical_points(photo, request, calibration):
    anchors = item_list(request.get('points'), 'Trace points', 2, 32)
    points = [
        point(value, photo['width'], photo['height'], f'Trace point {index}')
        for index, value in enumerate(anchors, 1)
    ]
    scale = read_scale(calibration)
    segments = []
    total_px = total_mm = 0.0
    previous = points[0]
    for current in points[1:]:
        px = distance(previous, current)
        mm = scale.length(previous, current) if scale else None
        total_px += px
        if mm is not None:
            total_mm += mm
        segments.append({
            'start': list(previous),
            'end': list(current),
            'length_px': quantize(px),
            'length_mm': quantize(mm) if mm is not None else None,
        })
        previous = current
    projection = sorted(scale.roll_y(photo, xy[1]) for xy in points) if scale else None
    return {
        'headline': 'Traced route',
        'metrics': {
            'Total traced pixels': quantize(total_px),
            'Total length (mm)': quantize(total_mm) if scale else None,
            'Ruler uncertainty (mm)': quantize(total_mm * scale.error) if scale else None,
            'Segment count': len(segments),
        },
        'segments': segments,
        'roll_span_mm': [quantize(projection[0]), quantize(projection[-1])] if projection else None,
        'overlays': [{'type': 'line', 'points': [list(xy) for xy in points], 'label': 'Trace'}],
    }
