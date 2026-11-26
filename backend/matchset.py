"""Continuous pattern-match sets ("对花套裁").

A match set joins two to four draft cut tickets in seam order.  The ticket
``start_mm``/``end_mm`` values are search windows; the actual picked span has
length ``demand_mm + 2 * margin_mm``.  Consecutive picks share one knife cut,
so the whole gang is described by its first start position.  The trial
planner is side-effect free; adopting a plan persists the picked positions in
``cut_sets`` / ``cut_set_members`` and issuing any member issues the whole
set atomically.
"""

import math

from .cutroom import EPSILON, blockers, free_ranges, merge_ranges
from .db import get_ticket, identifier, log_event, now, pack
from .pattern import pattern_source
from .values import ClientError, bounded_number, item_list, quantize

MIN_MEMBERS = 2
MAX_MEMBERS = 4

# Keys accepted for the ordered ticket selection.  ``ticket_ids`` is canonical.
ID_KEYS = ('ticket_ids', 'cut_ids', 'ids', 'tickets', 'cuts', 'ticket_order', 'order',
           'ordered_ids', 'seam_order', 'seam_order_ids')
TOLERANCE_KEYS = (
    'tolerance_mm', 'seam_tolerance_mm', 'match_tolerance_mm', 'pattern_tolerance_mm',
    'max_mismatch_mm', 'max_error_mm', 'max_flower_difference_mm', 'flower_tolerance_mm',
    'max_difference_mm', 'seam_limit_mm', 'allowed_difference_mm', 'limit_mm', 'tolerance',
)
CHOICE_KEYS = ('choose', 'version', 'strategy', 'pick', 'select', 'plan_choice', 'choice', 'prefer')
BASE_KEYS = ('base_start_mm', 'gang_start_mm', 'start_mm', 'first_start_mm', 'at_mm',
             'base_start', 'gang_start', 'start', 'x_mm', 'x')
NESTED_PLAN_KEYS = ('plan', 'arrangement', 'layout', 'option', 'selected_plan', 'chosen', 'match_plan')


def first_present(payload, keys):
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return None


def phase_offset(position_mm, reference):
    """Signed offset from the nearest read motif, mirroring pattern_window."""
    repeat = reference['repeat_mm']
    phase = reference['phase_mm']
    return (position_mm - phase + repeat / 2) % repeat - repeat / 2


def backward_gap(position_mm, reference):
    """Distance back to the nearest motif at or before ``position_mm``."""
    return (position_mm - reference['phase_mm']) % reference['repeat_mm']


def forward_gap(position_mm, reference):
    repeat = reference['repeat_mm']
    gap = backward_gap(position_mm, reference)
    return 0.0 if gap <= EPSILON else repeat - gap


def seam_reading(cut_mm, left_ticket, left_ref, right_ticket, right_ref):
    """All plausible flower-position comparisons for one shared knife cut.

    The canonical ``difference_mm`` reads both designated original-photo
    repeats at the shared cut coordinate (the same knife drop).  Finished-edge
    and directional-gap variants are included as diagnostics.
    """
    left_offset = phase_offset(cut_mm, left_ref)
    right_offset = phase_offset(cut_mm, right_ref)
    difference = abs(left_offset - right_offset)
    common_repeat = min(left_ref['repeat_mm'], right_ref['repeat_mm'])
    circular_difference = abs((difference + common_repeat / 2) % common_repeat - common_repeat / 2)

    left_finished = cut_mm - left_ticket['margin_mm']
    right_finished = cut_mm + right_ticket['margin_mm']
    finished_left_offset = phase_offset(left_finished, left_ref)
    finished_right_offset = phase_offset(right_finished, right_ref)
    finished_difference = abs(finished_left_offset - finished_right_offset)

    left_gap = backward_gap(cut_mm, left_ref)
    right_gap = forward_gap(cut_mm, right_ref)
    gap_difference = abs(left_gap - (right_ref['repeat_mm'] - right_gap))

    return {
        'cut_mm': quantize(cut_mm, 7),
        'left_ticket_id': left_ticket['id'],
        'right_ticket_id': right_ticket['id'],
        'left_photo_id': left_ref['photo_id'],
        'right_photo_id': right_ref['photo_id'],
        'left_source_label': left_ref['label'],
        'right_source_label': right_ref['label'],
        'left_offset_mm': quantize(left_offset),
        'right_offset_mm': quantize(right_offset),
        # canonical mismatch plus deliberately redundant aliases
        'difference_mm': quantize(difference),
        'error_mm': quantize(difference),
        'mismatch_mm': quantize(difference),
        'delta_mm': quantize(difference),
        'offset_delta_mm': quantize(difference),
        'seam_error_mm': quantize(difference),
        'circular_difference_mm': quantize(circular_difference),
        'wrapped_difference_mm': quantize(circular_difference),
        # diagnostic variants
        'finished_left_offset_mm': quantize(finished_left_offset),
        'finished_right_offset_mm': quantize(finished_right_offset),
        'finished_difference_mm': quantize(finished_difference),
        'finished_error_mm': quantize(finished_difference),
        'left_back_gap_mm': quantize(left_gap),
        'right_forward_gap_mm': quantize(right_gap),
        'gap_difference_mm': quantize(gap_difference),
        'left_repeat_mm': left_ref['repeat_mm'],
        'right_repeat_mm': right_ref['repeat_mm'],
    }


