from collections import Counter
from io import StringIO
import csv
import math

from PIL import Image, ImageDraw, ImageOps

from .cutroom import safe_csv
from .media import crop_photo
from .proof import fit_text, say, short_metric
from .values import ClientError, bounded_integer, choice, region

PALETTE = ('#d5f287', '#f4c583', '#a0e5ec', '#ef84a0', '#fff5da', '#b8a5f2')


def object_region(result, image_width, image_height, mode):
    extent = result.get('region') or result.get('first_region')
    if not extent or mode == 'full':
        return [0, 0, image_width, image_height]
    left, top, right, bottom = extent
    padding = max(0, math.ceil(min(right - left, bottom - top) * 0.12))
    return [
        max(0, left - padding), max(0, top - padding),
        min(image_width, right + padding), min(image_height, bottom + padding),
    ]


def transformed(position, region, output, origin):
    x, y = position
    return (
        origin[0] + (x - region.left) * output.width / region.width,
        origin[1] + (y - region.top) * output.height / region.height,
    )


def safe_anchor(position, size, min_x, min_y, max_x, max_y):
    x = max(min_x, min(max_x - 12, position[0]))
    y = max(min_y, min(max_y - 16, position[1]))
    if any(not math.isfinite(value) for value in (x, y)):
        return None
    return x, y


