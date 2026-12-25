import copy
import unittest
from unittest.mock import MagicMock, patch

import mysql.connector

from workload.aurora_failover import AuroraProvider, settled, writer_of
from workload.client import connect
from workload.runner import RETRYABLE, process_request


def fake_rds(writer='db-1', status='available'):
    rds = MagicMock()
    rds.describe_db_clusters.return_value = {'DBClusters': [{
        'Endpoint': 'lab.cluster-x', 'Port': 3306, 'Status': 'available', 'EngineVersion': '8.4',
        'DBClusterMembers': [{'DBInstanceIdentifier': n, 'IsClusterWriter': n == writer} for n in ('db-1', 'db-2')]}]}
    rds.describe_db_instances.side_effect = lambda DBInstanceIdentifier: {'DBInstances': [{
        'Endpoint': {'Address': DBInstanceIdentifier + '.x'}, 'DBInstanceStatus': status,
        'DBInstanceClass': 'db.t4g.medium', 'AvailabilityZone': 'ap-northeast-2a'}]}
    return rds


class ProviderTests(unittest.TestCase):
    def test_describe_and_fail_over(self):
        rds = fake_rds()
        provider = AuroraProvider('lab', 'ap-northeast-2', rds)
        state = provider.describe()
        self.assertEqual(writer_of(state), 'db-1')
        self.assertEqual(state['instances']['db-2']['host'], 'db-2.x')
        provider.fail_over(state)
        rds.failover_db_cluster.assert_called_once_with(DBClusterIdentifier='lab')

    def test_unhealthy_or_single_instance_cluster_is_refused(self):
        with self.assertRaises(RuntimeError):
            writer_of(AuroraProvider('lab', 'r', fake_rds(status='rebooting')).describe())
        state = copy.deepcopy(AuroraProvider('lab', 'r', fake_rds()).describe())
        del state['instances']['db-2']
        with self.assertRaises(RuntimeError):
            writer_of(state)

    def test_settled_requires_a_new_available_writer(self):
        self.assertFalse(settled(AuroraProvider('lab', 'r', fake_rds()), 'db-1'))
        self.assertFalse(settled(AuroraProvider('lab', 'r', fake_rds('db-2', 'rebooting')), 'db-1'))
        self.assertTrue(settled(AuroraProvider('lab', 'r', fake_rds('db-2')), 'db-1'))


class TrackingTests(unittest.TestCase):
    request = {'request_id': 'track', 'account_id': 1, 'amount': 100}

    @patch('workload.client.connect')
    def test_aurora_server_id_is_logged(self, connection):
        cursor = connection.return_value.cursor.return_value.__enter__.return_value
        cursor.rowcount = 1
        cursor.fetchone.return_value = ('db-2',)
        events = []
        self.assertEqual(process_request(self.request, events.append, track_server='aurora'), 'GRANTED')
        self.assertEqual(cursor.execute.call_args_list[0].args[0], 'SELECT @@aurora_server_id')
        self.assertEqual(events[-1]['server_id'], 'db-2')

    @patch('workload.client.connect')
    def test_tracking_off_sends_no_extra_query(self, connection):
        cursor = connection.return_value.cursor.return_value.__enter__.return_value
        cursor.rowcount = 1
        events = []
        process_request(self.request, events.append)
        self.assertEqual(cursor.execute.call_count, 2)
        self.assertNotIn('server_id', events[-1])

    @patch('workload.runner.grant_reward')
    def test_read_only_instance_is_retried(self, grant):
        for errno in (1290, 1836):
            grant.side_effect = [mysql.connector.DatabaseError('read only', errno=errno), 'GRANTED']
            self.assertEqual(process_request(self.request, [].append, 3, 0), 'GRANTED')

    def test_dns_failure_is_retryable(self):
        with patch.dict('os.environ', {'LAB_APP_PASSWORD': 'unused'}), self.assertRaises(mysql.connector.Error) as caught:
            connect(host='missing.invalid', port=3306)
        self.assertIn(caught.exception.errno, RETRYABLE)

    @patch('workload.client.mysql.connector.connect')
    def test_admin_user_can_be_changed(self, connection):
        with patch.dict('os.environ', {'MYSQL_ROOT_PASSWORD': 'x', 'LAB_ADMIN_USER': 'labadmin'}):
            connect(admin=True)
        self.assertEqual(connection.call_args.kwargs['user'], 'labadmin')