def _coerce_id(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ('ticket_id', 'id', 'cut_id'):
            if isinstance(value.get(key), str):
                return value[key]
    return None


def parse_selection(db, roll, payload):
    raw = first_present(payload, ID_KEYS)
    if raw is None and isinstance(payload.get('set'), dict):
        raw = first_present(payload['set'], ID_KEYS)
    if raw is None and isinstance(payload.get('selection'), list):
        raw = payload['selection']
    ids = item_list(raw, 'Ordered ticket selection', MIN_MEMBERS, MAX_MEMBERS)
    cleaned = []
    for value in ids:
        ticket_id = _coerce_id(value)
        if ticket_id is None:
            raise ClientError('Ticket IDs must be text.')
        cleaned.append(ticket_id)
    if len(set(cleaned)) != len(cleaned):
        raise ClientError('Put each ticket in the seam order once.')
    tickets = [get_ticket(db, value, roll['id']) for value in cleaned]
    for ticket in tickets:
        if ticket['state'] != 'draft':
            raise ClientError(
                f'Cut "{ticket["label"]}" is {ticket["state"]}; tick draft tickets for a trial set.', 409,
            )
        if not ticket['pattern_id']:
            raise ClientError(
                f'Cut "{ticket["label"]}" has no saved original-photo pattern spacing.', 409,
            )
    references = [pattern_source(db, roll['id'], ticket['pattern_id']) for ticket in tickets]
    tolerance = first_present(payload, TOLERANCE_KEYS)
    if tolerance is None and isinstance(payload.get('set'), dict):
        tolerance = first_present(payload['set'], TOLERANCE_KEYS)
    if tolerance is None:
        tolerance = None
    else:
        tolerance = bounded_number(tolerance, 'Seam flower-position tolerance', 0, roll['length_mm'])
    return tickets, references, tolerance


def wanted_span(ticket):
    return float(ticket['demand_mm']) + 2.0 * float(ticket['margin_mm'])


def ticket_material(db, roll, ticket, length):
    """Originally usable (unblocked) parts of one ticket search window."""
    start, end = ticket['start_mm'], ticket['end_mm']
    rows = blockers(db, roll, start, end)
    occupied = merge_ranges(rows, start, end)
    free = free_ranges(start, end, occupied)
    longest = max((item['end_mm'] - item['start_mm'] for item in free), default=0.0)
    window_long_enough = end - start + EPSILON >= length
    available = window_long_enough and longest + EPSILON >= length
    return {
        'ticket_id': ticket['id'],
        'label': ticket['label'],
        'state': ticket['state'],
        'pattern_id': ticket['pattern_id'],
        'window_mm': [quantize(start, 7), quantize(end, 7)],
        'wanted_mm': quantize(length, 7),
        'window_length_mm': quantize(end - start),
        'free_ranges': [
            {'start_mm': quantize(item['start_mm'], 7), 'end_mm': quantize(item['end_mm'], 7)}
            for item in free
        ],
        'longest_free_mm': quantize(longest),
        'window_long_enough': window_long_enough,
        'material_available': available,
        'available': available,
        'blockers': rows,
    }


def subtract_interval(segments, cut_start, cut_end):
    output = []
    for lower, upper in segments:
        if cut_end <= lower + EPSILON or cut_start >= upper - EPSILON:
            output.append((lower, upper))
            continue
        if cut_start - lower > EPSILON:
            output.append((lower, min(cut_start, upper)))
        if upper - cut_end > EPSILON:
            output.append((max(cut_end, lower), upper))
    return [(a, b) for a, b in output if b - a > EPSILON]


def feasible_bands(tickets, lengths, roll_blockers):
    """Closed intervals of valid gang start positions.

    Window constraints give one interval; every blocker/piece pair removes an
    open interval of gang starts.  Exact edge contact stays allowed, matching
    the strict-overlap rule used by :func:`blockeners`.
    """
    prefix = [0.0]
    for length in lengths:
        prefix.append(prefix[-1] + length)
    low = max(float(t['start_mm']) - prefix[i] for i, t in enumerate(tickets))
    high = min(float(t['end_mm']) - prefix[i + 1] for i, t in enumerate(tickets))
    if low > high + EPSILON:
        return [], prefix, low, high

    forbidden = []
    for i, length in enumerate(lengths):
        shift = prefix[i]
        for mark in roll_blockers:
            block_start = float(mark['start_mm'])
            block_end = float(mark['end_mm'])
            f_low = block_start - shift - length
            f_high = block_end - shift
            if f_high <= low or f_low >= high:
                continue
            forbidden.append((f_low, f_high))
    forbidden.sort()
    merged = []
    for a, b in forbidden:
        # Only merge genuinely overlapping intervals; a shared endpoint is a
        # feasible knife line and must survive as a band edge.
        if merged and a < merged[-1][1] - EPSILON:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))

    bands = []
    cursor = low
    for true_low, true_high in merged:
        if true_high <= cursor + EPSILON:
            continue
        if true_low > cursor + EPSILON:
            bands.append((cursor, min(true_low, high)))
        cursor = max(cursor, true_high)
    if high - cursor > EPSILON:
        bands.append((cursor, high))
    elif abs(cursor - high) <= EPSILON and (not bands or high - bands[-1][1] > EPSILON):
        # An open forbidden interval ending exactly at ``high`` leaves that
        # knife line feasible.
        bands.append((high, high))
    return [(max(low, a), min(high, b)) for a, b in bands if b - a >= -EPSILON], prefix, low, high


