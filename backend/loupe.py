import math

import numpy as np
from PIL import Image, ImageDraw

from .calibration import read_scale
from .media import crop_photo, rgb_array
from .values import bounded_integer, bounded_number, choice, point, quantize

CHANNELS = ('original', 'luma', 'contrast')


def loupe_region(source, coords, size):
    x, y = coords
    a = max(0, math.floor(x) - size)
    b = max(0, math.floor(y) - size)
    c = min(source['width'], math.floor(x) + size + 1)
    d = min(source['height'], math.floor(y) + size + 1)
    return [a, b, c, d]


def sampled_rgb(center_value, color_channels):
    linear = np.asarray(center_value, dtype=float) / 255
    luminance = linear @ [0.2126, 0.7152, 0.0722]
    converted = color_channels * 255
    return {
        'rgb': list(center_value),
        'luminance': quantize(luminance, 4),
        'take_median_rgb': np.rint(np.median(converted, axis=(0, 1))).astype(int).tolist(),
        'min_rgb': np.floor(converted.min(axis=(0, 1))).astype(int).tolist(),
        'max_rgb': np.ceil(converted.max(axis=(0, 1))).astype(int).tolist(),
        'light_pct': quantize(np.mean(color_channels @ [0.2126, 0.7152, 0.0722] > 0.8) * 100, 2),
    }


def photo_point(store, source, calibration, data):
    x, y = point(data.get('point'), source['width'], source['height'], 'Photo position')
    radius = bounded_integer(data.get('radius_px', 10), 'Loupe neighborhood', 1, 70)
    box = loupe_region(source, (x, y), radius)
    original = crop_photo(store, source, box)
    offset = math.floor(x) - box[0], math.floor(y) - box[1]
    center_value = original.getpixel(offset)
    colors = sampled_rgb(center_value, rgb_array(original))
    scale = read_scale(calibration)
    return {
        'photo_id': source['id'],
        'asset': source['content_hash'],
        'original': [x, y],
        'nearest_pixel_floor': [math.floor(x), math.floor(y)],
        'box': box,
        'radius_px': radius,
        'roll_mm': quantize(scale.roll_y(source, y), 5) if scale else None,
        'width_mm': quantize((box[2] - box[0]) * scale.x_mm, 4) if scale else None,
        'height_mm': quantize((box[3] - box[1]) * scale.y_mm, 4) if scale else None,
        'calibration_revision': calibration['revision'] if scale else None,
        **colors,
    }


def recolour(image, style):
    if style == 'original':
        return image
    colors = rgb_array(image)
    original = colors @ np.array([0.2126, 0.7152, 0.0722])
    if style == 'contrast':
        low, high = np.percentile(original, [10, 90])
        if high - low > 0.01:
            original = np.clip((original - low) / (high - low), 0, 1)
    return Image.fromarray(np.rint(original * 255).astype(np.uint8)).convert('RGB')


def loupe_image(store, source, query):
    x = bounded_number(query.get('x'), 'Photo X', 0, source['width'] - 1)
    y = bounded_number(query.get('y'), 'Photo Y', 0, source['height'] - 1)
    radius = bounded_integer(query.get('radius', 11), 'Neighborhood radius', 1, 70)
    expand = bounded_integer(query.get('zoom', 10), 'Loupe zoom', 3, 24)
    style = choice(query.get('view', 'original'), 'Loupe rendering', CHANNELS)
    box = loupe_region(source, (x, y), radius)
    layer = recolour(crop_photo(store, source, box), style)
    ratio = min(expand, max(3, 770 // max(layer.width, layer.height)))
    frame_width, frame_height = layer.width * ratio, layer.height * ratio
    full = Image.new('RGB', (max(270, frame_width + 20), frame_height + 62), '#172e27')
    left = (full.width - frame_width) // 2
    top = 12
    full.paste(layer.resize((frame_width, frame_height), Image.Resampling.NEAREST), (left, top))
    draw = ImageDraw.Draw(full)
    if query.get('grid') == '1' and ratio >= 7:
        for index in range(layer.width):
            column = left + index * ratio
            draw.line((column, top, column, top + frame_height), fill='#6b8075')
        for index in range(layer.height):
            row = top + index * ratio
            draw.line((left, row, left + frame_width, row), fill='#6b8075')
    cell = (
        left + (math.floor(x) - box[0]) * ratio, top + (math.floor(y) - box[1]) * ratio
    )
    draw.rectangle([*cell, cell[0] + ratio - 1, cell[1] + ratio - 1], outline='#f5de8f', width=2)
    draw.text((13, frame_height + 28), f'Original ({x:.1f}, {y:.1f}) px · {ratio}×', fill='#ecf1e5')
    draw.text((13, frame_height + 45), f'{style.capitalize()} · source {source["content_hash"][:10]}', fill='#bbd1c5')
    return full
