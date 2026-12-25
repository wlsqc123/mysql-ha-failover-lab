"""Aggregate repeated Primary kills. Failed or unfinished runs are listed, never dropped."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import statistics

ELECTED = re.compile(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+)Z .*A new primary with address (mysql-\d)')
METRICS = ('election_seconds', 'write_resume_seconds', 'write_gap_seconds', 'longest_later_gap_seconds')


def read_text(path):
    raw = path.read_bytes()  # Windows PowerShell redirects as UTF-16.
    return raw.decode('utf-16' if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else 'utf-8-sig', errors='replace')


def measure(summary, client_events, server_log):
    start = datetime.fromisoformat(summary['injection_requested_utc'])
    resumed = datetime.fromisoformat(summary['first_write_success_observed_utc'])
    acks = sorted(datetime.fromisoformat(e['time_utc']) for e in client_events if e['event'] == 'commit_ack')
    elections = [datetime.fromisoformat(m[1] + '+00:00') for m in ELECTED.finditer(server_log)]
    elected = min((t for t in elections if t >= start), default=None)
    later = [(b - a).total_seconds() for a, b in zip(acks, acks[1:]) if a >= resumed]
    return {
        'target': summary['target'], 'new_primary': summary['new_primary'], 'passed': summary['passed'],
        'election_seconds': (elected - start).total_seconds() if elected else None,
        'write_resume_seconds': (resumed - start).total_seconds(),
        'write_gap_seconds': (resumed - max(t for t in acks if t < resumed)).total_seconds(),
        'longest_later_gap_seconds': max(later, default=None),
        'error_attempts': summary['error_attempts'], 'unknown_commit_attempts': summary['unknown_commit_attempts'],
        **{k: summary[k] for k in ('verified_committed_requests', 'missing_acknowledged_requests',
                                   'duplicate_grants', 'balance_mismatches', 'failed_requests')},
    }


def aggregate(runs):
    result = {'runs': len(runs), 'passed_runs': sum(bool(r.get('passed')) for r in runs)}
    for metric in METRICS:
        values = [r[metric] for r in runs if r.get(metric) is not None]
        result[metric] = {'n': len(values), 'median': statistics.median(values), 'min': min(values),
                          'max': max(values)} if values else {'n': 0}
    return result


def main(batch):
    runs = []
    for name in (batch / 'runs.txt').read_text(encoding='ascii').split():
        directory = batch.parent / name
        try:
            summary = json.loads((directory / 'failover-summary.json').read_text(encoding='utf-8'))
            events = [json.loads(line) for line in (directory / 'events.jsonl').read_text(encoding='utf-8').splitlines()]
            runs.append({'run_id': name, **measure(summary, events, read_text(directory / 'services.log'))})
        except (OSError, TypeError, ValueError) as error:
            runs.append({'run_id': name, 'passed': False, 'error': str(error)})
    report = {**aggregate(runs), 'details': runs}
    (batch / 'summary.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('batch', type=Path)
    main(parser.parse_args().batch)