def lattice_starts(reference, constant, low, high, cap=6000):
    """Motif and half-motif gang-start coordinates inside a range."""
    repeat = reference['repeat_mm']
    phase = reference['phase_mm']
    if not repeat or repeat <= 0:
        return []
    first_n = math.floor((low - constant - phase) / repeat) - 1
    last_n = math.ceil((high - constant - phase) / repeat) + 1
    count = last_n - first_n + 1
    if count > cap:
        return []
    values = []
    for n in range(first_n, last_n + 1):
        motif = phase + n * repeat
        x = motif + constant
        if low - EPSILON <= x <= high + EPSILON:
            values.append(x)
        half = phase + (n + 0.5) * repeat + constant
        if low - EPSILON <= half <= high + EPSILON:
            values.append(half)
    return values


def candidate_starts(bands, tickets, references, lengths, prefix):
    candidates = set()
    for low, high in bands:
        candidates.add(round(low, 7))
        candidates.add(round(high, 7))
        if high - low > EPSILON:
            candidates.add(round((low + high) / 2.0, 7))
        total_length = prefix[-1]
        for k in range(len(tickets) - 1):
            cut_shift = prefix[k + 1]
            left = (tickets[k], references[k])
            right = (tickets[k + 1], references[k + 1])
            # shared-cut motif alignment: x = motif - cut_shift
            for ticket, ref in (left, right):
                for x in lattice_starts(ref, -cut_shift, low, high):
                    candidates.add(round(x, 7))
            # finished-edge alignment constants
            left_const = tickets[k]['margin_mm'] - cut_shift
            right_const = -tickets[k + 1]['margin_mm'] - cut_shift
            for x in lattice_starts(left[1], left_const, low, high):
                candidates.add(round(x, 7))
            for x in lattice_starts(right[1], right_const, low, high):
                candidates.add(round(x, 7))
    return sorted(candidates)


