"""Cross-photo merging of confirmed broken-warp (missing-thread) marks.

Two photos of the same roll can record the same physical broken warp. A saved
registration gives a translation between the original pixels of two photos;
this module only accepts a cross-photo continuation when both aligned original
pixels show the same thread signature (a dark gap in the weave). A stretch that
no member photo captured is never counted, and good cloth that merely looks
dark in one frame cannot bridge into a mark seen in the other.
"""
import math
from dataclasses import dataclass, field

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage

from .db import list_defects, list_measurements, list_photos
from .media import crop_photo, grayscale
from .values import ClientError, bounded_number, choice, pearson, quantize, region

WARP_CATEGORY = 'missing-thread'
POLICIES = ('longest-mark', 'mutual-evidence')
THREAD_HALF_WIDTH = 2          # pixels sampled each side of the candidate thread
THREAD_MIN_SAMPLES = 14
DARK_LINE_FLOOR = 0.035        # minimum local contrast that still reads as a missing thread
THREAD_CORRELATION_FLOOR = 0.30
DARK_FRACTION_FLOOR = 0.55
MERGE_GAP_MM_DEFAULT = 2.0
MAX_UNSEEN_GAP_MM_DEFAULT = 150.0
MAX_EVIDENCE_SAMPLES = 400


@dataclass
class Segment:
    defect: dict
    photo_id: str
    rect: list
    start_mm: float
    end_mm: float
    length_mm: float
    canvas_x: float
    canvas_top: float
    canvas_bottom: float
    edges: list = field(default_factory=list)          # registration ids touching this photo
    merged_within_photo: list = field(default_factory=list)


def warp_policy(request):
    return choice(request.get('policy', 'longest-mark'), 'Merge policy', POLICIES)


def merge_settings(request):
    gap = bounded_number(request.get('merge_gap_mm', MERGE_GAP_MM_DEFAULT), 'Same-photo join gap',
                         0.0, 50.0)
    unseen = bounded_number(request.get('max_unseen_gap_mm', MAX_UNSEEN_GAP_MM_DEFAULT),
                            'Maximum unphotographed bridge', 0.0, 5000.0)
    return {'merge_gap_mm': gap, 'max_unseen_gap_mm': unseen}


def photo_canvas_placement(registrations, photo_id):
    """Canvas translation of a photo; the first photo in a pair sits at (0, 0)."""
    for entry in registrations:
        if entry['photo_id'] == photo_id:
            return 0, 0
        if entry['other_id'] == photo_id:
            dx, dy = entry['result']['translation']
            return int(dx), int(dy)
    return 0, 0


def placement_of(registration, photo_id):
    return next(item for item in registration['result']['placements']
                if item['photo_id'] == photo_id)


def build_segments(db, roll, store):
    """Turn every confirmed missing-thread defect into a canvas-space segment."""
    del store
    defects = [row for row in list_defects(db, roll['id'], 'confirmed')
               if row['category'] == WARP_CATEGORY]
    photos = {row['id']: row for row in list_photos(db, roll['id'])}
    registrations = [
        entry for entry in list_measurements(db, roll['id'], 'registration')
        if entry.get('result', {}).get('translation')
    ]
    pair_index = {}
    for entry in registrations:
        pair_index.setdefault(entry['photo_id'], []).append(entry['id'])
        if entry['other_id']:
            pair_index.setdefault(entry['other_id'], []).append(entry['id'])
    segments = []
    skipped = []
    for defect in defects:
        photo = photos.get(defect['photo_id'])
        if photo is None:
            skipped.append({'defect_id': defect['id'], 'reason': 'source photo missing'})
            continue
        box = region(defect['rect'], photo['width'], photo['height'], name='Warp mark', minimum=2)
        dx, dy = photo_canvas_placement(registrations, photo['id'])
        segments.append(Segment(
            defect=defect, photo_id=photo['id'], rect=box.payload(),
            start_mm=float(defect['roll_start']), end_mm=float(defect['roll_end']),
            length_mm=float(defect['roll_end'] - defect['roll_start']),
            canvas_x=(box.left + box.right - 1) / 2 + dx,
            canvas_top=box.top + dy, canvas_bottom=box.bottom - 1 + dy,
            edges=sorted(pair_index.get(photo['id'], [])),
        ))
    return segments, registrations, skipped