def draw_dashed(draw, start, end, shade, dash=7, gap=5, width=2):
    distance = math.hypot(end[0] - start[0], end[1] - start[1])
    if distance == 0:
        return
    steps = int(distance // (dash + gap)) + 1
    for index in range(steps):
        t0 = index * (dash + gap) / distance
        t1 = min(1.0, (index * (dash + gap) + dash) / distance)
        draw.line([(start[0] + (end[0] - start[0]) * t0, start[1] + (end[1] - start[1]) * t0),
                   (start[0] + (end[0] - start[0]) * t1, start[1] + (end[1] - start[1]) * t1)],
                  fill=shade, width=width)


def mark_overlay(draw, mark, shade, dimensions, region, origin, text=True):
    def xy(position):
        return transformed(position, region, dimensions, origin)

    shape = mark['type']
    name = mark.get('label', '')
    if shape == 'point':
        x, y = xy(mark['point'])
        anchor = (x + 7, y + 3)
        draw.ellipse([x - 5, y - 5, x + 5, y + 5], outline=shade, width=2)
        draw.line([(x - 7, y), (x + 7, y)], fill=shade, width=2)
        draw.line([(x, y - 7), (x, y + 7)], fill=shade, width=2)
    elif shape == 'line':
        points = [xy(position) for position in mark['points']]
        if len(points) < 2:
            return
        if mark.get('dashed'):
            for start, end in zip(points, points[1:]):
                draw_dashed(draw, start, end, shade)
        else:
            draw.line(points, fill=shade, width=3, joint='curve')
        anchor = (points[0][0] + 3, points[0][1] - 19)
    elif shape == 'polygon':
        points = [xy(position) for position in mark['points']]
        if len(points) < 3:
            return
        if mark.get('dashed'):
            for start, end in zip(points, points[1:] + points[:1]):
                draw_dashed(draw, start, end, shade)
        else:
            draw.line(points + points[:1], fill=shade, width=2, joint='curve')
        anchor = (points[0][0] + 3, points[0][1] - 19)
    elif shape == 'rect':
        x1, y1 = xy(mark['rect'][:2])
        x2, y2 = xy(mark['rect'][2:])
        if mark.get('dashed'):
            corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
            for start, end in zip(corners, corners[1:] + corners[:1]):
                draw_dashed(draw, start, end, shade)
        else:
            draw.rectangle([x1, y1, x2, y2], outline=shade, width=2)
        anchor = (x1 + 4, max(origin[1], y1 - 18))
    else:
        return
    if name and text:
        min_x, min_y = origin
        max_x, max_y = min_x + dimensions.width, min_y + dimensions.height
        point = safe_anchor(anchor, dimensions, min_x, min_y, max_x, max_y)
        if point is None:
            return
        sanitized = fit_text(draw, name, min(220, max_x - point[0]), 13)
        draw.text(point, sanitized, fill=shade, stroke_width=2, stroke_fill='#182a24')


def figure_header(draw, entry, photo, width):
    label = entry['label']
    hint = f'{entry["kind"].replace("-", " ").upper()} · {photo["label"]} · {photo["content_hash"][:12]}'
    say(draw, (27, 15), label, 26, '#f0f2dc', width - 54)
    say(draw, (28, 48), hint, 15, '#c5dace', width - 54)


def figure_footer(draw, result, x, y, width, cols):
    values = list(result.get('metrics', {}).items())[:12]
    for index, (key, value) in enumerate(values):
        first = x + (index % cols) * width
        second = y + (index // cols) * 36
        say(draw, (first, second), key, 12, '#245045', width - 20)
        say(draw, (first, second + 15), short_metric(value), 14, '#172e26', width - 20)


def annotated_figure(store, photo, entry, pad='sample', labels='1', maximum=1400):
    padding = choice(pad, 'Annotated crop', ('sample', 'full'))
    size = bounded_integer(maximum, 'Evidence image pixel bound', 480, 1800)
    result = entry['result']
    area = object_region(result, photo['width'], photo['height'], padding)
    roi = region(area, photo['width'], photo['height'], minimum=2)
    tile = crop_photo(store, photo, area)
    tile.thumbnail((size - 32, size - 32), Image.Resampling.LANCZOS)
    width = max(560, tile.width + 32)
    header = 77
    origin = ((width - tile.width) // 2, header + 12)
    metric_count = min(12, len(result.get('metrics', {})))
    columns = min(4, max(2, width // 250))
    rows = math.ceil(metric_count / columns)
    lower = origin[1] + tile.height + 16
    paper = Image.new('RGB', (width, lower + 25 + max(1, rows) * 36), '#edf1e4')
    draw = ImageDraw.Draw(paper)
    draw.rectangle([0, 0, width, header], fill='#1c3930')
    figure_header(draw, entry, photo, width)
    mark_canvas = tile.copy()
    overlay = ImageDraw.Draw(mark_canvas)
    names = {}
    for item in result.get('overlays', [])[:240]:
        if item.get('side', 'first') != 'first':
            continue
        group = item.get('label', item['type'])
        palette_index = names.setdefault(group, len(names)) % len(PALETTE)
        mark_overlay(overlay, item, PALETTE[palette_index], mark_canvas, roi, (0, 0), labels == '1')
    paper.paste(mark_canvas, origin)
    bounds = f'Original image box [{roi.left}, {roi.top}]–[{roi.right}, {roi.bottom}] px'
    say(draw, (17, lower - 6), bounds, 13, '#345749')
    figure_footer(draw, result, 17, lower + 19, (width - 34) // columns, columns)
    return paper


def analysis_csv(entry):
    output = StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(['Inspection', safe_csv(entry['label']), entry['kind']])
    for item in entry['result'].get('source', []):
        writer.writerow(['Photo', item['photo_id'], safe_csv(item['label']), item['asset'], item['ruler_revision']])
    writer.writerow([])
    writer.writerow(['Measurement', 'Value'])
    result = entry['result']
    for label, value in result.get('metrics', {}).items():
        writer.writerow([safe_csv(label), safe_csv(short_metric(value))])
    for trace in result.get('series', []):
        writer.writerow([])
        writer.writerow([safe_csv(trace['label']), 'Sample position', 'Value'])
        for point in trace['points']:
            writer.writerow(['', point['x'], point['y']])
    row_types = Counter(part['type'] for part in result.get('overlays', []))
    writer.writerow([])
    writer.writerow(['Visual annotations', sum(row_types.values())])
    for kind, count in row_types.items():
        writer.writerow([kind, count])
    return output.getvalue()