def evaluate_plan(base_start, tickets, references, lengths, prefix, materials, tolerance, roll):
    placements = []
    for i, ticket in enumerate(tickets):
        start = base_start + prefix[i]
        end = start + lengths[i]
        if start < ticket['start_mm'] - EPSILON or end > ticket['end_mm'] + EPSILON:
            return None
        free = [(r['start_mm'], r['end_mm']) for r in materials[i]['free_ranges']]
        leftover = subtract_interval(free, start, end)
        containing = next(
            ((a, b) for a, b in free if a <= start + EPSILON and b >= end - EPSILON),
            None,
        )
        if containing is not None:
            lead = max(0.0, start - containing[0])
            tail = max(0.0, containing[1] - end)
        else:
            lead = max(0.0, start - ticket['start_mm'])
            tail = max(0.0, ticket['end_mm'] - end)
        placements.append({
            'ticket_id': ticket['id'],
            'id': ticket['id'],
            'label': ticket['label'],
            'order': i,
            'start_mm': quantize(start, 7),
            'end_mm': quantize(end, 7),
            'start': quantize(start, 7),
            'end': quantize(end, 7),
            'pick_start_mm': quantize(start, 7),
            'pick_end_mm': quantize(end, 7),
            'actual_start_mm': quantize(start, 7),
            'actual_end_mm': quantize(end, 7),
            'wanted_mm': quantize(lengths[i], 7),
            'length_mm': quantize(lengths[i], 7),
            'piece_start_mm': quantize(start + ticket['margin_mm'], 7),
            'piece_end_mm': quantize(start + ticket['margin_mm'] + ticket['demand_mm'], 7),
            'window_mm': [quantize(ticket['start_mm'], 7), quantize(ticket['end_mm'], 7)],
            'lead_remnant_mm': quantize(lead),
            'tail_remnant_mm': quantize(tail),
            'leftover_segments_mm': [
                {'start_mm': quantize(a, 7), 'end_mm': quantize(b, 7), 'length_mm': quantize(b - a)}
                for a, b in leftover
            ],
        })

    seams = []
    for k in range(len(tickets) - 1):
        cut = base_start + prefix[k + 1]
        seam = seam_reading(cut, tickets[k], references[k], tickets[k + 1], references[k + 1])
        seam['ok'] = None if tolerance is None else seam['difference_mm'] <= tolerance + EPSILON
        seam['within_tolerance'] = seam['ok']
        seams.append(seam)

    member_segments = [
        segment
        for placement in placements
        for segment in placement['leftover_segments_mm']
    ]

    # Continuous clean remnant over the UNION of originally usable parts of
    # all finding windows, with every actual pick removed.
    usable = []
    for material in materials:
        for item in material['free_ranges']:
            usable.append((item['start_mm'], item['end_mm']))
    usable.sort()
    merged_usable = []
    for a, b in usable:
        if merged_usable and a <= merged_usable[-1][1] + EPSILON:
            merged_usable[-1] = (merged_usable[-1][0], max(merged_usable[-1][1], b))
        else:
            merged_usable.append((a, b))
    union_segments = merged_usable
    for placement in sorted(placements, key=lambda item: item['start_mm']):
        union_segments = subtract_interval(
            union_segments, placement['start_mm'], placement['end_mm'],
        )
    union_payload = [
        {'start_mm': quantize(a, 7), 'end_mm': quantize(b, 7), 'length_mm': quantize(b - a)}
        for a, b in union_segments
    ]
    union_lengths = [b - a for a, b in union_segments]
    longest = max(union_lengths, default=0.0)
    total_remnant = sum(union_lengths)
    member_longest = max(
        (segment['length_mm'] for segment in member_segments), default=0.0,
    )
    max_error = max(seam['difference_mm'] for seam in seams)
    sum_error = sum(seam['difference_mm'] for seam in seams)
    complete_seams = tolerance is None or all(seam['ok'] for seam in seams)

    return {
        'key': None,
        'base_start_mm': quantize(base_start, 7),
        'start_mm': quantize(base_start, 7),
        'gang_start_mm': quantize(base_start, 7),
        'gang_end_mm': quantize(base_start + prefix[-1], 7),
        'total_pick_mm': quantize(prefix[-1], 7),
        'placements': placements,
        'positions': placements,
        'starts_mm': [item['start_mm'] for item in placements],
        'actual_positions': [
            {'ticket_id': item['ticket_id'], 'start_mm': item['start_mm'], 'end_mm': item['end_mm']}
            for item in placements
        ],
        'seams': seams,
        'seam_cuts_mm': [seam['cut_mm'] for seam in seams],
        'seam_positions_mm': [seam['cut_mm'] for seam in seams],
        'max_seam_error_mm': quantize(max_error),
        'worst_seam_error_mm': quantize(max_error),
        'total_seam_error_mm': quantize(sum_error),
        'seam_score_mm': quantize(max_error),
        'score_mm': quantize(max_error),
        'longest_remnant_mm': quantize(longest),
        'union_longest_remnant_mm': quantize(longest),
        'member_longest_remnant_mm': quantize(member_longest),
        'remnant_mm': quantize(total_remnant),
        'remnant_total_mm': quantize(total_remnant),
        'remnant_segments': union_payload,
        'union_remnant_segments': union_payload,
        'member_remnant_segments': member_segments,
        'all_seams_match': complete_seams,
        'seams_match': complete_seams,
        'fits': True,
        'complete': bool(complete_seams),
        'feasible': bool(complete_seams),
        'valid': bool(complete_seams),
    }