class UnionFind:
    def __init__(self):
        self.parent = []

    def add(self):
        self.parent.append(len(self.parent))
        return len(self.parent) - 1

    def find(self, index):
        root = index
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[index] != root:
            self.parent[index], index = root, self.parent[index]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def within_photo_union(segments, settings):
    """Marks on one photo that trace the same warp column are one physical mark."""
    finder = UnionFind()
    for _ in segments:
        finder.add()
    grouped = {}
    for index, segment in enumerate(segments):
        grouped.setdefault(segment.photo_id, []).append(index)
    for indices in grouped.values():
        ordered = sorted(indices, key=lambda i: (segments[i].canvas_top, segments[i].canvas_bottom))
        for earlier, later in zip(ordered, ordered[1:]):
            a, b = segments[earlier], segments[later]
            column_gap = abs(a.canvas_x - b.canvas_x)
            roll_gap = b.start_mm - a.end_mm
            same_column = column_gap <= max(2.0, (a.rect[2] - a.rect[0]) * 0.75)
            if same_column and roll_gap <= settings['merge_gap_mm']:
                finder.union(earlier, later)
                a.merged_within_photo.append(b.defect['id'])
                b.merged_within_photo.append(a.defect['id'])
    return finder


def thread_window(store, photo, center_x, y0, y1):
    """Original-pixel grayscale window centred on a candidate warp column."""
    x = int(round(center_x))
    top = max(0, math.floor(y0))
    bottom = min(photo['height'], math.ceil(y1) + 1)
    left = max(0, x - THREAD_HALF_WIDTH - 4)
    right = min(photo['width'], x + THREAD_HALF_WIDTH + 5)
    if bottom - top < THREAD_MIN_SAMPLES or right - left < 2 * THREAD_HALF_WIDTH + 1:
        return None
    gray = grayscale(crop_photo(store, photo, [left, top, right, bottom]))
    return gray, x - left, top, bottom - top


def thread_reading(window):
    """Dark-gap contrast and weave correlation for one aligned thread window."""
    gray, center, _, height = window
    column = gray[:, max(0, center - THREAD_HALF_WIDTH):center + THREAD_HALF_WIDTH + 1]
    core = np.median(column, axis=1)
    reference = ndimage.gaussian_filter(gray, 5.0, mode='reflect')
    reference_column = reference[:, center]
    contrast = float(np.median(reference_column - core))
    dark_fraction = float(np.mean(core < reference_column - DARK_LINE_FLOOR))
    profile = core - ndimage.uniform_filter1d(core, size=9, mode='nearest')
    if len(profile) >= 8 and np.std(profile) > 1e-9:
        autocorr = pearson(profile[:-3], profile[3:])
    else:
        autocorr = None
    # A fully missing thread can read as a uniformly dark column: the absence of
    # a measurable weave signature is itself consistent with a broken warp.
    uniform_gap = bool(np.std(core) < 0.02 and contrast >= DARK_LINE_FLOOR)
    return {
        'contrast': quantize(contrast),
        'dark_fraction': quantize(dark_fraction),
        'weave_correlation': quantize(autocorr) if autocorr is not None else None,
        'uniform_gap': uniform_gap,
        'samples': int(height),
    }


def weave_supported(reading):
    correlation = reading['weave_correlation']
    if correlation is None:
        return reading['uniform_gap']
    return correlation >= THREAD_CORRELATION_FLOOR


