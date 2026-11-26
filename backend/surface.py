import math
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage

from .calibration import read_scale
from .media import crop_photo, grayscale
from .values import (
    Region, bounded_integer, bounded_number, choice, percentiles, quantize, region, robust_spread,
)

MAX_RESIDUAL_PIXELS = 2_500_000
MAX_AREAS = 180
MARKS = ('pill', 'short fibre', 'long fibre')


@dataclass(frozen=True)
class ScanSettings:
    first_sigma: float
    last_sigma: float
    minimum_area: int
    max_area: int
    threshold: float
    polarity: str
    tiles: int
    margin: int


def settings(data, roi):
    first = bounded_number(data.get('min_radius', 1.4), 'Smallest fibre radius', 0.8, 15)
    last = bounded_number(data.get('max_radius', 5.0), 'Largest fibre radius', first, 25)
    minimum_area = bounded_integer(data.get('min_area', 7), 'Minimum mark pixels', 2, roi.area)
    maximum_area = bounded_integer(data.get('max_area', min(800, roi.area)), 'Maximum mark pixels', minimum_area, roi.area)
    threshold = bounded_number(data.get('contrast_floor', 0.045), 'Minimum mark response', 0.005, 0.5)
    polarity = choice(data.get('polarity', 'light'), 'Fibre response', ('light', 'dark'))
    tiles = bounded_integer(data.get('tiles', 6), 'Surface grid divisions', 2, 16)
    margin = bounded_integer(data.get('edge_margin', 3), 'Unreliable border (pixels)', 0, (min(roi.width, roi.height) - 1) // 4)
    return ScanSettings(first, last, minimum_area, maximum_area, threshold, polarity, tiles, margin)


def bandpass(gray, config):
    radii = np.geomspace(config.first_sigma, config.last_sigma, num=4)
    signature = np.zeros(gray.shape, dtype=np.float32)
    levels = np.zeros(gray.shape, dtype=np.uint8)
    polarity = 1 if config.polarity == 'light' else -1
    for level, radius in enumerate(radii):
        broad = ndimage.gaussian_filter(gray, radius * 2.0)
        sharp = ndimage.gaussian_filter(gray, radius * 0.60)
        response = polarity * (sharp - broad)
        update = response > signature
        signature[update] = response[update]
        levels[update] = level
    if config.margin:
        edge = config.margin
        signature[:edge, :] = 0
        signature[-edge:, :] = 0
        signature[:, :edge] = 0
        signature[:, -edge:] = 0
    return signature, levels, radii


def normalized_clusters(signature, config):
    positive = signature[signature > 0]
    median = float(np.median(positive)) if positive.size else 0.0
    spread = robust_spread(positive, median) if positive.size else 0.0
    minimum = max(config.threshold, median + 3.05 * spread)
    allowed = signature >= minimum
    mask = ndimage.binary_closing(allowed)
    structures, n = ndimage.label(mask, structure=np.ones((3, 3), dtype=np.uint8))
    sizes = np.bincount(structures.ravel(), minlength=n + 1)
    supports = ndimage.find_objects(structures)
    keep = (sizes >= config.minimum_area) & (sizes <= config.max_area)
    keep[0] = False
    admitted = np.flatnonzero(keep)
    fragments = int(np.count_nonzero(sizes[1:] < config.minimum_area))
    oversize = int(np.count_nonzero(sizes[1:] > config.max_area))
    return structures, admitted, supports, sizes, minimum, fragments, oversize


def shape_class(y, x):
    if len(x) <= 2:
        return 'pill', 0.0, 1.0
    centered = np.column_stack((x - x.mean(), y - y.mean()))
    matrix = (centered.T @ centered) / len(centered)
    magnitudes, directions = np.linalg.eigh(matrix)
    small, large = magnitudes
    angle = math.degrees(math.atan2(directions[1, -1], directions[0, -1])) % 180
    aspect = math.sqrt((large + 0.04) / (small + 0.04))
    if aspect < 1.9:
        return 'pill', angle, aspect
    if aspect < 4.0:
        return 'short fibre', angle, aspect
    return 'long fibre', angle, aspect


def summarize_cluster(base, amplitude, scales, radii, identified, slices, rect, scale):
    part = base[slices] == identified
    y, x = np.where(part)
    sy, sx = slices
    x = sx.start + x
    y = sy.start + y
    weights = np.maximum(0.001, amplitude[y, x])
    center = [x @ weights / weights.sum() + rect.left, y @ weights / weights.sum() + rect.top]
    category, angle, aspect = shape_class(y, x)
    lifted = float(np.median(weights))
    y_extents = [rect.top + sy.start, rect.top + sy.stop]
    x_extents = [rect.left + sx.start, rect.left + sx.stop]
    area_mm = len(x) * scale.x_mm * scale.y_mm if scale else None
    radius = float(np.median(radii[scales[y, x]]))
    return {
        'category': category,
        'region': [x_extents[0], y_extents[0], x_extents[1], y_extents[1]],
        'center': [quantize(value) for value in center],
        'angle_deg': quantize(angle, 2),
        'aspect': quantize(aspect, 3),
        'pixels': len(x),
        'area_mm2': quantize(area_mm, 6) if area_mm else None,
        'relative_contrast': quantize(lifted, 5),
        'radius_px': quantize(radius, 3),
        'area_weight': len(x) * lifted,
    }


def split_edges(length, n):
    return [round((step * length) / n) for step in range(n + 1)]


def grid_density(roi, response, marks, scale, size):
    x_edges = split_edges(response.shape[1], size)
    y_edges = split_edges(response.shape[0], size)
    cells = []
    for y_index, (top, end_y) in enumerate(zip(y_edges, y_edges[1:])):
        for x_index, (left, end_x) in enumerate(zip(x_edges, x_edges[1:])):
            if end_x == left or end_y == top:
                continue
            box = Region(roi.left + left, roi.top + top, roi.left + end_x, roi.top + end_y)
            match = [
                record for record in marks if
                box.left <= record['center'][0] < box.right and box.top <= record['center'][1] < box.bottom
            ]
            scores = response[top:end_y, left:end_x]
            counts = {name: sum(record['category'] == name for record in match) for name in MARKS}
            area_cm2 = box.area * scale.x_mm * scale.y_mm / 100 if scale else None
            cells.append({
                'row': y_index + 1,
                'column': x_index + 1,
                'rect': box.payload(),
                'count': len(match),
                'pills': counts['pill'],
                'types': counts,
                'weight': quantize(sum(item['area_weight'] for item in match) / box.area, 6),
                'per_cm2': quantize(len(match) / area_cm2, 3) if area_cm2 else None,
                'response_percentiles': percentiles(scores.ravel(), (50, 90, 99)),
            })
    return cells


def fibre_angle(marks):
    strands = [entry for entry in marks if entry['category'] != 'pill']
    if not strands:
        return {'angle_deg': None, 'concentration': None, 'fibres': 0}
    doubled = np.radians([entry['angle_deg'] * 2 for entry in strands])
    strength = np.asarray([entry['area_weight'] for entry in strands])
    resultant = np.sum(np.exp(1j * doubled) * strength)
    return {
        'angle_deg': quantize(np.degrees(np.angle(resultant)) / 2 % 180, 2),
        'concentration': quantize(abs(resultant) / strength.sum(), 3),
        'fibres': len(strands),
    }


def surface_scan(store, photo, request, calibration):
    roi = region(request.get('region'), photo['width'], photo['height'],
                 name='Surface sample', minimum=24, maximum_area=MAX_RESIDUAL_PIXELS)
    config = settings(request, roi)
    gray = grayscale(crop_photo(store, photo, roi.payload()))
    response, levels, radii = bandpass(gray, config)
    objects, retained, groups, sizes, minimum, small, big = normalized_clusters(response, config)
    scale = read_scale(calibration)
    ordered = sorted(retained, key=lambda index: (-sizes[index], index))
    metrics_rows = [
        summarize_cluster(objects, response, levels, radii, int(label), groups[label - 1], roi, scale)
        for label in ordered[:MAX_AREAS]
    ]
    metrics_rows.sort(key=lambda item: (-item['area_weight'], item['center'][1], item['center'][0]))
    for index, item in enumerate(metrics_rows, 1):
        item['mark'] = index
        item['area_weight'] = quantize(item['area_weight'], 5)
    tiles = grid_density(roi, response, metrics_rows, scale, config.tiles)
    count = len(retained)
    display = len(metrics_rows)
    angle = fibre_angle(metrics_rows)
    sampled_area = (roi.width - 2 * config.margin) * (roi.height - 2 * config.margin)
    area_cm2 = sampled_area * scale.x_mm * scale.y_mm / 100 if scale else None
    tile_max = max((cell['weight'] for cell in tiles), default=0)
    warnings = []
    if display < count:
        warnings.append('The overlay and grid show the 180 largest marks. The total includes smaller accepted marks.')
    if area_cm2 is None:
        warnings.append('Apply a ruler to report marks per square centimetre.')
    if not metrics_rows:
        warnings.append('No features passed the selected scale, contrast and size limits.')
    return {
        'headline': 'Surface pills and protruding fibres',
        'metrics': {
            'Accepted marks': count,
            'Listed marks': display,
            'Listed pills': sum(record['category'] == 'pill' for record in metrics_rows),
            'Marks per cm²': quantize(count / area_cm2, 3) if area_cm2 else None,
            'Dominant fibre angle (°)': angle['angle_deg'],
            'Maximum tile contrast load': tile_max,
            'Effective response threshold': quantize(minimum),
        },
        'region': roi.payload(),
        'marks': metrics_rows,
        'grid': tiles,
        'direction': angle,
        'rejected': {'too_small': small, 'too_large': big},
        'grid_divisions': config.tiles,
        'warnings': warnings,
        'overlays': [
            {'type': 'rect', 'rect': roi.payload(), 'label': 'Surface inspection'}
        ] + [
            {'type': 'rect', 'rect': record['region'], 'label': str(record['mark'])}
            for record in metrics_rows[:60]
        ],
    }


def load_colour(weight, max_load):
    proportion = max(0, min(1, weight / max_load))
    return (244, round(195 - proportion * 102), round(71 - proportion * 17), round(28 + proportion * 116))


def surface_map(store, photo, reading, style):
    style = choice(style, 'Surface map mode', ('count', 'contrast', 'pill'))
    photo_region = reading['region']
    image = crop_photo(store, photo, photo_region)
    image.thumbnail((1250, 1050), Image.Resampling.LANCZOS)
    layer = Image.new('RGBA', image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    width, height = photo_region[2] - photo_region[0], photo_region[3] - photo_region[1]
    sx, sy = image.width / width, image.height / height
    key = {'count': 'count', 'contrast': 'weight', 'pill': 'pills'}[style]
    limit = max((cell[key] for cell in reading['grid']), default=0.001) or 0.001
    for cell in reading['grid']:
        a, b, c, d = cell['rect']
        box = ((a - photo_region[0]) * sx, (b - photo_region[1]) * sy,
               (c - photo_region[0]) * sx, (d - photo_region[1]) * sy)
        draw.rectangle(box, fill=load_colour(cell[key], limit), outline='#f3ecda')
        if box[2] - box[0] > 45 and box[3] - box[1] > 30:
            value = f'{cell[key]:.3g}' if style == 'contrast' else str(cell[key])
            draw.text((box[0] + 5, box[1] + 5), value, fill='#172a25')
    return Image.alpha_composite(image.convert('RGBA'), layer).convert('RGB')
