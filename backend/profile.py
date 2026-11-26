import math

import numpy as np
from scipy import ndimage

from .calibration import read_scale
from .media import crop_photo, rgb_array
from .signal import local_extrema, parabolic_peak, smooth
from .values import ClientError, bounded_integer, bounded_number, choice, item_list, point, quantize, robust_spread


def trace_centerline(points, limit):
    coordinates = np.asarray(points)
    lengths = np.linalg.norm(np.diff(coordinates, axis=0), axis=1)
    if np.any(lengths < 1):
        raise ClientError('Profile points need to be separated by at least one pixel.')
    cumulative = np.r_[0, np.cumsum(lengths)]
    positions = np.linspace(0, cumulative[-1], min(limit, math.ceil(cumulative[-1]) + 1))
    i = np.minimum(np.searchsorted(cumulative, positions, side='right') - 1, len(lengths) - 1)
    rate = (positions - cumulative[i]) / lengths[i]
    center = coordinates[i] + (coordinates[i + 1] - coordinates[i]) * rate[:, None]
    tangent = (coordinates[i + 1] - coordinates[i]) / lengths[i, None]
    normals = np.column_stack((-tangent[:, 1], tangent[:, 0]))
    return center, normals, positions, i, rate


def fixed_profile_crop(photo, coordinates, margin):
    maximum_x, maximum_y = np.ceil(np.max(coordinates, axis=0)).astype(int)
    minimum_x, minimum_y = np.floor(np.min(coordinates, axis=0)).astype(int)
    box = [
        max(0, minimum_x - margin - 2), max(0, minimum_y - margin - 2),
        min(photo['width'], maximum_x + margin + 3), min(photo['height'], maximum_y + margin + 3),
    ]
    if (box[2] - box[0]) * (box[3] - box[1]) > 6_000_000:
        raise ClientError('Use a shorter profile span to keep the requested image crop under six megapixels.')
    return box


def gather_profile(store, photo, path, normals, cross_width):
    box = fixed_profile_crop(photo, path, cross_width)
    raw = rgb_array(crop_photo(store, photo, box))
    x = np.repeat(path[:, 0:1], cross_width * 2 + 1, axis=1)
    y = np.repeat(path[:, 1:2], cross_width * 2 + 1, axis=1)
    spread = np.arange(-cross_width, cross_width + 1)
    x += normals[:, 0:1] * spread[None, :]
    y += normals[:, 1:2] * spread[None, :]
    valid = (x >= 0) & (x <= photo['width'] - 1) & (y >= 0) & (y <= photo['height'] - 1)
    photo_samples = []
    for index in range(raw.shape[2]):
        sampled = ndimage.map_coordinates(raw[..., index], [y - box[1], x - box[0]], order=1, mode='nearest')
        photo_samples.append(np.where(valid, sampled, np.nan))
    colors = np.stack(photo_samples, axis=2)
    return colors, valid


def physical_progress(points, px_len, segments, rate, scale):
    if not scale:
        return [None] * len(px_len)
    lengths = np.asarray([scale.length(a, b) for a, b in zip(points, points[1:])])
    accumulated = np.r_[0, np.cumsum(lengths)]
    return accumulated[segments] + rate * lengths[segments]


def transform_channel(sample, channel):
    if channel == 'luma':
        return sample @ [0.2126, 0.7152, 0.0722]
    if channel == 'red-green':
        return sample[..., 0] - sample[..., 1]
    if channel == 'blue-gold':
        return sample[..., 2] - (sample[..., 0] + sample[..., 1]) / 2
    return np.take(sample, {'red': 0, 'green': 1, 'blue': 2}[channel], axis=-1)


def statistic_values(colors, mode):
    if mode == 'mean':
        return np.nanmean(colors, axis=1)
    if mode == 'darkest':
        return np.nanpercentile(colors, 10, axis=1)
    if mode == 'lightest':
        return np.nanpercentile(colors, 90, axis=1)
    return np.nanmedian(colors, axis=1)


