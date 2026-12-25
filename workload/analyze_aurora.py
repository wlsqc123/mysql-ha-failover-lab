"""Summarize writer switches. Recovery means the first commit served by the new writer."""
import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import statistics

METRICS = ('write_resume_seconds', 'write_gap_seconds', 'role_change_observed_seconds', 'dns_change_observed_seconds')


def stamp(event):
    return datetime.fromisoformat(event['time_utc'])


def summarize(cluster_events, client_events, verifications):
    requested = next(e for e in cluster_events if e['event'] == 'failover_requested')
    start, old_writer = stamp(requested), requested['old_writer']
    after = [e for e in cluster_events if stamp(e) >= start]
    acks = sorted((e for e in client_events if e['event'] == 'commit_ack'), key=stamp)
    # The old writer may keep committing after the request, so time alone cannot mark recovery.
    first_new = next((e for e in acks if stamp(e) >= start and e['server_id'] != old_writer), None)
    old_acks = [e for e in acks if e['server_id'] == old_writer]
    last_old = next((e for e in reversed(old_acks) if first_new and stamp(e) <= stamp(first_new)), None)
    new_writer = first_new['server_id'] if first_new else None
    role = next((e for e in after if e['event'] == 'role' and e['writer'] and e['server_id'] != old_writer), None)
    dns = next((e for e in after if e['event'] == 'dns' and e['instance'] not in (None, old_writer)), None)
    errors = [e for e in client_events if e['event'] == 'attempt_error' and stamp(e) >= start]

    def elapsed(event):
        return (stamp(event) - start).total_seconds() if event else None

    report = {
        'old_writer': old_writer, 'new_writer': new_writer,
        'failover_requested_utc': requested['time_utc'],
        'write_resume_seconds': elapsed(first_new),
        'write_gap_seconds': (stamp(first_new) - stamp(last_old)).total_seconds() if last_old else None,
        'role_change_observed_seconds': elapsed(role),
        'dns_change_observed_seconds': elapsed(dns),
        'acks_before_request': sum(stamp(e) < start for e in acks),
        'old_writer_acks_after_request': sum(stamp(e) >= start for e in old_acks),
        'old_writer_acks_after_resume': sum(bool(first_new) and stamp(e) > stamp(first_new) for e in old_acks),
        'error_attempts_by_errno': dict(Counter(str(e.get('errno')) for e in errors)),
        'unknown_commit_attempts': sum(e['unknown_commit'] for e in errors),
        'verifications': verifications,
    }
    report['passed'] = bool(verifications and all(v['passed'] for v in verifications.values())
                            and first_new and last_old and role and report['acks_before_request'])
    return report


def write_report(directory, report):
    (Path(directory) / 'aurora-summary.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')


def aggregate(reports):
    """Report median and range only; five runs are too few for percentiles. Failed runs stay visible."""
    result = {'runs': len(reports), 'passed_runs': sum(r['passed'] for r in reports)}
    for metric in METRICS:
        values = [r[metric] for r in reports if r[metric] is not None]
        result[metric] = {'n': len(values), 'median': statistics.median(values), 'min': min(values),
                          'max': max(values)} if values else {'n': 0}
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Aggregate finished runs.')
    parser.add_argument('directories', nargs='+', type=Path)
    paths = [d / 'aurora-summary.json' for d in parser.parse_args().directories]
    print(json.dumps(aggregate([json.loads(p.read_text(encoding='utf-8')) for p in paths]), indent=2))
