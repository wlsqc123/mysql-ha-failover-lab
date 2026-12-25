import unittest

from workload.analyze_aurora import aggregate, summarize


def event(name, second, **extra):
    return {'event': name, 'time_utc': f'2026-12-26T00:00:{second:02d}+00:00', **extra}


class AuroraSummaryTests(unittest.TestCase):
    cluster = [event('failover_requested', 10, old_writer='db-1'),
               event('dns', 11, instance='db-1'),
               event('role', 15, server_id='db-2', writer=True),
               event('dns', 18, instance='db-2')]
    good = {'db-1': {'passed': True}, 'db-2': {'passed': True}}

    def test_old_writer_commit_after_request_is_not_recovery(self):
        clients = [event('commit_ack', 9, server_id='db-1'), event('commit_ack', 12, server_id='db-1'),
                   event('attempt_error', 13, errno=2003, unknown_commit=False),
                   event('attempt_error', 14, errno=2013, unknown_commit=True),
                   event('commit_ack', 20, server_id='db-2')]
        report = summarize(self.cluster, clients, self.good)
        self.assertEqual(report['write_resume_seconds'], 10)
        self.assertEqual(report['write_gap_seconds'], 8)
        self.assertEqual(report['role_change_observed_seconds'], 5)
        self.assertEqual(report['dns_change_observed_seconds'], 8)
        self.assertEqual(report['old_writer_acks_after_request'], 1)
        self.assertEqual(report['error_attempts_by_errno'], {'2003': 1, '2013': 1})
        self.assertEqual(report['unknown_commit_attempts'], 1)
        self.assertTrue(report['passed'])

    def test_without_new_writer_commit_the_run_fails(self):
        report = summarize(self.cluster, [event('commit_ack', 9, server_id='db-1'),
                                          event('commit_ack', 12, server_id='db-1')], self.good)
        self.assertIsNone(report['write_resume_seconds'])
        self.assertFalse(report['passed'])

    def test_one_failed_instance_check_fails_the_run(self):
        clients = [event('commit_ack', 9, server_id='db-1'), event('commit_ack', 20, server_id='db-2')]
        self.assertFalse(summarize(self.cluster, clients, {**self.good, 'db-2': {'passed': False}})['passed'])

    def test_aggregate_keeps_failed_runs_visible(self):
        def report(value, passed=True):
            return {'passed': passed, 'write_resume_seconds': value, 'write_gap_seconds': value,
                    'role_change_observed_seconds': value, 'dns_change_observed_seconds': None}
        result = aggregate([report(5), report(9), report(None, False), report(7)])
        self.assertEqual((result['runs'], result['passed_runs']), (4, 3))
        self.assertEqual(result['write_resume_seconds'], {'n': 3, 'median': 7, 'min': 5, 'max': 9})
        self.assertEqual(result['dns_change_observed_seconds'], {'n': 0})