def collision_check(db, roll, plan, member_ids):
    """Return current blockers intersecting any adopted pick span."""
    conflicts = []
    omitted = set(member_ids)
    for placement in plan['placements']:
        start = placement['start_mm']
        end = placement['end_mm']
        rows = blockers(db, roll, start, end)
        for row in rows:
            if row['id'] in omitted:
                continue
            conflicts.append({'ticket_id': placement['ticket_id'], **row})
    return conflicts


def plan_match_set(db, roll, payload):
    """Side-effect free trial arrangement.  Always returns a structured plan."""
    result = _plan_match_set(db, roll, payload)
    complete = bool(result.get('complete'))
    result.update({
        'ok': complete,
        'matched': complete,
        'possible': complete or result.get('status') != 'no-material',
        'can_complete': complete,
        'has_complete_set': complete,
        'has_solution': bool(result.get('plans')),
        'material_failure': result.get('status') == 'no-material',
        'pattern_failure': result.get('status') == 'seam-mismatch',
        'seam_failure': result.get('status') == 'seam-mismatch',
        'options': result.get('plans', []),
        'arrangements': result.get('plans', []),
        'failure': None if complete else {
            'kind': result.get('diagnosis', {}).get('kind'),
            'code': result.get('reason_code'),
            'message': result.get('reason'),
        },
        'failure_reason': None if complete else result.get('reason'),
        'blocked_ticket_ids': [
            item['ticket_id'] for item in result.get('members', [])
            if not item['material_available']
        ],
    })
    return result


def _plan_match_set(db, roll, payload):
    tickets, references, tolerance = parse_selection(db, roll, payload)
    lengths = [wanted_span(ticket) for ticket in tickets]
    all_blockers = blockers(db, roll, 0, roll['length_mm'])

    materials = [ticket_material(db, roll, ticket, lengths[i]) for i, ticket in enumerate(tickets)]
    material_ok = all(item['material_available'] for item in materials)

    bands, prefix, window_low, window_high = feasible_bands(tickets, lengths, all_blockers)
    gang_window_possible = window_low <= window_high + EPSILON

    base = {
        'roll_id': roll['id'],
        'ticket_ids': [ticket['id'] for ticket in tickets],
        'count': len(tickets),
        'tolerance_mm': tolerance,
        'total_pick_mm': quantize(prefix[-1], 7),
        'window_start_range_mm': [quantize(window_low, 7), quantize(window_high, 7)]
        if gang_window_possible else None,
        'members': materials,
        'material': materials,
        'blockers': all_blockers,
        'free': [item['free_ranges'] for item in materials],
    }

    if not material_ok:
        bad = [item for item in materials if not item['material_available']]
        labels = ', '.join(f'"{item["label"]}"' for item in bad)
        return dict(base, **{
            'complete': False, 'feasible': False, 'ready': False,
            'status': 'no-material', 'reason_code': 'no-material',
            'diagnosis': {'kind': 'material', 'code': 'no-material',
                          'ticket_ids': [item['ticket_id'] for item in bad]},
            'reason': f'No clear {item_lengths_text(bad)} span inside the finding window for {labels}.',
            'bands': [], 'plans': [], 'suggestions': [], 'versions': {},
            'seams': [],
        })

    if not bands:
        return dict(base, **{
            'complete': False, 'feasible': False, 'ready': False,
            'status': 'no-material', 'reason_code': 'no-material',
            'diagnosis': {'kind': 'material', 'code': 'gang-space'},
            'reason': 'The windows cannot hold the pieces end to end without entering blocked cloth.',
            'bands': [], 'plans': [], 'suggestions': [], 'versions': {},
            'seams': [],
        })

    starts = candidate_starts(bands, tickets, references, lengths, prefix)
    plans = []
    for x in starts:
        plan = evaluate_plan(
            float(x), tickets, references, lengths, prefix, materials, tolerance, roll,
        )
        if plan is None:
            continue
        # Defensive exact collision verification against current blockers.
        if collision_check(db, roll, plan, [t['id'] for t in tickets]):
            continue
        plans.append(plan)

    # Deduplicate near-identical plans by rounded base start.
    unique = {}
    for plan in plans:
        unique[plan['base_start_mm']] = plan
    plans = sorted(unique.values(), key=lambda item: item['base_start_mm'])

    complete_plans = [plan for plan in plans if plan['complete']]

    def seam_key(plan):
        return (plan['max_seam_error_mm'], plan['total_seam_error_mm'],
                -plan['longest_remnant_mm'], plan['base_start_mm'])

    def remnant_key(plan):
        return (-plan['longest_remnant_mm'], plan['max_seam_error_mm'], plan['base_start_mm'])

    versions = {}
    if complete_plans:
        seam_plan = min(complete_plans, key=seam_key)
        remnant_plan = min(complete_plans, key=remnant_key)
        balanced_plan = min(complete_plans, key=lambda p: (
            p['max_seam_error_mm'] / max(tolerance or 1.0, EPSILON)
            - p['longest_remnant_mm'] / max(roll['length_mm'], EPSILON),
            p['max_seam_error_mm'], p['base_start_mm'],
        ))
        seam_plan = dict(seam_plan, key='seam')
        remnant_plan = dict(remnant_plan, key='remnant')
        balanced_plan = dict(balanced_plan, key='balanced')
        versions = {'seam': seam_plan, 'remnant': remnant_plan, 'balanced': balanced_plan}
        best = seam_plan
        status = 'ready'
        reason = 'Complete pattern-matched set found.'
        diagnosis = {'kind': None, 'code': None}
    else:
        status = 'seam-mismatch'
        reason = 'Material is available, but the read flower positions do not meet within the tolerance.'
        diagnosis = {
            'kind': 'pattern', 'code': 'seam-mismatch',
            'seams': [
                {'index': i, 'max_error_mm': min(
                    (p['seams'][i]['difference_mm'] for p in plans), default=None),
                 'tolerance_mm': tolerance}
                for i in range(len(tickets) - 1)
            ],
        }
        if plans:
            seam_plan = dict(min(plans, key=seam_key), key='seam')
            remnant_plan = dict(min(plans, key=remnant_key), key='remnant')
            versions = {'seam': seam_plan, 'remnant': remnant_plan}
        best = versions.get('seam')
        diagnosis['best_max_error_mm'] = best['max_seam_error_mm'] if best else None

    ranked = sorted(complete_plans or plans, key=seam_key)
    return dict(base, **{
        'complete': status == 'ready',
        'feasible': status == 'ready',
        'ready': status == 'ready',
        'status': status,
        'reason_code': status,
        'reason': reason,
        'diagnosis': diagnosis,
        'bands': [{'start_mm': quantize(a, 7), 'end_mm': quantize(b, 7)} for a, b in bands],
        'plans': ranked,
        # conventional alias used by the single-cut suggest endpoint/UI
        'suggestions': ranked,
        'candidate_count': len(plans),
        'complete_count': len(complete_plans),
        'versions': versions,
        'best': best,
        'selected': best,
        'seams': best['seams'] if best else [],
        'longest_remnant_mm': versions.get('remnant', {}).get('longest_remnant_mm'),
    })


