import csv
from io import StringIO
import math

from .db import check_revision, get_ticket, identifier, list_tickets, log_event, now
from .pattern import pattern_source
from .values import ClientError, bounded_integer, bounded_number, choice, quantize, required_text

EPSILON = 1e-7
RESERVED = ('held', 'issued')


def interval_intersection(left, right, lower, upper):
    begin = max(left, lower)
    end = min(right, upper)
    return (begin, end) if end - begin > EPSILON else None


def mark_order(item):
    return item['start_mm'], item['end_mm'], item['kind'], item['id']


def blockers(db, roll, start, end, omit=None):
    rows = db.execute(
        '''SELECT id,label,severity,roll_start AS start_mm,roll_end AS end_mm,'defect' AS kind
           FROM defects WHERE roll_id=? AND state='confirmed' AND severity IN ('major','critical')
           AND roll_start<? AND roll_end>?''',
        (roll['id'], end, start),
    )
    restrictions = [dict(row) for row in rows]
    reserved = db.execute(
        '''SELECT id,label,state,start_mm,end_mm,'cut' AS kind
           FROM tickets WHERE roll_id=? AND state IN ('held','issued')
           AND start_mm<? AND end_mm>? AND (? IS NULL OR id!=?)''',
        (roll['id'], end, start, omit, omit),
    )
    restrictions.extend(dict(row) for row in reserved)
    return sorted(restrictions, key=mark_order)


def merge_ranges(ranges, lower, upper, gap=0):
    output = []
    for item in ranges:
        clipped = interval_intersection(item['start_mm'] - gap, item['end_mm'] + gap, lower, upper)
        if clipped is None:
            continue
        start, end = clipped
        if output and start <= output[-1]['end_mm'] + EPSILON:
            current = output[-1]
            current['end_mm'] = max(current['end_mm'], end)
            current['sources'].append(item['id'])
        else:
            output.append({'start_mm': start, 'end_mm': end, 'sources': [item['id']]})
    return output


def free_ranges(lower, upper, occupied):
    cursor = lower
    intervals = []
    for item in occupied:
        begin = max(lower, item['start_mm'])
        if begin - cursor > EPSILON:
            intervals.append({'start_mm': cursor, 'end_mm': begin})
        cursor = max(cursor, item['end_mm'])
    if cursor < upper - EPSILON:
        intervals.append({'start_mm': cursor, 'end_mm': upper})
    return intervals


def physical_range(start, end, roll):
    return (
        bounded_number(start, 'From roll position', 0, roll['length_mm']),
        bounded_number(end, 'To roll position', 0, roll['length_mm']),
    )


def cut_geometry(request, roll):
    demand = bounded_number(request.get('demand_mm'), 'Piece length', 0.5, roll['length_mm'])
    margin = bounded_number(request.get('margin_mm', 0), 'Trimming margin', 0, roll['length_mm'] / 2)
    start, end = physical_range(request.get('start_mm'), request.get('end_mm'), roll)
    covered = end - start
    if covered < demand + margin * 2 - EPSILON:
        raise ClientError('The reserved span is shorter than the piece plus both trimming margins.')
    return demand, margin, start, end


def pattern_window(reference, start, end, frame_mm):
    lower, upper = reference['span_mm']
    if start < lower - EPSILON or end > upper + EPSILON:
        return None
    repeat = reference['repeat_mm']
    phase = reference['phase_mm']
    distance = (start + frame_mm - phase + repeat / 2) % repeat - repeat / 2
    return {
        'repeat_mm': repeat,
        'offset_from_nearest_motif_mm': quantize(distance, 5),
        'source_photo': reference['photo_id'],
        'source_measurement': reference['measurement_id'],
        'evidence_span_mm': [lower, upper],
        'lead_motif_at_mm': quantize(start + frame_mm - distance, 5),
    }


def issue_validation(db, roll, ticket):
    collisions = blockers(db, roll, ticket['start_mm'], ticket['end_mm'], ticket['id'])
    if collisions:
        subject = collisions[0]
        raise ClientError(f'Cut overlaps {subject["kind"]} "{subject["label"]}". Reload the roll before issuing.', 409)
    if not ticket['pattern_id']:
        return None
    reference = pattern_source(db, roll['id'], ticket['pattern_id'])
    reading = pattern_window(reference, ticket['start_mm'], ticket['end_mm'], ticket['margin_mm'])
    if not reading:
        raise ClientError('The cut extends beyond the saved print-repeat photograph.', 409)
    return reading


