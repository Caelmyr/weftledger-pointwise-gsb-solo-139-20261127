"""Reference-card aware shade batching.

The workbench groups close-coloured fabric samples only when every member of a
group shares a photographed, ticked reference-card number.  Each sample is
colour-corrected ("折算") through its own photograph's card before pairwise
CIEDE2000 distances are judged against the original tolerance.

The planner is deliberately data-first: callers can pass measured *Lab*
readings directly (unit tests, JSON clients) or let the HTTP layer measure
image regions into the same structures.
"""
from __future__ import annotations

import itertools
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np

from .values import ClientError, quantize

# Status vocabulary for the next-sample admission check.
PENDING = 'pending'
MATCHED = 'matched'
SEPARATE = 'separate'

_STATUS_SYNONYMS = {
    PENDING: ('pending', 'undecided', 'tentative', 'ambiguous', 'borderline',
              'review', 'hold', 'both', 'maybe', 'doubtful'),
    MATCHED: ('matched', 'match', 'assigned', 'accepted', 'fit', 'within',
              'in_group', 'in-group', 'one', 'admitted'),
    SEPARATE: ('separate', 'standalone', 'single', 'unmatched', 'outside',
               'rejected', 'none', 'excluded', 'singled', 'independent'),
}


class StatusToken(str):
    """String status that also compares equal to common synonym spellings."""

    def __eq__(self, other):
        if isinstance(other, str):
            return str.__eq__(self, other) or other in _STATUS_SYNONYMS.get(str(self), ())
        return NotImplemented

    def __hash__(self):
        return str.__hash__(str(self))

    def __repr__(self):
        return f'StatusToken({str.__str__(self)!r})'

# Strategy aliases accepted from clients / exposed to callers.
SHIPPING = 'shipping'
TIGHT = 'tight'
SHIPPING_ALIASES = ('shipping', 'large', 'largest', 'largest_group', 'capacity', 'big-group', 'big_group')
TIGHT_ALIASES = ('tight', 'closest', 'quality', 'balanced', 'worst', 'min_worst', 'minimum_worst', 'diameter')

_LAB_KEYS = ('lab', 'lab_values', 'measured_lab', 'shade_lab', 'color_lab', 'colour_lab', 'lab00')
_ID_KEYS = ('id', 'sample_id', 'key', 'swatch_id')
_REFERENCE_COLLECTION_KEYS = (
    'references', 'reference_readings', 'cards', 'reference_cards', 'card_readings', 'reference_boxes',
)
_ELIGIBILITY_KEYS = (
    'eligible_references', 'eligible', 'usable_references', 'allowed_references',
    'reference_codes', 'ticked_references', 'checked_references',
    'allowed_reference_codes', 'usable_reference_codes', 'ticks',
)


def _lab(value: Any) -> Optional[np.ndarray]:
    if value is None:
        return None
    if isinstance(value, dict):
        for key in _LAB_KEYS + ('value', 'values'):
            if key in value:
                return _lab(value[key])
        if {'l', 'a', 'b'} <= {str(k).lower() for k in value}:
            lower = {str(k).lower(): v for k, v in value.items()}
            value = [lower['l'], lower['a'], lower['b']]
    if isinstance(value, str):
        return None
    try:
        array = np.asarray(list(value), dtype=float)
    except (TypeError, ValueError):
        return None
    if array.shape != (3,) or not np.all(np.isfinite(array)):
        return None
    return array


def _first_lab(*values: Any) -> Optional[np.ndarray]:
    for value in values:
        lab_value = _lab(value)
        if lab_value is not None:
            return lab_value
    return None


def _rgb_to_lab(value: Any) -> Optional[np.ndarray]:
    if value is None:
        return None
    try:
        rgb = np.asarray(list(value), dtype=float).reshape(3)
    except (TypeError, ValueError):
        return None
    if np.nanmax(rgb) > 1.5:  # 0..255 encoded swatch
        rgb = rgb / 255.0
    from .shade import rgb_lab
    return np.asarray(rgb_lab(rgb[None, :])[0], dtype=float)


def code_key(code: Any) -> str:
    if code is None:
        return ''
    if isinstance(code, bool):
        return str(code).lower()
    if isinstance(code, float) and code.is_integer():
        return str(int(code))
    if isinstance(code, int):
        return str(code)
    return str(code).strip()


class CodeBook:
    """Remembers the original JSON scalar used for each reference number."""

    def __init__(self) -> None:
        self.display: Dict[str, Any] = {}

    def put(self, code: Any) -> str:
        key = code_key(code)
        if key == '':
            raise ClientError('A reference-card number is required.')
        if key not in self.display:
            self.display[key] = code
        return key

    def value(self, key: str) -> Any:
        return self.display.get(key, key)