def item_lengths_text(bad_materials):
    values = sorted({item['wanted_mm'] for item in bad_materials})
    return ' / '.join(f'{value:g} mm' for value in values) + ' required'


def build_plan_at(db, roll, payload, base_start):
    """Evaluate one explicit gang start, fully validated."""
    tickets, references, tolerance = parse_selection(db, roll, payload)
    lengths = [wanted_span(ticket) for ticket in tickets]
    materials = [ticket_material(db, roll, ticket, lengths[i]) for i, ticket in enumerate(tickets)]
    prefix = [0.0]
    for length in lengths:
        prefix.append(prefix[-1] + length)
    plan = evaluate_plan(
        float(base_start), tickets, references, lengths, prefix, materials, tolerance, roll,
    )
    if plan is None:
        raise ClientError('Those actual pick positions leave a ticket finding window.', 409)
    member_ids = [ticket['id'] for ticket in tickets]
    conflicts = collision_check(db, roll, plan, member_ids)
    if conflicts:
        subject = conflicts[0]
        raise ClientError(
            f'Cut pick overlaps {subject["kind"]} "{subject["label"]}".', 409,
        )
    return plan


def resolve_chosen_plan(preview, payload):
    """Pick a plan from an adopt request, accepting several client shapes."""
    nested = None
    for key in NESTED_PLAN_KEYS:
        if isinstance(payload.get(key), dict):
            nested = payload[key]
            break
    choice = first_present(payload, CHOICE_KEYS)
    if choice is None and nested is not None:
        choice = first_present(nested, CHOICE_KEYS)
    if isinstance(choice, dict):
        nested = choice
        choice = choice.get('key') or choice.get('choice')
    choice = choice or 'seam'
    if not isinstance(choice, str):
        choice = 'seam'
    if choice in ('best', 'seam-best', 'accurate', 'accuracy'):
        choice = 'seam'
    if choice in ('remnant-best', 'longest-remnant', 'remnant', 'cloth', 'waste'):
        choice = 'remnant'
    if choice in ('balanced', 'balance'):
        choice = 'balanced'

    base_start = first_present(payload, BASE_KEYS)
    if base_start is None and nested is not None:
        base_start = first_present(nested, BASE_KEYS)
    if base_start is not None:
        base_start = bounded_number(base_start, 'Gang start position', 0, 1_000_000)
        for plan in preview['plans']:
            if abs(plan['base_start_mm'] - base_start) <= 1e-5:
                return plan
        return ('explicit', base_start)

    placements = payload.get('placements') or payload.get('positions') or payload.get('starts_mm')
    if placements is None and nested is not None:
        placements = nested.get('placements') or nested.get('positions') or nested.get('starts_mm')
    if isinstance(placements, list) and placements:
        first = placements[0]
        if isinstance(first, dict):
            base_start = first.get('start_mm') or first.get('pick_start_mm')
        else:
            base_start = float(first)
        if base_start is not None:
            for plan in preview['plans']:
                if abs(plan['base_start_mm'] - float(base_start)) <= 1e-5:
                    return plan
            return ('explicit', float(base_start))

    versions = preview.get('versions') or {}
    if choice in versions:
        return versions[choice]
    if preview.get('best'):
        return preview['best']
    raise ClientError('Choose one of the trial versions to adopt.', 409)


