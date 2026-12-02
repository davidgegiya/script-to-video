"""Compare same-window measurements from a versioned mix. Read a JSON array on stdin."""
import json
import math
import sys


def compare(event):
    for key in ('source', 'start', 'window_ms'):
        if key not in event:
            raise ValueError(f'Missing {key} in measurement')
    if event['window_ms'] <= 0 or not math.isfinite(event['window_ms']):
        raise ValueError('Measurement window must be finite and positive')
    accent = event.get('event_rms_dbfs')
    bed = event.get('bed_rms_dbfs')
    if accent is None or bed is None:
        return dict(event, event_minus_bed_db=None, finding='unmeasured')
    if not all(math.isfinite(level) for level in (accent, bed)):
        raise ValueError('Use null for unavailable measurements')
    delta = accent - bed
    return dict(event, event_minus_bed_db=round(delta, 2),
                finding='check_foreground_role' if delta <= 0 else 'above_bed_in_window')


if __name__ == '__main__':
    json.dump([compare(event) for event in json.load(sys.stdin)], sys.stdout,
              ensure_ascii=False, indent=2, allow_nan=False)
    sys.stdout.write('\n')
