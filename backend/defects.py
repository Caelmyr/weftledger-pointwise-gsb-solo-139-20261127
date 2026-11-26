import math

import numpy as np
from scipy import ndimage
from PIL import Image

from .calibration import read_scale
from .db import check_revision, get_defect, get_measurement, get_photo, identifier, log_event, now, pack
from .media import crop_photo, grayscale
from .values import ClientError, bounded_integer, bounded_number, choice, point, quantize, region, required_text, robust_spread

SEVERITIES = ('minor', 'major', 'critical')
STATES = ('new', 'confirmed', 'dismissed')
CATEGORIES = ('mark', 'missing-thread', 'foreign-fibre', 'stain', 'tear', 'hole', 'other')


def evidence_mask(gray, radius, polarity, strength, floor, close_gaps):
    reference = ndimage.gaussian_filter(gray, radius, mode='reflect')
    residual = gray - reference
    if polarity == 'dark':
        feature = -residual
    elif polarity == 'light':
        feature = residual
    else:
        feature = np.abs(residual)
    cutoff = max(floor, strength * robust_spread(residual))
    mask = feature > cutoff
    if close_gaps > 0:
        mask = ndimage.binary_closing(mask, iterations=close_gaps, border_value=0)
    return mask, residual, cutoff


def component_payload(mask, residual, labels, first, group, image_roi, calibration, photo):
    part = labels[group] == first
    coords = np.argwhere(part)
    area = len(coords)
    if area == 0:
        return None
    y_slice, x_slice = group
    absolute_y = coords[:, 0] + y_slice.start
    absolute_x = coords[:, 1] + x_slice.start
    left = x_slice.start + image_roi.left
    top = y_slice.start + image_roi.top
    right = x_slice.stop + image_roi.left
    bottom = y_slice.stop + image_roi.top
    component = residual[absolute_y, absolute_x]
    y_mean, x_mean = coords.mean(axis=0)
    width = right - left
    height = bottom - top
    shape = coords - np.array([y_mean, x_mean])
    if len(shape) > 2 and min(width, height) > 1:
        _, eigen = np.linalg.eigh(np.cov(shape.T))
        axis = math.degrees(math.atan2(eigen[0, -1], eigen[1, -1])) % 180
    else:
        axis = 90 if height > width else 0
    filled = ndimage.binary_fill_holes(part)
    border = part ^ ndimage.binary_erosion(part)
    touches = x_slice.start == 0 or y_slice.start == 0 or x_slice.stop == mask.shape[1] or y_slice.stop == mask.shape[0]
    average = float(np.mean(component))
    contrast = float(np.percentile(np.abs(component), 90))
    severity_score = min(1.0, contrast * 2.1 + math.log1p(area) / 35)
    perimeter = int(np.count_nonzero(border))
    scale = read_scale(calibration)
    return {
        'rect': [left, top, right, bottom],
        'center': [quantize(x_mean + left), quantize(y_mean + top)],
        'area_px': area,
        'area_mm2': quantize(area * scale.x_mm * scale.y_mm) if scale else None,
        'roll_span_mm': scale.calibrated_span(photo, top, bottom - 1) if scale else None,
        'width_px': width,
        'height_px': height,
        'angle_deg': quantize(axis, 2),
        'luminance_offset': quantize(average),
        'contrast_p90': quantize(contrast),
        'fill': quantize(area / (width * height)),
        'interior_holes_px': int(np.count_nonzero(filled) - area),
        'outline_pixels': perimeter,
        'truncated': bool(touches),
        'priority': quantize(severity_score),
    }


def anomaly_scan(store, photo, request, calibration):
    roi = region(request.get('region'), photo['width'], photo['height'], minimum=16, maximum_area=3_500_000)
    radius = bounded_number(request.get('background_px', 7.0), 'Background radius', 1.5, 48)
    polarity = choice(request.get('polarity', 'dark'), 'Contrast direction', ('dark', 'light', 'both'))
    strength = bounded_number(request.get('sensitivity', 4.1), 'Contrast filter', 0.8, 18)
    floor = bounded_number(request.get('contrast', 0.07), 'Minimum brightness difference', 0.005, 0.7)
    minimum_area = bounded_integer(request.get('area_px', 18), 'Minimum area', 1, roi.area)
    close_gaps = bounded_integer(request.get('close_gaps', 1), 'Bridge small gaps', 0, 3)
    include_fringe = request.get('include_fringe', True)
    gray = grayscale(crop_photo(store, photo, roi.payload()))
    mask, residual, cutoff = evidence_mask(gray, radius, polarity, strength, floor, close_gaps)
    labels, count = ndimage.label(mask, structure=np.ones((3, 3), dtype=np.int8))
    sizes = np.bincount(labels.ravel(), minlength=count + 1)
    groups = ndimage.find_objects(labels)
    candidates = []
    suppressed = 0
    for index in np.flatnonzero(sizes >= minimum_area):
        if index == 0:
            continue
        group = groups[index - 1]
        if group is None:
            continue
        ys, xs = group
        touches = xs.start == 0 or ys.start == 0 or xs.stop == mask.shape[1] or ys.stop == mask.shape[0]
        if touches and not include_fringe:
            suppressed += 1
            continue
        candidates.append((int(sizes[index]), index, group))
    candidates.sort(key=lambda item: (-item[0], item[2][0].start, item[2][1].start))
    found = []
    for _, index, group in candidates[:120]:
        item = component_payload(mask, residual, labels, index, group, roi, calibration, photo)
        if item:
            found.append(item)
    found.sort(key=lambda item: (-item['priority'], item['rect'][1], item['rect'][0]))
    for index, item in enumerate(found, 1):
        item['candidate'] = index
    return {
        'headline': 'Photo contrast candidates',
        'metrics': {
            'Listed regions': len(found),
            'Above size threshold': len(candidates),
            'Fringe regions omitted': suppressed,
            'Detected pixels': int(np.count_nonzero(mask)),
            'Contrast threshold': quantize(cutoff),
        },
        'region': roi.payload(),
        'components': found,
        'overlays': [{'type': 'rect', 'rect': roi.payload(), 'label': 'Search region'}] + [
            {'type': 'rect', 'rect': item['rect'], 'label': f'D{item["candidate"]}'} for item in found
        ],
        'warnings': ['Review the original photo before confirming an anomaly.'] if found else [],
    }


