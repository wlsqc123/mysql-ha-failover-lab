import unittest

from workload.analyze_repeats import aggregate, measure


def at(second):
    return f'2026-12-26T00:00:{second:02d}.000000+00:00'


class RepeatSummaryTests(unittest.TestCase):
    def test_times_start_at_injection_and_old_elections_are_ignored(self):
        summary = {'target': 'mysql-1', 'new_primary': 'mysql-2', 'passed': True,
                   'injection_requested_utc': at(10), 'first_write_success_observed_utc': at(40),
                   'error_attempts': 5, 'unknown_commit_attempts': 0, 'verified_committed_requests': 3,
                   'missing_acknowledged_requests': 0, 'duplicate_grants': 0, 'balance_mismatches': 0,
                   'failed_requests': 0}
        log = '\n'.join(f"db | 2026-12-26T00:00:{s}.000000Z 0 [System] 'A new primary with address {n}:3306 was elected.'"
                        for s, n in (('05', 'mysql-1'), ('33', 'mysql-2')))
        acks = [{'event': 'commit_ack', 'time_utc': at(s)} for s in (9, 11, 40, 42)]
        result = measure(summary, acks, log)
        self.assertEqual([result[k] for k in ('election_seconds', 'write_resume_seconds', 'write_gap_seconds',
                                              'longest_later_gap_seconds')], [23, 30, 29, 2])

    def test_failed_run_is_counted(self):
        result = aggregate([{'passed': True, 'write_resume_seconds': 30}, {'passed': False, 'error': 'x'}])
        self.assertEqual((result['runs'], result['passed_runs']), (2, 1))
        self.assertEqual(result['write_resume_seconds']['n'], 1)
