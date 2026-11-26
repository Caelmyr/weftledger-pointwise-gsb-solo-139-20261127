import math

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage

from .calibration import read_scale
from .media import crop_photo, image_bytes, rgb_array
from .values import ClientError, bounded_integer, bounded_number, choice, distance, item_list, point, quantize


def shoelace(vertices):
    return abs(vertices[:, 0] @ np.roll(vertices[:, 1], -1) - vertices[:, 1] @ np.roll(vertices[:, 0], -1)) / 2


def valid_quad(photo, request):
    corners = item_list(request.get('points'), 'Swatch corners', 4, 4)
    xy = np.array([point(value, photo['width'], photo['height'], 'Swatch corner') for value in corners])
    edges = np.roll(xy, -1, axis=0) - xy
    ahead = np.roll(edges, -1, axis=0)
    cross = edges[:, 0] * ahead[:, 1] - edges[:, 1] * ahead[:, 0]
    if (np.linalg.norm(edges, axis=1) < 10).any() or shoelace(xy) < 200:
        raise ClientError('Choose four corners covering a larger swatch on the photograph.')
    if not np.all(cross > 0):
        raise ClientError('Mark the corners in clockwise order from the upper left.')
    return xy


def normalized_four_points(coords):
    center = coords.mean(axis=0)
    shifted = coords - center
    average = np.mean(np.linalg.norm(shifted, axis=1))
    factor = math.sqrt(2) / average
    matrix = np.array([[factor, 0, -factor * center[0]], [0, factor, -factor * center[1]], [0, 0, 1]])
    return shifted * factor, matrix


def projective_transform(source, target):
    source, source_m = normalized_four_points(source)
    target, target_m = normalized_four_points(target)
    rows = []
    for (u, v), (x, y) in zip(source, target):
        rows.extend([
            [u, v, 1, 0, 0, 0, -x * u, -x * v, -x],
            [0, 0, 0, u, v, 1, -y * u, -y * v, -y],
        ])
    _, singular, right = np.linalg.svd(rows)
    if singular[-1] < 1e-5:
        raise ClientError('Swatch corners are too close to a single line to rectify.')
    normalized = right[-1].reshape(3, 3)
    projected = np.linalg.inv(target_m) @ normalized @ source_m
    if abs(projected[2, 2]) < 1e-8:
        raise ClientError('Swatch corner placement is outside the supported viewing angle.')
    return projected / projected[2, 2]


def lifted_projection(matrix, column, row):
    z = matrix[2, 0] * column + matrix[2, 1] * row + matrix[2, 2]
    return (
        (matrix[0, 0] * column + matrix[0, 1] * row + matrix[0, 2]) / z,
        (matrix[1, 0] * column + matrix[1, 1] * row + matrix[1, 2]) / z,
    )


def crop_geometry(corners, width, height):
    a = max(0, int(np.floor(corners[:, 0].min())) - 2)
    b = max(0, int(np.floor(corners[:, 1].min())) - 2)
    c = min(width, int(np.ceil(corners[:, 0].max())) + 3)
    d = min(height, int(np.ceil(corners[:, 1].max())) + 3)
    return [a, b, c, d]