def register_defect(db, roll, photo, request, calibration):
    linked = request.get('measurement_id')
    box = request.get('region')
    if linked:
        measurement = get_measurement(db, linked, roll['id'], 'anomaly')
        if measurement['photo_id'] != photo['id']:
            raise ClientError('The candidate belongs to another photo.')
        parts = measurement['result']['components']
        if not parts:
            raise ClientError('No anomaly candidates were saved with this measurement.')
        candidate = bounded_integer(request.get('candidate'), 'Anomaly candidate number', 1, len(parts))
        box = parts[candidate - 1]['rect']
    marked = region(box, photo['width'], photo['height'], name='Defect box', minimum=2) if box is not None else None
    if not marked:
        raise ClientError('Mark a defect rectangle or use a saved contrast candidate.')
    scale = read_scale(calibration, required=True)
    a, b = scale.calibrated_span(photo, marked.top, marked.bottom)
    start = max(0, a)
    end = min(roll['length_mm'], b)
    if end <= start:
        raise ClientError('The defect is outside the physical roll.')
    label = required_text(request.get('label'), 'Defect label', 100)
    category = choice(request.get('category', 'mark'), 'Defect category', CATEGORIES)
    severity = choice(request.get('severity', 'major'), 'Defect severity', SEVERITIES)
    note = required_text(request.get('note'), 'Defect note', 1000, optional=True)
    count = db.execute('SELECT COUNT(*) FROM defects WHERE roll_id=?', (roll['id'],)).fetchone()[0]
    if count >= 1500:
        raise ClientError('This roll has reached the 1,500-defect limit.', 409)
    defect_id = identifier()
    recorded = now()
    db.execute(
        '''INSERT INTO defects(id,roll_id,photo_id,label,category,severity,state,rect,roll_start,
                        roll_end,source_measurement,note,created,updated)
           VALUES(?,?,?,?,?,?,'new',?,?,?,?,?,?,?)''',
        (defect_id, roll['id'], photo['id'], label, category, severity, pack(marked.payload()),
         start, end, linked, note, recorded, recorded),
    )
    log_event(db, roll['id'], defect_id, 'defect-marked', {
        'photo_id': photo['id'], 'label': label, 'range_mm': [start, end],
    })
    return get_defect(db, defect_id, roll['id'])


def defect_state(db, roll, defect_id, request):
    existing = get_defect(db, defect_id, roll['id'])
    check_revision(existing, request)
    state = choice(request.get('state', existing['state']), 'Defect state', STATES)
    severity = choice(request.get('severity', existing['severity']), 'Defect severity', SEVERITIES)
    category = choice(request.get('category', existing['category']), 'Defect category', CATEGORIES)
    note = required_text(request.get('note', existing['note']), 'Defect note', 1000, optional=True)
    label = required_text(request.get('label', existing['label']), 'Defect label', 100)
    db.execute(
        '''UPDATE defects SET state=?,severity=?,category=?,note=?,label=?,updated=?,revision=revision+1
           WHERE id=?''',
        (state, severity, category, note, label, now(), existing['id']),
    )
    log_event(db, roll['id'], defect_id, 'defect-reviewed', {
        'before': existing['state'], 'after': state, 'severity': severity, 'label': label,
    })
    return get_defect(db, defect_id, roll['id'])


def nearby_defects(db, roll, photo, request, calibration):
    coordinate = point(request.get('point'), photo['width'], photo['height'], 'Review point')
    radius = bounded_number(request.get('distance_mm', 35), 'Search distance', 0.01, roll['length_mm'])
    scale = read_scale(calibration, required=True)
    center = scale.roll_y(photo, coordinate[1])
    rows = db.execute(
        '''SELECT id FROM defects WHERE roll_id=? AND roll_end>=? AND roll_start<=?
             AND state!='dismissed' ORDER BY ABS((roll_start+roll_end)/2-?),updated DESC LIMIT 80''',
        (roll['id'], center - radius, center + radius, center),
    )
    matches = []
    for row in rows:
        defect = get_defect(db, row['id'], roll['id'])
        source = get_photo(db, defect['photo_id'], roll['id'])
        defect['photo_label'] = source['label']
        defect['distance_mm'] = quantize(max(defect['roll_start'] - center, center - defect['roll_end'], 0))
        defect['same_photo'] = source['id'] == photo['id']
        matches.append(defect)
    return {'position_mm': quantize(center), 'matches': matches}


def defect_crop(store, photo, defect, context=0.20):
    marked = region(defect['rect'], photo['width'], photo['height'], minimum=2)
    margin = math.ceil(max(marked.width, marked.height) * context)
    bounds = [
        max(0, marked.left - margin), max(0, marked.top - margin),
        min(photo['width'], marked.right + margin), min(photo['height'], marked.bottom + margin),
    ]
    image = crop_photo(store, photo, bounds)
    if max(image.size) > 1000:
        image.thumbnail((1000, 1000), Image.Resampling.LANCZOS)
    return image