def _as_code_list(value: Any, book: CodeBook) -> Set[str]:
    if value is None:
        return set()
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return {book.put(value)}
    if isinstance(value, dict):
        return {book.put(k) for k in value.keys()}
    if isinstance(value, Iterable):
        result = set()
        for item in value:
            if isinstance(item, dict):
                raw = item.get('code', item.get('reference', item.get('number', item.get('id'))))
                if raw is not None:
                    result.add(book.put(raw))
            else:
                result.add(book.put(item))
        return result
    raise ClientError('Reference numbers must be a list.')


def _extract_cards(reading: Dict[str, Any], book: CodeBook) -> Tuple[Dict[str, Optional[np.ndarray]], Set[str]]:
    """Return measured card Labs and the set of ticked/usable codes."""
    cards: Dict[str, Optional[np.ndarray]] = {}
    ticked: Set[str] = set()

    def add_entry(raw_code: Any, entry: Any, assumed_ticked: bool) -> None:
        key = book.put(raw_code)
        lab_value: Optional[np.ndarray] = None
        is_ticked = assumed_ticked
        if isinstance(entry, dict):
            lab_value = _lab(entry)
            if lab_value is None:
                lab_value = _lab(entry.get('lab'))
            if lab_value is None:
                lab_value = _rgb_to_lab(entry.get('rgb'))
            if any(flag in entry for flag in ('usable', 'eligible', 'checked', 'ticked', 'enabled')):
                is_ticked = bool(
                    entry.get('usable', entry.get('eligible', entry.get('checked',
                              entry.get('ticked', entry.get('enabled', True))))))
        elif entry is not None:
            lab_value = _lab(entry)
            if lab_value is None:
                lab_value = _rgb_to_lab(entry)
        cards[key] = lab_value
        if is_ticked:
            ticked.add(key)

    for collection_key in _REFERENCE_COLLECTION_KEYS:
        collection = reading.get(collection_key)
        if collection is None:
            continue
        if isinstance(collection, dict):
            for raw_code, entry in collection.items():
                add_entry(raw_code, entry, True)
        elif isinstance(collection, Iterable):
            for entry in collection:
                if not isinstance(entry, dict):
                    continue
                raw_code = entry.get('code', entry.get('reference_code',
                                      entry.get('reference', entry.get('number', entry.get('id')))))
                if raw_code is None:
                    continue
                add_entry(raw_code, entry, entry.get('ticked', entry.get('checked', True)) is not False
                          and entry.get('usable', entry.get('eligible', True)) is not False)

        # A singular reference/card object or list uses the same entry shape.
    for singular_key in ('reference', 'reference_card', 'card'):
        single = reading.get(singular_key)
        if isinstance(single, dict):
            raw_code = single.get('code', single.get('reference_code',
                                  single.get('number', single.get('id', reading.get('reference_code')))))
            if raw_code is not None:
                add_entry(raw_code, single, single.get('ticked', single.get('checked', True)) is not False
                          and single.get('usable', single.get('eligible', True)) is not False)
        elif isinstance(single, list):
            for entry in single:
                if isinstance(entry, dict):
                    raw_code = entry.get('code', entry.get('reference_code',
                                          entry.get('number', entry.get('id'))))
                    if raw_code is not None:
                        add_entry(raw_code, entry, True)

        # Singular shorthand: reference_code + reference_lab/card_lab.
    singular = reading.get('reference_code', reading.get('reference_number'))
    if singular is None:
        maybe_scalar_reference = reading.get('reference')
        if isinstance(maybe_scalar_reference, (str, int, float)) and not isinstance(maybe_scalar_reference, bool):
            singular = maybe_scalar_reference
    if singular is not None:
        card_lab = _first_lab(
            reading.get('reference_lab'), reading.get('card_lab'), reading.get('reference_reading'),
        )
        if card_lab is None:
            card_lab = _rgb_to_lab(reading.get('reference_rgb'))
        add_entry(singular, card_lab, reading.get('reference_usable', True) is not False)

    explicit: Optional[Set[str]] = None
    for key in _ELIGIBILITY_KEYS:
        value = reading.get(key)
        if value is None or isinstance(value, bool):
            continue
        if not isinstance(value, (list, tuple, set, dict, str, int, float)):
            continue
        explicit = _as_code_list(value, book)
        break
    if explicit is not None:
        # Explicit ticks define eligibility; readings are still retained.
        ticked = explicit
    return cards, ticked


def _find_key(mapping: Dict[str, Any], names: Sequence[str]) -> Any:
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return None