def create_ticket(db, roll, request):
    label = required_text(request.get('label'), 'Cut description', 100)
    note = required_text(request.get('note'), 'Cut note', 1000, optional=True)
    demand, margin, start, end = cut_geometry(request, roll)
    pattern = request.get('pattern_id') or None
    if pattern is not None:
        reference = pattern_source(db, roll['id'], pattern)
        if not pattern_window(reference, start, end, margin):
            raise ClientError('The cut extends beyond the saved print-repeat photograph.', 409)
    ticket_id = identifier()
    created = now()
    db.execute(
        '''INSERT INTO tickets(id,roll_id,label,demand_mm,margin_mm,start_mm,end_mm,
                               pattern_id,note,state,created,updated)
           VALUES(?,?,?,?,?,?,?,?,?,'draft',?,?)''',
        (ticket_id, roll['id'], label, demand, margin, start, end, pattern, note, created, created),
    )
    log_event(db, roll['id'], ticket_id, 'cut-drafted', {
        'range_mm': [start, end], 'label': label, 'pattern_id': pattern,
    })
    return get_ticket(db, ticket_id, roll['id'])


def revise_ticket(db, roll, ticket_id, request):
    ticket = get_ticket(db, ticket_id, roll['id'])
    check_revision(ticket, request)
    if ticket['state'] != 'draft':
        raise ClientError('Only a draft cut can change its material or dimensions.', 409)
    merged = dict(ticket, **{key: request[key] for key in ('demand_mm', 'margin_mm', 'start_mm', 'end_mm') if key in request})
    demand, margin, start, end = cut_geometry(merged, roll)
    label = required_text(request.get('label', ticket['label']), 'Cut description', 100)
    note = required_text(request.get('note', ticket['note']), 'Cut note', 1000, optional=True)
    pattern_id = request.get('pattern_id', ticket['pattern_id']) or None
    if pattern_id:
        reference = pattern_source(db, roll['id'], pattern_id)
        if not pattern_window(reference, start, end, margin):
            raise ClientError('The changed cut extends beyond the saved print evidence.', 409)
    db.execute(
        '''UPDATE tickets SET label=?,note=?,demand_mm=?,margin_mm=?,start_mm=?,end_mm=?,
                       pattern_id=?,revision=revision+1,updated=? WHERE id=?''',
        (label, note, demand, margin, start, end, pattern_id, now(), ticket_id),
    )
    # Geometry or pattern edits invalidate any adopted match-set version that
    # stored actual pick positions for this draft ticket.
    db.execute(
        '''DELETE FROM cut_sets WHERE state='adopted' AND id IN (
               SELECT set_id FROM cut_set_members WHERE ticket_id=?)''',
        (ticket_id,),
    )
    log_event(db, roll['id'], ticket_id, 'cut-updated', {'range_mm': [start, end], 'label': label})
    return get_ticket(db, ticket_id, roll['id'])


def transition_ticket(db, roll, ticket_id, request):
    ticket = get_ticket(db, ticket_id, roll['id'])
    check_revision(ticket, request)
    action = choice(request.get('action'), 'Cut action', ('hold', 'release', 'issue', 'void'))
    permitted = {
        'hold': (('draft',), 'held'),
        'release': (('held',), 'draft'),
        'issue': (('draft', 'held'), 'issued'),
        'void': (('draft', 'held'), 'void'),
    }
    allowed, target = permitted[action]
    if ticket['state'] not in allowed:
        raise ClientError(f'This {ticket["state"]} cut cannot be changed to {target}.', 409)
    if action == 'issue':
        # A ticket adopted into a continuous pattern set issues the whole set
        # atomically at the adopted pick positions; ordinary tickets stay solo.
        from .matchset import issue_set, membership_for_ticket
        if membership_for_ticket(db, ticket['id']) is not None:
            return issue_set(db, roll, ticket, request)
    motif = issue_validation(db, roll, ticket) if target in RESERVED else None
    db.execute(
        'UPDATE tickets SET state=?,revision=revision+1,updated=? WHERE id=?',
        (target, now(), ticket_id),
    )
    log_event(db, roll['id'], ticket_id, 'cut-' + target, {
        'from': ticket['state'], 'range_mm': [ticket['start_mm'], ticket['end_mm']],
        'label': ticket['label'], 'photo_evidence': motif,
    })
    current = get_ticket(db, ticket_id, roll['id'])
    current['motif_evidence'] = motif
    return current


def first_motif(reference, start, margin):
    repeat = reference['repeat_mm']
    base = reference['phase_mm'] - margin
    index = math.ceil((start - base - EPSILON) / repeat)
    return base + index * repeat


def proposal_windows(free, wanted, pattern, margin, limit):
    candidates = []
    for interval in free:
        a, b = interval['start_mm'], interval['end_mm']
        if pattern:
            a = max(a, pattern['span_mm'][0])
            b = min(b, pattern['span_mm'][1])
            start = first_motif(pattern, a, margin)
        else:
            start = a
        latest = b - wanted
        if latest + EPSILON < start:
            continue
        stride = wanted
        if pattern:
            repeat = pattern['repeat_mm']
            stride = repeat * max(1, math.ceil((wanted - EPSILON) / repeat))
        available = 1 + math.floor(max(0, latest - start + EPSILON) / stride)
        for index in range(min(available, limit)):
            left = start + index * stride
            right = left + wanted
            candidate = {
                'start_mm': quantize(left, 7),
                'end_mm': quantize(right, 7),
                'free_range_mm': [quantize(a, 7), quantize(b, 7)],
                'lead_loss_mm': quantize(left - a),
                'remaining_tail_mm': quantize(b - right),
            }
            if pattern:
                candidate['motif'] = pattern_window(pattern, left, right, margin)
            candidates.append(candidate)
    return candidates