def swatch_perspective(photo, request, calibration):
    corners = valid_quad(photo, request)
    pixels = bounded_integer(request.get('width_px', 500), 'Rectified preview width', 80, 1600)
    scale = read_scale(calibration)
    width_guess = (distance(corners[0], corners[1]) + distance(corners[3], corners[2])) / 2
    height_guess = (distance(corners[0], corners[3]) + distance(corners[1], corners[2])) / 2
    width_known = request.get('width_mm')
    height_known = request.get('height_mm')
    if (width_known is None) != (height_known is None):
        raise ClientError('Enter both physical swatch dimensions, or leave both blank.')
    if width_known is not None:
        physical_w = bounded_number(width_known, 'Physical swatch width', 0.1, 10000)
        physical_h = bounded_number(height_known, 'Physical swatch height', 0.1, 10000)
        ratio = physical_h / physical_w
    else:
        physical_w, physical_h = None, None
        ratio = height_guess / width_guess
    rows = int(round(pixels * ratio))
    if not 40 <= rows <= 1800 or pixels * rows > 2_000_000:
        raise ClientError('Use a smaller output width or less extreme swatch aspect ratio.')
    target = np.array([[0, 0], [pixels - 1, 0], [pixels - 1, rows - 1], [0, rows - 1]])
    transform = projective_transform(target, corners)
    check = np.array([lifted_projection(transform, x, y) for x, y in target])
    error = float(np.max(np.linalg.norm(check - corners, axis=1)))
    grid = []
    for row in np.linspace(0, rows - 1, 5):
        for column in np.linspace(0, pixels - 1, 5):
            x, y = lifted_projection(transform, column, row)
            grid.append({
                'rectified': [quantize(column, 2), quantize(row, 2)],
                'original': [quantize(x, 3), quantize(y, 3)],
            })
    image_widths = None
    if scale:
        image_widths = [quantize(scale.length(a, b)) for a, b in zip(corners, np.roll(corners, -1, axis=0))]
    warnings = []
    if not physical_w:
        warnings.append('Aspect ratio was estimated from visible edges. Enter both dimensions for a true-size profile.')
    return {
        'headline': 'Rectified swatch',
        'metrics': {
            'Rectified width (px)': pixels,
            'Rectified height (px)': rows,
            'Confirmed width (mm)': physical_w,
            'Confirmed height (mm)': physical_h,
            'Corner reprojection (px)': quantize(error, 5),
            'Original quadrilateral area (px²)': quantize(shoelace(corners)),
        },
        'size': [pixels, rows],
        'frame': crop_geometry(corners, photo['width'], photo['height']),
        'transform': [list(row) for row in transform],
        'physical dimensions': [physical_w, physical_h] if physical_w else None,
        'source_corners': [list(xy) for xy in corners],
        'grid': grid,
        'sides_ruler_mm': image_widths,
        'warnings': warnings,
        'overlays': [{'type': 'line', 'points': [list(xy) for xy in np.vstack((corners, corners[0]))], 'label': 'Swatch corners'}],
    }


def rectify_image(store, photo, result, sampler='linear', grid='0'):
    mode = choice(sampler, 'Swatch sampling', ('nearest', 'linear', 'cubic'))
    crop = result['frame']
    pixels = rgb_array(crop_photo(store, photo, crop))
    width, height = result['size']
    matrix = np.asarray(result['transform'])
    yy, xx = np.indices((height, width), dtype=np.float32)
    x, y = lifted_projection(matrix, xx, yy)
    x -= crop[0]
    y -= crop[1]
    interpolation = {'nearest': 0, 'linear': 1, 'cubic': 3}[mode]
    layers = [
        ndimage.map_coordinates(pixels[..., index], [y, x], order=interpolation, mode='nearest')
        for index in range(pixels.shape[2])
    ]
    result_image = Image.fromarray(np.uint8(np.rint(np.clip(np.stack(layers, axis=2), 0, 1) * 255)))
    if grid == '1':
        draw = ImageDraw.Draw(result_image)
        for y_value in np.linspace(0, height - 1, 5):
            draw.line([(0, y_value), (width - 1, y_value)], fill='#dbe6ae', width=1)
        for x_value in np.linspace(0, width - 1, 5):
            draw.line([(x_value, 0), (x_value, height - 1)], fill='#dbe6ae', width=1)
    return image_bytes(result_image)


def rectify_point(store, photo, result, data):
    coords = point(data.get('point'), *result['size'], 'Rectified swatch point')
    x, y = lifted_projection(result['transform'] if isinstance(result['transform'], np.ndarray)
                             else np.array(result['transform']), *coords)
    ix = min(photo['width'] - 1, max(0, round(x)))
    iy = min(photo['height'] - 1, max(0, round(y)))
    rgb = list(crop_photo(store, photo, [ix, iy, ix + 1, iy + 1]).getpixel((0, 0)))
    physical = None
    if result['physical dimensions']:
        physical = [
            quantize(value * length / (count - 1), 3)
            for value, length, count in zip(coords, result['physical dimensions'], result['size'])
        ]
    return {
        'rectified': list(coords),
        'source': [quantize(x, 3), quantize(y, 3)],
        'rgb_nearest': rgb,
        'swatch_mm': physical,
    }