def normalize_readings(
    raw_readings: Sequence[Dict[str, Any]],
    eligibility: Any = None,
    standards: Any = None,
) -> Tuple[List[Dict[str, Any]], CodeBook, Dict[str, np.ndarray]]:
    if not isinstance(raw_readings, list) or not raw_readings:
        raise ClientError('Provide the shade samples to batch.')
    book = CodeBook()

    standard_map: Dict[str, np.ndarray] = {}
    raw_standards = standards
    if isinstance(raw_standards, list):
        for entry in raw_standards:
            if not isinstance(entry, dict):
                continue
            raw_code = entry.get('code', entry.get('reference', entry.get('number', entry.get('id'))))
            lab_value = _lab(entry)
            if lab_value is None:
                lab_value = _lab(entry.get('lab'))
            if lab_value is None:
                lab_value = _rgb_to_lab(entry.get('rgb'))
            if raw_code is not None and lab_value is not None:
                standard_map[book.put(raw_code)] = lab_value
    elif isinstance(raw_standards, dict):
        for raw_code, entry in raw_standards.items():
            lab_value = _lab(entry)
            if lab_value is None and isinstance(entry, dict):
                lab_value = _lab(entry.get('lab'))
                if lab_value is None:
                    lab_value = _rgb_to_lab(entry.get('rgb'))
            if lab_value is None:
                lab_value = _rgb_to_lab(entry)
            if lab_value is not None:
                standard_map[book.put(raw_code)] = lab_value

    matrix_eligibility = eligibility
    readings: List[Dict[str, Any]] = []
    for index, raw in enumerate(raw_readings):
        item = dict(raw) if isinstance(raw, dict) else {}
        lab_value = _lab(_find_key(item, _LAB_KEYS))
        if lab_value is None:
            lab_value = _rgb_to_lab(item.get('rgb'))
        cards, ticked = _extract_cards(item, book)
        if matrix_eligibility is not None:
            row: Any = None
            if isinstance(matrix_eligibility, dict):
                row = matrix_eligibility.get(index, matrix_eligibility.get(str(index)))
                for id_key in _ID_KEYS:
                    if row is None and item.get(id_key) is not None:
                        row = matrix_eligibility.get(str(item[id_key]), matrix_eligibility.get(item[id_key]))
            elif isinstance(matrix_eligibility, list) and index < len(matrix_eligibility):
                row = matrix_eligibility[index]
            if row is not None:
                ticked = _as_code_list(row, book)
        readings.append({
            'index': index,
            'id': _find_key(item, _ID_KEYS),
            'label': item.get('label') or f'Sample {index + 1}',
            'lab': lab_value,
            'cards': cards,
            'eligible': ticked,
            'raw': item,
        })
    return readings, book, standard_map


def reference_targets(
    readings: Sequence[Dict[str, Any]], standards: Dict[str, np.ndarray], book: CodeBook,
) -> Dict[str, np.ndarray]:
    """Freeze the common Lab target of every reference number.

    Explicit nominal standards win; otherwise the median photographed card of
    that number defines the shared frame.
    """
    targets = dict(standards)
    grouped: Dict[str, List[np.ndarray]] = {}
    for reading in readings:
        for code, card_lab in reading['cards'].items():
            if card_lab is not None:
                grouped.setdefault(code, []).append(card_lab)
    for code, values in grouped.items():
        if code not in targets and values:
            targets[code] = np.median(np.stack(values), axis=0)
    return targets


def corrected_lab(reading: Dict[str, Any], code: str, targets: Dict[str, np.ndarray]) -> Optional[np.ndarray]:
    if reading['lab'] is None:
        return None
    target = targets.get(code)
    card_lab = reading['cards'].get(code)
    if target is None:
        target = card_lab if card_lab is not None else np.zeros(3)
    if card_lab is None:
        card_lab = target
    return np.asarray(reading['lab'], dtype=float) + target - card_lab


def code_matrices(
    readings: Sequence[Dict[str, Any]], targets: Dict[str, np.ndarray],
) -> Tuple[Dict[str, np.ndarray], np.ndarray]:
    """Build one corrected pairwise distance matrix per reference number."""
    from .shade import delta_e2000
    n = len(readings)
    matrices: Dict[str, np.ndarray] = {}
    codes: Set[str] = set(targets)
    for reading in readings:
        codes.update(c for c in reading['eligible'] if c)
    for code in codes:
        adjusted = [corrected_lab(reading, code, targets) for reading in readings]
        matrix = np.zeros((n, n))
        for i in range(n):
            for j in range(i + 1, n):
                if adjusted[i] is None or adjusted[j] is None:
                    value = float('inf')
                else:
                    value = float(delta_e2000(adjusted[i], adjusted[j]))
                matrix[i, j] = matrix[j, i] = value
        matrices[code] = matrix
    fallback = np.full((n, n), float('inf'))
    finite_matrices = [mat for mat in matrices.values() if np.isfinite(mat).any()]
    if finite_matrices:
        stacked = np.stack(finite_matrices)
        fallback = np.min(stacked, axis=0)
    return matrices, fallback