def create_cut_set(db, roll, payload):
    preview = plan_match_set(db, roll, payload)
    if preview['status'] == 'no-material':
        raise ClientError(preview['reason'], 409)
    chosen = resolve_chosen_plan(preview, payload)
    if isinstance(chosen, tuple) and chosen[0] == 'explicit':
        plan = build_plan_at(db, roll, payload, chosen[1])
        plan['key'] = payload.get('choose') or 'custom'
    else:
        plan = chosen
    if not plan.get('complete'):
        raise ClientError(
            'No version meets the seam tolerance. Widen a window, clear cloth or raise the tolerance.', 409,
        )

    tickets, _refs, tolerance = parse_selection(db, roll, payload)
    member_ids = [ticket['id'] for ticket in tickets]
    conflicts = collision_check(db, roll, plan, member_ids)
    if conflicts:
        subject = conflicts[0]
        raise ClientError(
            f'Cut pick overlaps {subject["kind"]} "{subject["label"]}". Reload the roll before adopting.', 409,
        )

    # Replace any previously adopted (not yet issued) set covering these tickets.
    old_sets = db.execute(
        'SELECT DISTINCT set_id FROM cut_set_members WHERE ticket_id IN (%s)'
        % ','.join('?' for _ in member_ids), member_ids,
    ).fetchall()
    for row in old_sets:
        old = db.execute("SELECT state FROM cut_sets WHERE id=?", (row['set_id'],)).fetchone()
        if old and old['state'] == 'adopted':
            db.execute('DELETE FROM cut_sets WHERE id=?', (row['set_id'],))

    set_id = identifier()
    stamp = now()
    label = payload.get('label') if isinstance(payload.get('label'), str) and payload['label'].strip() \
        else f'Pattern set · {len(tickets)} pieces'
    db.execute(
        '''INSERT INTO cut_sets(id,roll_id,label,tolerance_mm,strategy,base_start_mm,plan,state,created,updated)
           VALUES(?,?,?,?,?,?,?,'adopted',?,?)''',
        (set_id, roll['id'], label.strip()[:100], tolerance if tolerance is not None else 0.0,
         plan.get('key') or 'seam', plan['base_start_mm'],
         pack(plan), stamp, stamp),
    )
    for placement in plan['placements']:
        db.execute(
            '''INSERT INTO cut_set_members(set_id,ticket_id,seam_order,start_mm,end_mm)
               VALUES(?,?,?,?,?)''',
            (set_id, placement['ticket_id'], placement['order'],
             placement['start_mm'], placement['end_mm']),
        )
    log_event(db, roll['id'], set_id, 'cut-set-adopted', {
        'ticket_ids': member_ids,
        'base_start_mm': plan['base_start_mm'],
        'max_seam_error_mm': plan['max_seam_error_mm'],
        'longest_remnant_mm': plan['longest_remnant_mm'],
    })
    return get_cut_set(db, set_id, roll['id'])


def _row_to_set(db, row):
    from .db import unpack
    result = dict(row)
    result['plan'] = unpack(result['plan']) if isinstance(result.get('plan'), str) else result.get('plan')
    members = db.execute(
        '''SELECT m.seam_order,m.start_mm AS pick_start_mm,m.end_mm AS pick_end_mm,
                  t.id AS ticket_id,t.label,t.state,t.start_mm AS window_start_mm,
                  t.end_mm AS window_end_mm,t.demand_mm,t.margin_mm,t.revision,t.pattern_id
           FROM cut_set_members m JOIN tickets t ON t.id=m.ticket_id
           WHERE m.set_id=? ORDER BY m.seam_order''',
        (result['id'],),
    ).fetchall()
    result['members'] = [dict(member) for member in members]
    result['ticket_ids'] = [member['ticket_id'] for member in result['members']]
    return result


