import math

import numpy as np
from scipy import ndimage, signal

from .values import ClientError, pearson, quantize


def smooth(values, width):
    if width <= 1:
        return np.asarray(values, dtype=np.float64)
    return ndimage.uniform_filter1d(np.asarray(values, dtype=np.float64), size=width, mode='nearest')


def local_extrema(values, distance=2, prominence=0.0, minimum=None):
    candidates, properties = signal.find_peaks(
        values, distance=distance, prominence=prominence, height=minimum
    )
    return [(int(index), float(weight)) for index, weight in zip(candidates, properties['prominences'])]


def parabolic_peak(values, position):
    if not 0 < position < len(values) - 1:
        return float(position)
    left, peak, right = values[position - 1:position + 2]
    divisor = left + right - 2 * peak
    if not np.isfinite(divisor) or abs(divisor) < 1e-12:
        return float(position)
    return position + float(np.clip((left - right) / (2 * divisor), -0.5, 0.5))


def detrend(values, order=1):
    indexes = np.linspace(-1.0, 1.0, len(values))
    coefficients = np.polynomial.polynomial.polyfit(indexes, values, order)
    return np.asarray(values) - np.polynomial.polynomial.polyval(indexes, coefficients)


def period_profile(values, minimum, maximum):
    values = detrend(np.asarray(values, dtype=np.float64))
    maximum = min(maximum, len(values) * 2 // 3)
    if minimum >= maximum:
        raise ClientError('The sample is too short for the requested period range.')
    result = np.full(maximum + 1, np.nan)
    result[0] = 1
    for offset in range(minimum, maximum + 1):
        match = pearson(values[:-offset], values[offset:])
        if match is not None:
            result[offset] = match
    return result


def period_peaks(profile, minimum, limit=8, lower_correlation=0.22):
    candidates = []
    for offset in range(minimum, len(profile)):
        score = profile[offset]
        previous = profile[offset - 1] if np.isfinite(profile[offset - 1]) else -1.1
        following = profile[offset + 1] if offset + 1 < len(profile) else -1.1
        if np.isfinite(score) and score >= lower_correlation and score >= previous and score > following:
            candidates.append({
                'period_px': quantize(parabolic_peak(profile, offset), 3),
                'correlation': quantize(score),
                'integer_lag': offset,
            })
    candidates.sort(key=lambda item: (-item['correlation'], item['period_px']))
    return candidates[:limit]


def fundamental_candidate(candidates, proximity=0.085, retained=0.9):
    if not candidates:
        return None
    best = candidates[0]
    score_floor = best['correlation'] * retained
    for candidate in sorted(candidates, key=lambda item: item['period_px']):
        multiple = best['period_px'] / candidate['period_px']
        if candidate['correlation'] >= score_floor and abs(multiple - round(multiple)) <= proximity:
            return candidate
    return best


def line_samples(points, values, bucket_count=240):
    size = len(values)
    if size == 0:
        return []
    stride = max(1, math.ceil(size / bucket_count))
    records = []
    for start in range(0, size, stride):
        stop = min(start + stride, size)
        section = np.asarray(values[start:stop])
        valid = section[np.isfinite(section)]
        records.append({
            'at': quantize(points[(start + stop - 1) // 2], 3),
            'low': quantize(valid.min()) if len(valid) else None,
            'high': quantize(valid.max()) if len(valid) else None,
            'value': quantize(np.median(valid)) if len(valid) else None,
        })
    return records


def standardize(values):
    values = np.asarray(values, dtype=np.float64)
    shifted = values - values.mean()
    deviation = np.sqrt(np.mean(shifted * shifted))
    return shifted / deviation if deviation > 1e-9 else np.zeros_like(values)