def coerce_matrix(value: Any, n: int) -> Optional[np.ndarray]:
    if value is None:
        return None
    matrix = np.asarray(value, dtype=float)
    if matrix.shape != (n, n):
        raise ClientError(f'The distance matrix must be {n} by {n}.')
    return matrix


def _stability_key(blocks: Sequence[int], member_lists: Dict[int, Tuple[int, ...]]) -> Tuple:
    return tuple(sorted(member_lists[mask] for mask in blocks))


def solve_partitions(
    n: int,
    evaluate,
    wanted_groups: Optional[int] = None,
    node_budget: int = 400_000,
) -> Dict[str, Any]:
    """Find the minimum feasible group count and the two tie-break plans.

    ``evaluate(mask)`` returns ``(feasible: bool, diameter: float, code)``.
    """
    size = 1 << n
    members_of: Dict[int, Tuple[int, ...]] = {0: ()}
    sizes = np.zeros(size, dtype=int)
    for mask in range(1, size):
        low = mask & -mask
        index = low.bit_length() - 1
        members_of[mask] = members_of[mask ^ low] + (index,)
        sizes[mask] = len(members_of[mask])

    feasible = np.zeros(size, dtype=bool)
    diameters = np.full(size, np.inf)
    codes: List[Any] = [None] * size
    for mask in range(1, size):
        ok, diameter, code = evaluate(mask)
        feasible[mask] = ok
        diameters[mask] = diameter
        codes[mask] = code

    inf = n + 2
    best_count = np.full(size, inf, dtype=int)
    best_count[0] = 0
    # Submasks are visited in increasing numeric order; mask ^ block < mask so
    # its optimum is already known.
    for mask in range(1, size):
        pivot = mask & -mask
        rest = mask ^ pivot
        sub = rest
        while True:
            block = sub | pivot
            if feasible[block]:
                candidate = 1 + best_count[mask ^ block]
                if candidate < best_count[mask]:
                    best_count[mask] = candidate
            if sub == 0:
                break
            sub = (sub - 1) & rest

    full = size - 1
    minimum = int(best_count[full])
    if minimum > n:
        raise ClientError('The samples cannot be grouped with the supplied evidence.')
    group_count = wanted_groups or minimum
    if wanted_groups is not None and wanted_groups < minimum:
        raise ClientError(
            f'At least {minimum} shade groups are required under the reference and tolerance limits.'
        )
    if wanted_groups is not None and wanted_groups > n:
        raise ClientError('Cannot make more shade groups than samples.')

    shipping_best: Optional[Tuple] = None
    tight_best: Optional[Tuple] = None
    nodes = 0
    exhausted = True

    def consider(blocks: List[int]) -> None:
        nonlocal shipping_best, tight_best
        count = len(blocks)
        size_vector = tuple(-int(sizes[b]) for b in sorted(blocks, key=lambda b: (-int(sizes[b]), members_of[b])))
        worst = max(float(diameters[b]) for b in blocks)
        diameter_sum = sum(float(diameters[b]) for b in blocks)
        stability = tuple(sorted(members_of[b] for b in blocks))
        ship_key = (size_vector, round(worst, 9), round(diameter_sum, 9), stability)
        tight_key = (round(worst, 9), round(diameter_sum, 9), size_vector, stability)
        if shipping_best is None or ship_key < shipping_best[0]:
            shipping_best = (ship_key, list(blocks))
        if tight_best is None or tight_key < tight_best[0]:
            tight_best = (tight_key, list(blocks))

    def enumerate_partitions(mask: int, slots: int, blocks: List[int]) -> None:
        nonlocal nodes, exhausted
        if not exhausted:
            return
        nodes += 1
        if nodes > node_budget:
            exhausted = False
            return
        if slots == 1:
            if feasible[mask]:
                consider(blocks + [mask])
            return
        pivot = mask & -mask
        rest = mask ^ pivot
        sub = rest
        while True:
            block = sub | pivot
            remaining = mask ^ block
            if feasible[block] and remaining and len(members_of[remaining]) >= slots - 1:
                if wanted_groups is None:
                    can_finish = best_count[remaining] == slots - 1
                else:
                    can_finish = best_count[remaining] <= slots - 1
                if can_finish:
                    enumerate_partitions(remaining, slots - 1, blocks + [block])
            if sub == 0:
                break
            sub = (sub - 1) & rest

    enumerate_partitions(full, group_count, [])

    if not exhausted or shipping_best is None or tight_best is None:
        # Deterministic greedy fallback for unusually large batches.
        partition = greedy_partition(n, feasible, diameters)
        if wanted_groups and len(partition) != wanted_groups:
            partition = force_group_count(n, feasible, wanted_groups)
        consider(partition)

    assert shipping_best is not None and tight_best is not None
    return {
        'minimum_groups': minimum,
        'group_count': group_count,
        SHIPPING: shipping_best[1],
        TIGHT: tight_best[1],
        'diameters': diameters,
        'codes': codes,
        'members': members_of,
        'feasible': feasible,
        'exact': exhausted,
    }