def get_cut_set(db, set_id, roll_id=None):
    row = db.execute('SELECT * FROM cut_sets WHERE id=?', (set_id,)).fetchone()
    if row is None or (roll_id is not None and row['roll_id'] != roll_id):
        raise ClientError('Could not find this pattern-match set.', 404)
    return _row_to_set(db, row)


def list_cut_sets(db, roll_id):
    rows = db.execute(
        'SELECT * FROM cut_sets WHERE roll_id=? ORDER BY created DESC,id DESC LIMIT 100',
        (roll_id,),
    ).fetchall()
    return [_row_to_set(db, row) for row in rows]


def membership_for_ticket(db, ticket_id):
    row = db.execute(
        '''SELECT s.*, m.seam_order, m.start_mm AS pick_start_mm, m.end_mm AS pick_end_mm
           FROM cut_set_members m JOIN cut_sets s ON s.id=m.set_id
           WHERE m.ticket_id=?''',
        (ticket_id,),
    ).fetchone()
    return dict(row) if row else None


def issue_set(db, roll, leader, request):
    """Atomically issue every member of the leader's adopted set."""
    membership = membership_for_ticket(db, leader['id'])
    if membership is None:
        return None
    cut_set = get_cut_set(db, membership['id'], roll['id'])
    member_rows = db.execute(
        '''SELECT t.*, m.seam_order, m.start_mm AS pick_start_mm, m.end_mm AS pick_end_mm
           FROM cut_set_members m JOIN tickets t ON t.id=m.ticket_id
           WHERE m.set_id=? ORDER BY m.seam_order''',
        (cut_set['id'],),
    ).fetchall()
    members = [dict(row) for row in member_rows]
    member_ids = [member['id'] for member in members]

    for member in members:
        if member['state'] not in ('draft', 'held'):
            raise ClientError(
                f'Set ticket "{member["label"]}" is {member["state"]}; the whole set was not issued.', 409,
            )

    conflicts = []
    for member in members:
        rows = blockers(db, roll, member['pick_start_mm'], member['pick_end_mm'])
        for row in rows:
            if row['id'] in member_ids:
                continue
            conflicts.append({
                'ticket_id': member['id'],
                'member_label': member['label'],
                'blocker_id': row['id'],
                'blocker_label': row['label'],
                **row,
            })
    if conflicts:
        subject = conflicts[0]
        raise ClientError(
            f'Set issue stopped: the pick for "{subject["member_label"]}" hits '
            f'{subject["kind"]} "{subject["blocker_label"]}". The whole set is unchanged.', 409,
        )

    stamp = now()
    issued = []
    for member in members:
        db.execute(
            '''UPDATE tickets SET state='issued',start_mm=?,end_mm=?,
                                  revision=revision+1,updated=? WHERE id=?''',
            (member['pick_start_mm'], member['pick_end_mm'], stamp, member['id']),
        )
        log_event(db, roll['id'], member['id'], 'cut-issued', {
            'from': member['state'],
            'range_mm': [member['pick_start_mm'], member['pick_end_mm']],
            'label': member['label'],
            'set_id': cut_set['id'],
            'set_issue': True,
        })
        issued.append(get_ticket(db, member['id'], roll['id']))

    db.execute(
        "UPDATE cut_sets SET state='issued',updated=?,revision=revision+1 WHERE id=?",
        (stamp, cut_set['id']),
    )
    log_event(db, roll['id'], cut_set['id'], 'cut-set-issued', {
        'ticket_ids': member_ids,
    })

    leader_after = next((ticket for ticket in issued if ticket['id'] == leader['id']), issued[0])
    response = dict(leader_after)
    response['set_id'] = cut_set['id']
    response['set_issued'] = [dict(ticket) for ticket in issued]
    response['issued_tickets'] = [dict(ticket) for ticket in issued]
    response['cut_set'] = get_cut_set(db, cut_set['id'], roll['id'])
    return response


def issue_set_by_id(db, roll, set_id):
    """Set-level issue entry point; behaves like issuing the first member."""
    cut_set = get_cut_set(db, set_id, roll['id'])
    if not cut_set['ticket_ids']:
        raise ClientError('This pattern set has no tickets.', 409)
    leader = get_ticket(db, cut_set['ticket_ids'][0], roll['id'])
    return issue_set(db, roll, leader, {})