def selected_extrema(values, positions, path, mm_positions, prominence, preset):
    trend = smooth(values, min(7, len(values)))
    penalties = max(prominence, robust_spread(trend) * 0.48)
    choices = []
    for direction, sign in (('light', 1), ('dark', -1)):
        if preset not in ('both', direction):
            continue
        for near, strength in local_extrema(sign * trend, distance=4, prominence=penalties):
            exact = parabolic_peak(sign * trend, near)
            before = int(math.floor(exact))
            after = int(math.ceil(exact))
            ratio = exact - before
            xy = path[before] * (1 - ratio) + path[after] * ratio
            index = positions[before] * (1 - ratio) + positions[after] * ratio
            measure = (mm_positions[before] * (1 - ratio) + mm_positions[after] * ratio
                       if mm_positions[before] is not None else None)
            choices.append({
                'kind': direction, 'position_px': quantize(index), 'value': quantize(values[near]),
                'position_mm': quantize(measure) if measure is not None else None,
                'point': [quantize(value, 3) for value in xy],
                'prominence': quantize(strength, 5),
            })
    choices.sort(key=lambda entry: (-entry['prominence'], entry['position_px']))
    return sorted(choices[:50], key=lambda entry: entry['position_px'])


def construct_profile(store, photo, request, calibration):
    anchors = item_list(request.get('points'), 'Profile polyline', 2, 24)
    points = [point(xy, photo['width'], photo['height'], 'Profile control point') for xy in anchors]
    channel = choice(request.get('channel', 'luma'), 'Profile signal',
                     ('luma', 'red-green', 'blue-gold', 'red', 'green', 'blue'))
    mode = choice(request.get('statistic', 'median'), 'Across-width statistic', ('mean', 'median', 'darkest', 'lightest'))
    polarity = choice(request.get('polarity', 'both'), 'Mark prominent values', ('both', 'light', 'dark'))
    width = bounded_integer(request.get('half_width_px', 3), 'Profile half-width', 0, 55)
    points_limit = bounded_integer(request.get('sample_count', 800), 'Profile sample limit', 40, 1700)
    prominence = bounded_number(request.get('prominence', 0.05), 'Minimum peak prominence', 0.002, 0.8)
    path, orthogonal, positions, segments, rate = trace_centerline(points, points_limit)
    colors, supported = gather_profile(store, photo, path, orthogonal, width)
    values = statistic_values(transform_channel(colors, channel), mode)
    sizes = supported.sum(axis=1)
    scale = read_scale(calibration)
    mm_positions = physical_progress(points, positions, segments, rate, scale)
    extrema = selected_extrema(values, positions, path, mm_positions, prominence, polarity)
    report = []
    for index, value in enumerate(values):
        mm = mm_positions[index]
        coord = [quantize(item, 3) for item in path[index]]
        report.append({
            'px': quantize(positions[index], 4), 'mm': quantize(mm, 5) if mm is not None else None,
            'value': quantize(value, 6), 'supported_pixels': int(sizes[index]), 'photo_point': coord,
        })
    overlays = [{'type': 'line', 'points': points, 'label': 'Traced image profile'}]
    overlays.extend({'type': 'point', 'point': item['point'], 'label': item['kind'].capitalize()} for item in extrema)
    warnings = []
    if np.any(sizes < supported.shape[1]):
        warnings.append('Side samples beyond the source image were omitted.')
    return {
        'headline': 'Brightness and colour profile',
        'metrics': {
            'Profile length (px)': quantize(positions[-1]),
            'Profile length (mm)': quantize(mm_positions[-1]) if scale else None,
            'Reported samples': len(report),
            'Range (signal units)': quantize(np.max(values) - np.min(values)),
            'Prominent light peaks': sum(row['kind'] == 'light' for row in extrema),
            'Prominent dark peaks': sum(row['kind'] == 'dark' for row in extrema),
        },
        'signal': channel, 'aggregation': mode, 'source_polyline': points, 'points': report,
        'half_width_px': width, 'extrema': extrema, 'overlays': overlays, 'warnings': warnings,
        'series': [{'label': channel, 'points': [{'x': item['px'], 'y': item['value']} for item in report]}],
    }


def lookup_profile(store, photo, result, request):
    asked = bounded_number(request.get('position_px'), 'Distance along profile', 0, result['points'][-1]['px'])
    points = result['points']
    distance = np.asarray([sample['px'] for sample in points])
    selected = int(np.argmin(np.abs(distance - asked)))
    record = points[selected]
    x, y = record['photo_point']
    nearest = [
        max(0, min(photo['width'] - 1, round(x))),
        max(0, min(photo['height'] - 1, round(y))),
    ]
    px, py = nearest
    rgb = list(crop_photo(store, photo, [px, py, px + 1, py + 1]).getpixel((0, 0)))
    extrema = sorted(result['extrema'], key=lambda item: abs(item['position_px'] - asked))
    return {
        'requested_px': asked, 'sample': record, 'nearest_source_pixel': nearest,
        'rgb': rgb, 'closest_extrema': extrema[:2],
    }