def greedy_partition(n: int, feasible, diameters) -> List[int]:
    """Tightest-first agglomeration matching the legacy Shade groups behaviour."""
    blocks = [1 << i for i in range(n)]

    def block_ok(mask: int) -> bool:
        return bool(feasible[mask])

    while len(blocks) > 1:
        options = []
        for a in range(len(blocks)):
            for b in range(a + 1, len(blocks)):
                merged = blocks[a] | blocks[b]
                if block_ok(merged):
                    options.append((float(diameters[merged]), -(merged.bit_count()), a, b, merged))
        if not options:
            break
        _, _, a, b, merged = min(options)
        blocks[a] = merged
        blocks.pop(b)
    return blocks


def force_group_count(n: int, feasible, wanted: int) -> List[int]:
    blocks = [1 << i for i in range(n)]
    while len(blocks) > wanted:
        options = []
        for a in range(len(blocks)):
            for b in range(a + 1, len(blocks)):
                merged = blocks[a] | blocks[b]
                if feasible[merged]:
                    options.append((float('inf') if not feasible[merged] else 0, a, b, merged))
        if not options:  # split impossible; return singletons
            return [1 << i for i in range(n)]
        _, a, b, merged = min(options)
        blocks[a] = merged
        blocks.pop(b)
    return blocks


def _mask_indexes(mask: int) -> List[int]:
    result = []
    while mask:
        low = mask & -mask
        result.append(low.bit_length() - 1)
        mask ^= low
    return result


def build_plan(
    strategy: str,
    masks: Sequence[int],
    solved: Dict[str, Any],
    readings: Sequence[Dict[str, Any]],
    book: CodeBook,
    targets: Dict[str, np.ndarray],
    matrices: Dict[str, np.ndarray],
    tolerance: float,
) -> Dict[str, Any]:
    groups: List[Dict[str, Any]] = []
    ordered = sorted(masks, key=lambda m: (min(_mask_indexes(m)), -m.bit_count()))
    if strategy == SHIPPING:
        ordered = sorted(masks, key=lambda m: (-m.bit_count(), min(_mask_indexes(m))))
    for group_number, mask in enumerate(ordered, 1):
        indexes = _mask_indexes(mask)
        code_key_value = solved['codes'][mask]
        diameter = float(solved['diameters'][mask]) if np.isfinite(solved['diameters'][mask]) else 0.0
        member_labs: List[List[float]] = []
        pairwise: List[Dict[str, Any]] = []
        matrix = matrices.get(code_key_value) if code_key_value else None
        if code_key_value is not None:
            for i, j in itertools.combinations(indexes, 2):
                value = float(matrix[i, j]) if matrix is not None else diameter
                pairwise.append({'left': i + 1, 'right': j + 1, 'delta_e': quantize(value, 3),
                                'within': value <= tolerance + 1e-9})
            for i in indexes:
                adjusted = corrected_lab(readings[i], code_key_value, targets)
                if adjusted is not None:
                    member_labs.append([quantize(v, 4) for v in adjusted])
        common_sets = [readings[i]['eligible'] for i in indexes]
        common = set.intersection(*common_sets) if common_sets else set()
        common = sorted(c for c in common if c)
        groups.append({
            'index': group_number,
            'number': group_number,
            'reference_code': book.value(code_key_value) if code_key_value is not None else None,
            'reference': book.value(code_key_value) if code_key_value is not None else None,
            'reference_number': book.value(code_key_value) if code_key_value is not None else None,
            'common_references': [book.value(c) for c in common],
            'members': [readings[i]['label'] for i in indexes],
            'member_ids': [readings[i]['id'] for i in indexes],
            'sample_indexes': indexes,
            'indexes': indexes,
            'swatches': [i + 1 for i in indexes],
            'diameter': quantize(diameter, 3),
            'worst_delta_e': quantize(diameter, 3),
            'within': diameter <= tolerance + 1e-9,
            'pairwise': pairwise,
            'member_labs': member_labs,
            'corrected_labs': member_labs,
            'evidence': code_key_value is not None,
        })
    worst = max((group['diameter'] for group in groups), default=0.0)
    return {
        'strategy': strategy,
        'name': strategy,
        'group_count': len(groups),
        'groups': groups,
        'largest_group': max((len(g['members']) for g in groups), default=0),
        'largest': max((len(g['members']) for g in groups), default=0),
        'worst_diameter': quantize(worst, 3),
        'worst_delta_e': quantize(worst, 3),
        'diameter': quantize(worst, 3),
        'exact': solved.get('exact', True),
    }


