from datetime import datetime, timedelta, timezone
import unittest
from unittest import mock

from workload import rds_pitr
from workload.rds_pitr import RdsProvider, check

T = datetime(2026, 12, 26, 3, 0, tzinfo=timezone.utc)


class CheckTest(unittest.TestCase):
    good = {'r1': (1, 100), 'r2': (2, 50)}

    def test_exact_copy_passes(self):
        self.assertTrue(check((dict(self.good), {1: 100, 2: 50}), self.good, [1, 2])['passed'])

    def test_each_defect_fails(self):
        cases = {'missing': ({'r1': (1, 100)}, {1: 100, 2: 50}),
                 'unexpected': ({**self.good, 'x': (1, 5)}, {1: 100, 2: 50}),
                 'payload_mismatches': ({'r1': (1, 101), 'r2': (2, 50)}, {1: 100, 2: 50}),
                 'balance_mismatches': (dict(self.good), {1: 0, 2: 50})}
        for key, actual in cases.items():
            report = check(actual, self.good, [1, 2])
            self.assertEqual((report[key], report['passed']), (1, False), key)


class RdsProviderTest(unittest.TestCase):
    def provider(self, replies):
        client = mock.Mock()
        client.describe_db_instances.side_effect = [{'DBInstances': [r]} for r in replies]
        return RdsProvider('pitr-source', client, poll=0), client

    def test_waits_until_target_is_restorable(self):
        provider, client = self.provider([{}, {'LatestRestorableTime': T - timedelta(seconds=1)}, {'LatestRestorableTime': T}])
        self.assertEqual(provider.wait_restorable(T, mock.Mock()), T)
        self.assertEqual(client.describe_db_instances.call_count, 3)

    def test_restores_privately_in_the_same_network(self):
        source = {'DBInstanceClass': 'db.t4g.micro', 'DBSubnetGroup': {'DBSubnetGroupName': 'g'},
                  'VpcSecurityGroups': [{'VpcSecurityGroupId': 'sg-1'}]}
        ready = {'Endpoint': {'Address': 'h', 'Port': 3306}}
        provider, client = self.provider([source, {'DBInstanceStatus': 'creating'}, {'DBInstanceStatus': 'backing-up', **ready},
                                          {'DBInstanceStatus': 'backing-up', **ready}, {'DBInstanceStatus': 'available', **ready}])
        self.assertEqual(provider.restore(T, 'pitr-restored-1', mock.Mock()), ('h', 3306))
        self.assertEqual(client.describe_db_instances.call_count, 3)  # Usable before the first backup ends.
        provider.wait_available('pitr-restored-1', mock.Mock())
        self.assertEqual(client.describe_db_instances.call_count, 5)
        sent = client.restore_db_instance_to_point_in_time.call_args.kwargs
        self.assertEqual((sent['RestoreTime'], sent['VpcSecurityGroupIds'], sent['PubliclyAccessible'], sent['MultiAZ']),
                         (T, ['sg-1'], False, False))

    def test_failed_restore_is_an_error(self):
        source = {'DBInstanceClass': 'c', 'DBSubnetGroup': {'DBSubnetGroupName': 'g'}, 'VpcSecurityGroups': []}
        provider, _ = self.provider([source, {'DBInstanceStatus': 'incompatible-restore'}])
        with self.assertRaises(RuntimeError):
            provider.restore(T, 'pitr-restored-1', mock.Mock())

    def test_never_deletes_the_source(self):
        provider, client = self.provider([])
        with self.assertRaises(ValueError):
            provider.delete('pitr-source')
        client.delete_db_instance.assert_not_called()


class RepairTest(unittest.TestCase):
    def test_regrants_only_lost_rows(self):
        seen = set()
        def grant(key, account, amount):
            first = key not in seen
            seen.add(key)
            return 'GRANTED' if first else 'ALREADY_GRANTED'
        with mock.patch.object(rds_pitr, 'grant_reward', grant):
            result = rds_pitr.repair({'keep': (1, 1)}, {'keep': (1, 1), 'lost': (2, 5)})
        self.assertEqual((result, seen), ({'lost': 1, 'granted': 1, 'rerun_granted': 0}, {'lost'}))


if __name__ == '__main__':
    unittest.main()