def propose_cuts(db, roll, request):
    start, end = physical_range(request.get('start_mm', 0), request.get('end_mm', roll['length_mm']), roll)
    if end <= start:
        raise ClientError('End the proposed cut search after its start.')
    demand = bounded_number(request.get('demand_mm'), 'Piece length', 0.5, roll['length_mm'])
    margin = bounded_number(request.get('margin_mm', 0), 'Trimming margin', 0, roll['length_mm'] / 2)
    clearance = bounded_number(request.get('clearance_mm', 0), 'Clearance between cut and defect', 0, 5000)
    number = bounded_integer(request.get('limit', 20), 'Maximum proposals', 1, 100)
    order = choice(request.get('order', 'front'), 'Cut suggestion order', ('front', 'shortest-remnant'))
    exclusions = blockers(db, roll, max(0, start - clearance), min(roll['length_mm'], end + clearance))
    occupied = merge_ranges(exclusions, start, end, clearance)
    free = free_ranges(start, end, occupied)
    wanted = demand + 2 * margin
    reference = pattern_source(db, roll['id'], request['pattern_id']) if request.get('pattern_id') else None
    candidates = proposal_windows(free, wanted, reference, margin, number)
    if order == 'shortest-remnant':
        candidates.sort(key=lambda item: (item['remaining_tail_mm'] + item['lead_loss_mm'], item['start_mm']))
    rows = candidates[:number]
    return {
        'searched_mm': [start, end],
        'piece_mm': demand,
        'required_span_mm': wanted,
        'candidate_count': len(candidates),
        'capped': len(candidates) >= number,
        'free': free,
        'blocks': occupied,
        'exclusions': exclusions,
        'suggestions': rows,
        'pattern': reference,
    }


def stock_summary(db, roll):
    all_tickets = list_tickets(db, roll['id'])
    held = [row for row in all_tickets if row['state'] == 'held']
    issued = [row for row in all_tickets if row['state'] == 'issued']
    rejected = blockers(db, roll, 0, roll['length_mm'])
    defect_sources = [row for row in rejected if row['kind'] == 'defect']
    rejected_union = merge_ranges(defect_sources, 0, roll['length_mm'])
    occupied = merge_ranges(rejected, 0, roll['length_mm'])
    available = free_ranges(0, roll['length_mm'], occupied)
    used = sum(item['end_mm'] - item['start_mm'] for item in issued)
    uncut = sum(item['end_mm'] - item['start_mm'] for item in available)
    return {
        'roll_length_mm': roll['length_mm'],
        'tickets': all_tickets,
        'held_count': len(held),
        'issued_count': len(issued),
        'used_mm': quantize(used),
        'available_mm': quantize(uncut),
        'rejected_only_mm': quantize(sum(item['end_mm'] - item['start_mm'] for item in rejected_union)),
        'occupied': occupied,
        'free': available,
        'longest_available_mm': quantize(max((item['end_mm'] - item['start_mm'] for item in available), default=0)),
    }


def issue_sheet(db, roll):
    tickets = db.execute(
        """SELECT t.*,m.label AS pattern_name FROM tickets t
           LEFT JOIN measurements m ON t.pattern_id=m.id
           WHERE t.roll_id=? AND t.state='issued' ORDER BY t.start_mm,t.id""",
        (roll['id'],),
    ).fetchall()
    output = StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(['Roll', 'Cut', 'Start mm', 'End mm', 'Piece mm', 'Trim per end mm', 'Print source'])
    for row in tickets:
        writer.writerow([
            safe_csv(roll['code']), safe_csv(row['label']), row['start_mm'], row['end_mm'],
            row['demand_mm'], row['margin_mm'], safe_csv(row['pattern_name'] or ''),
        ])
    return output.getvalue()


def safe_csv(value):
    if isinstance(value, str) and value.lstrip().startswith(('+', '-', '=', '@')):
        return "'" + value
    return value


# Lazy re-exports of the continuous pattern-set entry points so importing
# matchset first cannot create an import cycle.
_LAZY_MATCHSET = {
    'plan_match_set', 'create_cut_set', 'get_cut_set', 'issue_set', 'list_cut_sets',
    'plan_matches', 'suggest_match_set', 'plan_seam_set', 'arrange_match_set',
    'adopt_match_set', 'issue_match_set',
}


def __getattr__(name):
    if name in _LAZY_MATCHSET:
        from . import matchset
        target = {
            'plan_matches': matchset.plan_match_set,
            'suggest_match_set': matchset.plan_match_set,
            'plan_seam_set': matchset.plan_match_set,
            'arrange_match_set': matchset.plan_match_set,
            'adopt_match_set': matchset.create_cut_set,
            'issue_match_set': matchset.issue_set,
        }.get(name)
        return target or getattr(matchset, name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