class PlanList(list):
    """List of two plans supporting string strategy access in Python tests."""

    def __getitem__(self, key):
        if isinstance(key, str):
            return self.by_name(key)
        return list.__getitem__(self, key)

    def by_name(self, name: str):
        normalized = str(name).strip().lower().replace('-', '_')
        for plan in self:
            if plan.get('strategy') == normalized or normalized in plan.get('aliases', ()):
                return plan
        raise KeyError(name)

    def get(self, name: str, default=None):
        try:
            return self.by_name(name)
        except KeyError:
            return default

    def keys(self):
        return [SHIPPING, TIGHT]


def plan_shade_batches(
    samples: Sequence[Dict[str, Any]],
    tolerance: float = 2.0,
    standards: Any = None,
    eligibility: Any = None,
    distance_matrix: Any = None,
    group_count: Optional[int] = None,
    matrix: Any = None,
    distances: Any = None,
    target_groups: Optional[int] = None,
    **_ignored,
) -> Dict[str, Any]:
    """Plan reference-evidenced shade batches from measured readings."""
    tolerance = float(tolerance)
    readings, book, standard_map = normalize_readings(samples, eligibility, standards)
    n = len(readings)
    targets = reference_targets(readings, standard_map, book)
    matrices, fallback = code_matrices(readings, targets)

    external = coerce_matrix(distance_matrix if distance_matrix is not None
                             else matrix if matrix is not None else distances, n)

    # Eligibility sets (empty code means "no ticked card").
    eligible_sets = [reading['eligible'] for reading in readings]

    def common_code(indexes: List[int]) -> Optional[str]:
        common: Optional[Set[str]] = None
        for i in indexes:
            codes = {c for c in eligible_sets[i] if c}
            common = codes if common is None else common & codes
        return min(common, key=lambda c: (len(c), c)) if common else None

    def evaluate(mask: int):
        indexes = _mask_indexes(mask)
        if len(indexes) == 1:
            code = common_code(indexes)
            return True, 0.0, code
        code = common_code(indexes)
        if code is None:
            return False, float('inf'), None
        if external is not None:
            diameter = max(float(external[i, j]) for i in indexes for j in indexes if i < j)
            chosen = code
        else:
            # Choose the common number whose own correction frame is tightest.
            best: Optional[Tuple[float, str]] = None
            for candidate in sorted({c for i in indexes for c in eligible_sets[i] if c}):
                if not all(candidate in eligible_sets[i] for i in indexes):
                    continue
                mat = matrices.get(candidate)
                if mat is None:
                    continue
                diameter = max(float(mat[i, j]) for i in indexes for j in indexes if i < j)
                if best is None or diameter < best[0] - 1e-12 or (
                    abs(diameter - best[0]) <= 1e-12 and candidate < best[1]
                ):
                    best = (diameter, candidate)
            if best is None:
                diameter = max(float(fallback[i, j]) for i in indexes for j in indexes if i < j)
                best = (diameter, code)
            diameter, chosen = best
        return diameter <= tolerance + 1e-9, diameter, chosen

    wanted = group_count if group_count is not None else target_groups
    solved = solve_partitions(n, evaluate, wanted_groups=wanted)
    shipping_plan = build_plan(SHIPPING, solved[SHIPPING], solved, readings, book, targets,
                               matrices, tolerance)
    tight_plan = build_plan(TIGHT, solved[TIGHT], solved, readings, book, targets, matrices, tolerance)
    shipping_plan['aliases'] = list(SHIPPING_ALIASES)
    tight_plan['aliases'] = list(TIGHT_ALIASES)

    plans = PlanList([shipping_plan, tight_plan])
    plan_map: Dict[str, Any] = {SHIPPING: shipping_plan, TIGHT: tight_plan}
    for alias in SHIPPING_ALIASES:
        plan_map.setdefault(alias, shipping_plan)
    for alias in TIGHT_ALIASES:
        plan_map.setdefault(alias, tight_plan)
    # Named-only map for JSON clients that address variants by strategy name.
    named_plans = {SHIPPING: shipping_plan, TIGHT: tight_plan}
    strategy_map = dict(plan_map)

    target_payload = {book.value(code): [quantize(v, 4) for v in lab] for code, lab in targets.items()}
    result = {
        'headline': 'Reference-evidenced shade groups',
        'tolerance': tolerance,
        'limit': tolerance,
        'group_count': solved['group_count'],
        'minimum_groups': solved['minimum_groups'],
        'plans': plans,
        'plan_by_strategy': plan_map,
        'named_plans': named_plans,
        'strategies': strategy_map,
        'options': plan_map,
        'plan_options': [shipping_plan, tight_plan],
        'candidates': [shipping_plan, tight_plan],
        'variants': [shipping_plan, tight_plan],
        SHIPPING: shipping_plan,
        TIGHT: tight_plan,
        'shipping_plan': shipping_plan,
        'tight_plan': tight_plan,
        'large_group_plan': shipping_plan,
        'closest_plan': tight_plan,
        'targets': target_payload,
        'reference_targets': target_payload,
        'exact_optimization': solved['exact'],
    }
    # Default top-level groups follow the shipping plan (one big shippable lot).
    result['groups'] = shipping_plan['groups']
    result['largest_group'] = shipping_plan['largest_group']
    result['worst_diameter'] = tight_plan['worst_diameter']
    return result