def cross_photo_evidence(store, photos, registration, segment_a, segment_b, settings):
    """Require the same photographed thread on both aligned originals.

    Two geometries are accepted, both on original pixels:
    * overlap — both frames photographed the same rows and both show the gap;
    * seam — the broken warp is split at the frame boundary, so each original is
      sampled on its own side of the seam where its dark trace actually ends.
    A column mismatch, a clean thread on either side, or an unphotographed gap
    larger than the bridge limit all return a refused (or empty) reading.
    """
    place_a = placement_of(registration, segment_a.photo_id)
    place_b = placement_of(registration, segment_b.photo_id)
    common = registration['result'].get('common')
    if not common:
        return None
    c_left, c_top, c_right, c_bottom = common
    column_gap = abs(segment_a.canvas_x - segment_b.canvas_x)
    width_limit = max(2.0, (segment_a.rect[2] - segment_a.rect[0]) * 0.75,
                      (segment_b.rect[2] - segment_b.rect[0]) * 0.75)
    if column_gap > width_limit:
        return None
    unseen_gap = max(0.0, max(segment_a.start_mm, segment_b.start_mm)
                     - min(segment_a.end_mm, segment_b.end_mm))
    if unseen_gap > settings['max_unseen_gap_mm']:
        return None
    photo_a, photo_b = photos[segment_a.photo_id], photos[segment_b.photo_id]

    # Canvas rows where both photos show cloth and both marks coexist.
    overlap_top = max(segment_a.canvas_top, segment_b.canvas_top, c_top)
    overlap_bottom = min(segment_a.canvas_bottom, segment_b.canvas_bottom, c_bottom - 1)
    mode = 'overlap' if overlap_bottom - overlap_top + 1 >= THREAD_MIN_SAMPLES else 'seam'

    if mode == 'overlap':
        step = max(1, int((overlap_bottom - overlap_top + 1) // MAX_EVIDENCE_SAMPLES + 1))
        canvas_rows = np.arange(overlap_top, overlap_bottom + 1, step)
        rows_a = canvas_rows - place_a['dy']
        rows_b = canvas_rows - place_b['dy']
        valid = (rows_a >= 0) & (rows_a < photo_a['height']) & \
                (rows_b >= 0) & (rows_b < photo_b['height'])
        rows_a, rows_b, canvas_rows = rows_a[valid], rows_b[valid], canvas_rows[valid]
        if len(rows_a) < THREAD_MIN_SAMPLES:
            return None
        window_a = thread_window(store, photo_a, segment_a.canvas_x - place_a['dx'],
                                 rows_a[0], rows_a[-1])
        window_b = thread_window(store, photo_b, segment_b.canvas_x - place_b['dx'],
                                 rows_b[0], rows_b[-1])
        sampled_rows = [int(canvas_rows[0]), int(canvas_rows[-1])]
        sample_count = int(len(canvas_rows))
    else:
        # Frame seam: sample the final rows of the upper trace and the first rows
        # of the lower trace, each on the original that actually photographed it.
        upper, lower = sorted((segment_a, segment_b), key=lambda item: item.canvas_top)
        place_upper = place_a if upper is segment_a else place_b
        place_lower = place_b if upper is segment_a else place_a
        photo_upper = photo_a if upper is segment_a else photo_b
        photo_lower = photo_b if upper is segment_a else photo_b
        seam_bridge = lower.canvas_top - upper.canvas_bottom
        if seam_bridge > THREAD_MIN_SAMPLES:
            return None
        upper_end = min(photo_upper['height'] - 1,
                        max(upper.canvas_bottom, upper.canvas_top + THREAD_MIN_SAMPLES - 1) - place_upper['dy'])
        upper_start = max(0, upper_end - THREAD_MIN_SAMPLES + 1)
        lower_start = max(0, lower.canvas_top - place_lower['dy'])
        lower_end = min(photo_lower['height'] - 1, lower_start + THREAD_MIN_SAMPLES - 1)
        if lower_end - lower_start + 1 < THREAD_MIN_SAMPLES or \
                upper_end - upper_start + 1 < THREAD_MIN_SAMPLES:
            return None
        window_a = thread_window(store, photo_upper, upper.canvas_x - place_upper['dx'],
                                 upper_start, upper_end)
        window_b = thread_window(store, photo_lower, lower.canvas_x - place_lower['dx'],
                                 lower_start, lower_end)
        sampled_rows = [int(upper.canvas_bottom), int(lower.canvas_top)]
        sample_count = (upper_end - upper_start + 1) + (lower_end - lower_start + 1)

    if window_a is None or window_b is None:
        return None
    reading_a = thread_reading(window_a)
    reading_b = thread_reading(window_b)
    # Both aligned originals must show a dark missing-thread gap. A clean, bright
    # thread on either side breaks the continuation even if the other is marked.
    dark_line = (reading_a['contrast'] >= DARK_LINE_FLOOR and reading_a['dark_fraction'] >= DARK_FRACTION_FLOOR
                 and reading_b['contrast'] >= DARK_LINE_FLOOR and reading_b['dark_fraction'] >= DARK_FRACTION_FLOOR)
    weave_match = weave_supported(reading_a) and weave_supported(reading_b)
    return {
        'registration_id': registration['id'],
        'photo_a': segment_a.photo_id, 'photo_b': segment_b.photo_id,
        'canvas_rows': sampled_rows,
        'mode': mode,
        'sample_count': sample_count,
        'thread_a': reading_a, 'thread_b': reading_b,
        'column_gap_px': quantize(column_gap),
        'unseen_gap_mm': quantize(unseen_gap),
        'dark_line_supported': bool(dark_line), 'weave_supported': bool(weave_match),
        'accepted': bool(dark_line and weave_match),
    }


def observed_intervals(segments, roll_length):
    """Union of roll intervals actually photographed by the member marks."""
    intervals = sorted((max(0.0, item.start_mm), min(roll_length, item.end_mm)) for item in segments)
    merged = []
    for start, end in intervals:
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def interval_length(intervals):
    return sum(end - start for start, end in intervals)


def group_record(roll, store, members, registrations, photos, settings, policy):
    members = sorted(members, key=lambda item: (item.photo_id, item.canvas_top))
    intervals = observed_intervals(members, roll['length_mm'])
    observed_start = intervals[0][0]
    observed_end = max(end for _, end in intervals)
    observed_length = interval_length(intervals)
    unseen_gap = max(
        (later[0] - earlier[1] for earlier, later in zip(intervals, intervals[1:])),
        default=0.0,
    )
    evidence = []
    cross_edges = []
    # Canvas length of each member's trace that sits inside a verified overlap.
    mutual_canvas_length = {item.defect['id']: 0.0 for item in members}
    for index, a in enumerate(members):
        for b in members[index + 1:]:
            if a.photo_id == b.photo_id:
                continue
            shared = sorted(set(a.edges) & set(b.edges))
            for registration_id in shared:
                registration = next(item for item in registrations if item['id'] == registration_id)
                reading = cross_photo_evidence(store, photos, registration, a, b, settings)
                if reading:
                    evidence.append(reading)
                    if reading['accepted'] and reading['mode'] == 'overlap':
                        cross_edges.append((a, b))
                        shared_top = max(a.canvas_top, b.canvas_top)
                        shared_bottom = min(a.canvas_bottom, b.canvas_bottom)
                        shared_length = max(0.0, shared_bottom - shared_top + 1)
                        mutual_canvas_length[a.defect['id']] += shared_length
                        mutual_canvas_length[b.defect['id']] += shared_length
                    elif reading['accepted']:
                        cross_edges.append((a, b))
    supported = bool(cross_edges)
    # A trace is dual-evidenced when a meaningful span of its own pixels was
    # verified inside a real two-photo overlap. A seam-only continuation, where
    # the two frames merely abut, does not make either side dual-evidenced.
    mutual_ids = {
        defect_id for defect_id, length in mutual_canvas_length.items()
        if length >= THREAD_MIN_SAMPLES
    }

    # The grouping is identical under both policies; only the trace that speaks
    # for the physical warp changes: longest photographed mark vs. dual evidence.
    order = {item.defect['id']: position for position, item in enumerate(members)}
    # Fraction of each trace that was verified inside a real two-photo overlap.
    mutual_fraction = {
        defect_id: mutual_canvas_length[defect_id]
        / max(1.0, next(item.canvas_bottom - item.canvas_top + 1
                        for item in members if item.defect['id'] == defect_id))
        for defect_id in mutual_canvas_length
    }
    if policy == 'mutual-evidence':
        def representative_key(item):
            return (int(item.defect['id'] in mutual_ids),
                    mutual_fraction[item.defect['id']], item.length_mm,
                    -order[item.defect['id']])
    else:
        def representative_key(item):
            return (item.length_mm, -order[item.defect['id']])
    representative = max(members, key=representative_key)

    severity_rank = {'minor': 0, 'major': 1, 'critical': 2}
    severity = max((item.defect['severity'] for item in members),
                   key=lambda value: severity_rank[value])
    labels = [item.defect['label'] for item in members]
    label = representative.defect['label'] if len(set(labels)) == 1 else \
        f'Broken warp merge ({len(members)} marks)'
    payload_members = []
    for item in members:
        own_intervals = observed_intervals([item], roll['length_mm'])
        payload_members.append({
            'defect_id': item.defect['id'],
            'photo_id': item.photo_id,
            'photo_label': photos[item.photo_id]['label'],
            'label': item.defect['label'],
            'severity': item.defect['severity'],
            'rect': item.rect,
            'roll_interval_mm': [quantize(item.start_mm), quantize(item.end_mm)],
            'mark_length_mm': quantize(item.length_mm),
            'observed_length_mm': quantize(interval_length(own_intervals)),
            'role': 'representative' if item is representative else 'supporting',
            'mutual_evidence': item.defect['id'] in mutual_ids,
            'within_photo_merges': item.merged_within_photo,
        })
    return {
        'label': label,
        'policy': policy,
        'basis': 'cross-photo thread evidence' if supported else 'single-photo mark',
        'member_count': len(members),
        'severity': severity,
        'observed_start': quantize(observed_start),
        'observed_end': quantize(observed_end),
        'observed_length_mm': quantize(observed_length),
        'unseen_gap_mm': quantize(unseen_gap),
        'bridgeable': unseen_gap <= settings['max_unseen_gap_mm'],
        'representative_defect': representative.defect['id'],
        'representative_photo_id': representative.photo_id,
        'members': payload_members,
        'evidence': evidence,
        'supported_cross_photo': supported,
    }


def merge_preview(db, roll, store, request):
    settings = merge_settings(request)
    policy = warp_policy(request)
    segments, registrations, skipped = build_segments(db, roll, store)
    photos = {row['id']: row for row in list_photos(db, roll['id'])}
    finder = within_photo_union(segments, settings)

    # Cross-photo unions, each gated on aligned original-pixel thread evidence.
    rejected = []
    for index, segment in enumerate(segments):
        for other_index in range(index + 1, len(segments)):
            other = segments[other_index]
            if other.photo_id == segment.photo_id:
                continue
            shared = sorted(set(segment.edges) & set(other.edges))
            for registration_id in shared:
                registration = next(item for item in registrations if item['id'] == registration_id)
                reading = cross_photo_evidence(store, photos, registration, segment, other, settings)
                if reading is None:
                    continue
                if reading['accepted']:
                    finder.union(index, other_index)
                else:
                    rejected.append({
                        'defects': [segment.defect['id'], other.defect['id']],
                        'photos': [segment.photo_id, other.photo_id],
                        'registration_id': registration_id,
                        'reason': 'Aligned originals do not both show the same missing-thread gap.',
                        'reading': reading,
                    })

    clusters = {}
    for index, segment in enumerate(segments):
        clusters.setdefault(finder.find(index), []).append(segment)

    groups = []
    standalone = []
    for members in clusters.values():
        if len(members) == 1 and not members[0].merged_within_photo:
            standalone.append(members[0].defect['id'])
            continue
        groups.append(group_record(roll, store, members, registrations, photos, settings, policy))
    groups.sort(key=lambda item: (item['observed_start'], item['label']))
    return {
        'headline': 'Broken-warp merge preview',
        'policy': policy,
        'settings': settings,
        'metrics': {
            'Confirmed missing-thread marks': len(segments),
            'Physical warp groups': len(groups),
            'Standalone marks': len(standalone),
            'Rejected cross-photo joins': len(rejected),
            'Registrations used': len(registrations),
        },
        'groups': groups,
        'standalone_defect_ids': standalone,
        'rejected_joins': rejected,
        'skipped': skipped,
    }


def current_plan_revision(db, roll_id):
    row = db.execute(
        "SELECT COALESCE(MAX(revision),0) AS revision FROM warp_groups WHERE roll_id=? AND state='active'",
        (roll_id,),
    ).fetchone()
    return row['revision']


def adopt_groups(db, roll, store, request):
    from .db import now as stamp_now, replace_warp_groups

    policy = warp_policy(request)
    settings = merge_settings(request)
    revision = request.get('revision')
    if not isinstance(revision, int) or isinstance(revision, bool):
        raise ClientError('A revision is required to adopt a merge plan.')
    if revision != current_plan_revision(db, roll['id']):
        raise ClientError('The warp merge plan changed. Preview it again before adopting.', 409)
    preview = merge_preview(db, roll, store, {**request, 'policy': policy})
    saved, new_revision = replace_warp_groups(db, roll['id'], preview['groups'], stamp_now())
    return {
        'headline': 'Adopted broken-warp groups',
        'policy': policy,
        'settings': settings,
        'group_count': len(saved),
        'revision': new_revision,
        'groups': [
            {
                'id': group['id'], 'label': group['label'], 'policy': group['policy'],
                'basis': group['basis'], 'member_count': group['member_count'],
                'observed_start_mm': group['observed_start'], 'observed_end_mm': group['observed_end'],
                'observed_length_mm': group['observed_length_mm'],
                'representative_defect': group['representative_defect'],
                'members': group['members'],
            }
            for group in saved
        ],
    }


GROUP_COLOURS = ('#d97a4b', '#6fa8dc', '#8fbf5f', '#c27ad0', '#d9b14b', '#5fc0b4')


def evidence_figure(store, db, roll, group):
    """Draw every member trace on the registered canvas, highlighting the chosen one."""
    defects = {row['id']: row for row in list_defects(db, roll['id'])}
    photos = {row['id']: row for row in list_photos(db, roll['id'])}
    member_records = [(member, defects[member['defect_id']]) for member in group['members']
                      if member['defect_id'] in defects]
    involved = sorted({defect['photo_id'] for _, defect in member_records})
    registrations = [entry for entry in list_measurements(db, roll['id'], 'registration')
                     if entry.get('result', {}).get('translation')]
    if len(involved) < 2 or not registrations:
        # Single-photo group: render the one original with its boxes.
        photo_id = involved[0]
        photo = photos[photo_id]
        canvas = crop_photo(store, photo, [0, 0, photo['width'], photo['height']]).copy()
        draw = ImageDraw.Draw(canvas)
        for index, (_, defect) in enumerate(member_records):
            colour = GROUP_COLOURS[index % len(GROUP_COLOURS)]
            draw.rectangle(defect['rect'], outline=colour, width=3)
        canvas.thumbnail((1100, 1100), Image.Resampling.LANCZOS)
        return canvas

    registration = next(
        (entry for entry in registrations
         if {entry['photo_id'], entry['other_id']} >= set(involved[:2])),
        registrations[0],
    )
    result = registration['result']
    c_left, c_top, c_right, c_bottom = result['canvas']
    width, height = c_right - c_left, c_bottom - c_top
    shrink = min(1.0, 1500 / max(width, 1), 1100 / max(height, 1))
    paper = Image.new('RGB', (max(1, math.ceil(width * shrink)),
                              max(1, math.ceil(height * shrink))), '#172323')
    layers = []
    for placement in result['placements']:
        photo = photos[placement['photo_id']]
        layer = crop_photo(store, photo, [0, 0, photo['width'], photo['height']])
        layer = layer.resize((max(1, round(photo['width'] * shrink)),
                              max(1, round(photo['height'] * shrink))), Image.Resampling.LANCZOS)
        x = round((placement['dx'] - c_left) * shrink)
        y = round((placement['dy'] - c_top) * shrink)
        layers.append((placement['photo_id'], layer, x, y))
    paper.paste(layers[0][1], (layers[0][2], layers[0][3]))
    blended = paper.copy()
    paper.paste(layers[1][1], (layers[1][2], layers[1][3]))
    blended = Image.blend(blended, paper, 0.55)
    draw = ImageDraw.Draw(blended)
    placements = {item['photo_id']: item for item in result['placements']}
    for index, (member, defect) in enumerate(member_records):
        placement = placements[defect['photo_id']]
        left, top, right, bottom = defect['rect']
        box = [
            round((left + placement['dx'] - c_left) * shrink),
            round((top + placement['dy'] - c_top) * shrink),
            round((right + placement['dx'] - c_left) * shrink),
            round((bottom + placement['dy'] - c_top) * shrink),
        ]
        chosen = member['defect_id'] == group['representative_defect']
        colour = '#f4e36b' if chosen else GROUP_COLOURS[index % len(GROUP_COLOURS)]
        draw.rectangle(box, outline=colour, width=4 if chosen else 2)
        draw.line([(box[0], (box[1] + box[3]) // 2), (box[2], (box[1] + box[3]) // 2)],
                  fill=colour, width=2)
        caption = f'{"SELECTED " if chosen else ""}{photos[defect["photo_id"]]["label"]}'
        draw.text((box[0], max(0, box[1] - 14)), caption, fill=colour)
    return blended