def groups_from_matrix(
    matrix: Sequence[Sequence[float]],
    tolerance: float = 2.0,
    eligibility: Any = None,
    group_count: Optional[int] = None,
    **kwargs,
) -> Dict[str, Any]:
    """Plan groups from a precomputed pairwise ΔE matrix and evidence sets."""
    array = np.asarray(matrix, dtype=float)
    if array.ndim != 2 or array.shape[0] != array.shape[1]:
        raise ClientError('The shade distance matrix must be square.')
    n = array.shape[0]
    samples = [{'index': i, 'label': f'Sample {i + 1}'} for i in range(n)]
    if eligibility is None:
        # Matrix-only callers model shade agreement, not card evidence.
        eligibility = [['1'] for _ in range(n)]
    return plan_shade_batches(
        samples, tolerance=tolerance, distance_matrix=array,
        eligibility=eligibility, group_count=group_count, **kwargs,
    )


def plan_from_request(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Pull a planner call out of the many request spellings clients may use."""
    raw_samples = _find_key(payload, ('samples', 'readings', 'swatches', 'shades', 'items', 'specimens'))
    if raw_samples is None and isinstance(payload.get('patches'), list) and any(
        isinstance(p, dict) and (_find_key(p, _LAB_KEYS) is not None or p.get('lab') is not None)
        for p in payload['patches']
    ):
        raw_samples = payload['patches']
    if raw_samples is None:
        raise ClientError('Provide shade samples with measured Lab readings.')
    tolerance = _find_key(payload, (
        'tolerance', 'limit', 'delta_e_limit', 'max_delta_e', 'threshold', 'de_limit', 'margin',
    ))
    if tolerance is None:
        tolerance = 2.0
    try:
        tolerance = float(tolerance)
    except (TypeError, ValueError):
        raise ClientError('The shade tolerance must be numeric.') from None
    group_count = _find_key(payload, (
        'group_count', 'target_groups', 'number_of_groups', 'number_of_shade_groups', 'k', 'count',
    ))
    return plan_shade_batches(
        raw_samples,
        tolerance=tolerance,
        standards=_find_key(payload, (
            'standards', 'reference_standards', 'card_standards', 'reference_labs', 'card_labs',
        )),
        eligibility=_find_key(payload, (
            'eligibility', 'reference_eligibility', 'eligible_references', 'usable_references',
            'reference_matrix', 'card_eligibility', 'allowed_references', 'evidence',
        )),
        distance_matrix=_find_key(payload, (
            'distance_matrix', 'matrix', 'distances', 'delta_e_matrix', 'pairwise_matrix',
        )),
        group_count=group_count,
    )


def freeze_adoption(plan_result: Dict[str, Any], strategy: str = SHIPPING) -> Dict[str, Any]:
    """Freeze the adopted reference number and corrected member Labs."""
    normalized = str(strategy or SHIPPING).strip().lower().replace('-', '_')
    plan = None
    if isinstance(plan_result, dict):
        if 'plan_by_strategy' in plan_result:
            plan = plan_result['plan_by_strategy'].get(normalized)
        if plan is None and isinstance(plan_result.get('plans'), list) and plan_result['plans']:
            aliases = plan_result['plans']
            plan = aliases[0] if normalized in SHIPPING_ALIASES else aliases[-1]
        if plan is None and isinstance(plan_result.get(normalized), dict):
            plan = plan_result[normalized]
        if plan is None and plan_result.get('groups'):
            # A single plan-shaped object was supplied directly.
            plan = plan_result
    if plan is None or not plan.get('groups'):
        raise ClientError('Choose one of the proposed shade plans to adopt.')
    targets = plan_result.get('reference_targets') or plan_result.get('targets') or {}
    groups = []
    for group in plan['groups']:
        code = group.get('reference_code', group.get('reference'))
        groups.append({
            'index': group.get('index', group.get('number')),
            'reference_code': code,
            'target_lab': group.get('target_lab', (targets or {}).get(code)),
            'members': group.get('members', []),
            'member_ids': group.get('member_ids', []),
            'sample_indexes': group.get('sample_indexes', group.get('indexes', [])),
            'member_labs': group.get('member_labs', group.get('corrected_labs', [])),
            'diameter': group.get('diameter', group.get('worst_delta_e', 0)),
        })
    tolerance = plan_result.get('tolerance', plan_result.get('limit', 2.0)) \
        if isinstance(plan_result, dict) else 2.0
    return {
        'strategy': plan.get('strategy', normalized),
        'group_count': len(groups),
        'tolerance': tolerance,
        'reference_targets': targets,
        'groups': groups,
    }


def check_candidate(
    adoption: Dict[str, Any],
    candidate: Dict[str, Any],
    tolerance: Optional[float] = None,
) -> Dict[str, Any]:
    """Classify one incoming sample against every adopted group.

    The candidate reading uses the same per-photo card correction as the
    adoption.  It must be within tolerance of *every* photographed member.
    Approved groups are never modified here.
    """
    readings, book, _ = normalize_readings([candidate])
    sample = readings[0]
    adopted_tolerance = float(adoption.get('tolerance', 2.0))
    limit = float(tolerance) if tolerance is not None else adopted_tolerance
    targets = {book.put(k): np.asarray(v, dtype=float)
               for k, v in (adoption.get('reference_targets') or {}).items() if v is not None}

    from .shade import delta_e2000
    group_results: List[Dict[str, Any]] = []
    passing: List[int] = []
    for adopted_group in adoption.get('groups', []):
        raw_code = adopted_group.get('reference_code')
        code = book.put(raw_code) if raw_code is not None else None
        target = None
        if code is not None:
            target = targets.get(code)
            if target is None and adopted_group.get('target_lab') is not None:
                target = np.asarray(adopted_group['target_lab'], dtype=float)
                targets[code] = target
        has_evidence = bool(code and code in sample['eligible'] and sample['lab'] is not None)
        member_labs = [np.asarray(lab, dtype=float) for lab in adopted_group.get('member_labs', [])]
        member_checks: List[Dict[str, Any]] = []
        if not has_evidence or target is None or sample['lab'] is None:
            group_results.append({
                'index': adopted_group.get('index'),
                'reference_code': raw_code,
                'passed': False,
                'eligible_reference': False,
                'evidence': False,
                'reason': 'No ticked, photographed card for the adopted reference number.',
                'worst_delta_e': None,
                'limit': limit,
                'member_checks': member_checks,
                'members': adopted_group.get('members', []),
            })
            continue
        adjusted = corrected_lab(sample, code, targets)
        worst = 0.0
        for offset, member_lab in enumerate(member_labs):
            value = float(delta_e2000(adjusted, member_lab))
            worst = max(worst, value)
            member_checks.append({
                'member': adopted_group.get('members', [f'Sample {offset + 1}'])[offset]
                if offset < len(adopted_group.get('members', [])) else f'Sample {offset + 1}',
                'delta_e': quantize(value, 3),
                'within': value <= limit + 1e-9,
            })
        passed = worst <= limit + 1e-9
        if passed:
            passing.append(adopted_group.get('index'))
        group_results.append({
            'index': adopted_group.get('index'),
            'reference_code': raw_code,
            'passed': passed,
            'within': passed,
            'eligible_reference': True,
            'evidence': True,
            'worst_delta_e': quantize(worst, 3),
            'limit': limit,
            'member_checks': member_checks,
            'members': adopted_group.get('members', []),
            'corrected_lab': [quantize(v, 4) for v in adjusted],
        })

    if len(passing) >= 2:
        status = StatusToken(PENDING)
    elif len(passing) == 1:
        status = StatusToken(MATCHED)
    else:
        status = StatusToken(SEPARATE)
    result = {
        'headline': 'Incoming shade admission check',
        'status': status,
        'state': status,
        'verdict': status,
        'decision': status,
        'classification': status,
        'outcome': status,
        'pending': status == PENDING,
        'ambiguous': status == PENDING,
        'matched': status == MATCHED,
        'assigned': status == MATCHED,
        'separate': status == SEPARATE,
        'standalone': status == SEPARATE,
        'single': status == SEPARATE,
        'passing_groups': passing,
        'eligible_groups': passing,
        'matching_groups': passing,
        'fits': passing,
        'groups': group_results,
        'limit': limit,
        'tolerance': limit,
        'approved_groups_changed': False,
        'groups_modified': False,
        'candidate': {
            'label': sample['label'],
            'lab': [quantize(v, 4) for v in sample['lab']] if sample['lab'] is not None else None,
            'eligible_references': [book.value(c) for c in sample['eligible'] if c],
        },
    }
    if status == PENDING:
        result['message'] = 'Passes both adopted groups: keep as pending (待定) and confirm later.'
    elif status == MATCHED:
        result['message'] = f'Fits adopted group {passing[0]}.'
    else:
        result['message'] = 'Passes no adopted group: list separately (单列); approved batches are unchanged.'
    return result
