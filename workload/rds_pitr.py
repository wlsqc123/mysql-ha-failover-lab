"""Restore RDS for MySQL to the moment before a bad cleanup, then put back only what was lost.

Grants before the incident, a committed bad cleanup, normal grants after it. The restore creates a
second instance; the source keeps running, so the later grants must survive the repair.
--provider local rehearses the same flow. It copies rows at the target time instead of restoring.
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import time
from uuid import uuid4

import mysql.connector

from workload.client import MAX_BIGINT, connect, grant_reward

TAGS = [{'Key': 'project', 'Value': 'rds-pitr-lab'}]


def now():
    return datetime.now(timezone.utc)


def rows(host, port, accounts):
    """One consistent snapshot of this run's grants and balances."""
    marks = ','.join(['%s'] * len(accounts))
    with connect(host=host, port=port) as conn:
        conn.start_transaction(consistent_snapshot=True, isolation_level='REPEATABLE READ')
        with conn.cursor() as cursor:
            cursor.execute(f'SELECT request_id, account_id, amount FROM reward_grants WHERE account_id IN ({marks})', accounts)
            grants = {r[0]: (r[1], r[2]) for r in cursor.fetchall()}
            cursor.execute(f'SELECT account_id, balance FROM accounts WHERE account_id IN ({marks})', accounts)
            balances = dict(cursor.fetchall())
        conn.rollback()
    return grants, balances


def check(actual, expected, accounts):
    """Compare grants by ID and payload, and each balance with the sum of the expected grants."""
    grants, balances = actual
    wanted = {a: 0 for a in accounts}
    for account, amount in expected.values():
        wanted[account] += amount
    digest = lambda g: hashlib.sha256(json.dumps(sorted((k, *v) for k, v in g.items())).encode()).hexdigest()
    report = {'grants': len(grants), 'expected_grants': len(expected),
              'missing': len(set(expected) - set(grants)), 'unexpected': len(set(grants) - set(expected)),
              'payload_mismatches': sum(grants[k] != expected[k] for k in set(grants) & set(expected)),
              'balance_mismatches': sum(balances.get(a) != wanted[a] for a in accounts),
              'sha256': digest(grants), 'expected_sha256': digest(expected)}
    report['passed'] = not any(report[k] for k in ('missing', 'unexpected', 'payload_mismatches', 'balance_mismatches'))
    return report


def damage(accounts):
    """The incident: a cleanup that deletes real grants and zeroes the balances, committed."""
    marks = ','.join(['%s'] * len(accounts))
    with connect(admin=True) as conn:
        with conn.cursor() as cursor:
            cursor.execute(f'DELETE FROM reward_grants WHERE account_id IN ({marks})', accounts)
            deleted = cursor.rowcount
            cursor.execute(f'UPDATE accounts SET balance=0 WHERE account_id IN ({marks})', accounts)
        conn.commit()
    return deleted


def repair(source, restored):
    """Re-grant rows that exist only in the restored copy. The request ID makes a rerun harmless."""
    lost = {k: v for k, v in restored.items() if k not in source}
    results = [grant_reward(k, *v) for k, v in sorted(lost.items())]
    return {'lost': len(lost), 'granted': results.count('GRANTED'),
            'rerun_granted': sum(grant_reward(k, *v) == 'GRANTED' for k, v in lost.items())}


class LocalProvider:
    def __init__(self, host, port):
        self.host, self.port, self.accounts, self.copy = host, port, None, None

    def at_target(self, accounts):
        self.accounts, self.copy = accounts, rows(None, None, accounts)

    def wait_restorable(self, target, emit):
        return None

    def restore(self, target, name, emit):
        with connect(admin=True, host=self.host, port=self.port) as conn:
            with conn.cursor() as cursor:
                cursor.executemany('INSERT INTO accounts(account_id, balance) VALUES (%s,%s)', list(self.copy[1].items()))
                cursor.executemany('INSERT INTO reward_grants(request_id, account_id, amount) VALUES (%s,%s,%s)',
                                   [(k, *v) for k, v in self.copy[0].items()])
            conn.commit()
        return self.host, self.port

    def wait_available(self, name, emit):
        pass

    def delete(self, name):
        pass


class RdsProvider:
    def __init__(self, source, client, poll=10, timeout=3600):
        self.rds, self.source, self.poll, self.timeout = client, source, poll, timeout

    def describe(self, name):
        return self.rds.describe_db_instances(DBInstanceIdentifier=name)['DBInstances'][0]

    def at_target(self, accounts):
        pass

    def wait_restorable(self, target, emit):
        deadline = time.monotonic() + self.timeout
        while True:
            latest = self.describe(self.source).get('LatestRestorableTime')
            if latest and latest >= target:
                emit('restorable', latest_restorable_time=latest.isoformat())
                return latest
            if time.monotonic() > deadline:
                raise TimeoutError(f'{target} never became restorable; latest={latest}')
            time.sleep(self.poll)

    def restore(self, target, name, emit):
        source = self.describe(self.source)
        self.rds.restore_db_instance_to_point_in_time(
            SourceDBInstanceIdentifier=self.source, TargetDBInstanceIdentifier=name, RestoreTime=target,
            DBInstanceClass=source['DBInstanceClass'], MultiAZ=False, PubliclyAccessible=False,
            DBSubnetGroupName=source['DBSubnetGroup']['DBSubnetGroupName'],
            VpcSecurityGroupIds=[g['VpcSecurityGroupId'] for g in source['VpcSecurityGroups']],
            DeletionProtection=False, Tags=TAGS)
        # The copy can answer queries while RDS still takes its first backup, before 'available'.
        found = self.wait(name, lambda f: f['DBInstanceStatus'] != 'creating' and 'Endpoint' in f, emit)
        return found['Endpoint']['Address'], found['Endpoint']['Port']

    def wait_available(self, name, emit):
        self.wait(name, lambda f: f['DBInstanceStatus'] == 'available', emit)

    def wait(self, name, ready, emit):
        deadline, last = time.monotonic() + self.timeout, None
        while True:
            found = self.describe(name)
            if found['DBInstanceStatus'] != last:
                last = found['DBInstanceStatus']
                emit('restore_status', status=last)
            if last in ('failed', 'incompatible-restore', 'incompatible-network') or time.monotonic() > deadline:
                raise RuntimeError(f'Restore of {name} stopped in status {last}')
            if ready(found):
                return found
            time.sleep(self.poll)

    def delete(self, name):
        # Only names this script made; the source must never match.
        if not name.startswith('pitr-restored-'):
            raise ValueError(f'Refusing to delete {name}')
        self.rds.delete_db_instance(DBInstanceIdentifier=name, SkipFinalSnapshot=True, DeleteAutomatedBackups=True)


def first_query(host, port, timeout=600):
    deadline = time.monotonic() + timeout
    while True:
        try:
            with connect(host=host, port=port) as conn, conn.cursor() as cursor:
                cursor.execute('SELECT 1')
                cursor.fetchone()
                return
        except mysql.connector.Error:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


def run(provider, name, before=1000, after=300, accounts_count=10, keep=False, settle=3):
    run_id = now().strftime('pitr-%Y%m%dT%H%M%SZ-') + uuid4().hex[:6]
    directory = Path('results') / run_id
    directory.mkdir(parents=True)
    started, marks = time.monotonic(), {}
    log = (directory / 'events.jsonl').open('x', encoding='utf-8')

    def emit(event, **fields):
        marks.setdefault(event, time.monotonic() - started)
        line = json.dumps({'time_utc': now().isoformat(), 'elapsed_seconds': time.monotonic() - started, 'event': event, **fields})
        log.write(line + '\n')
        log.flush()
        print(line, flush=True)

    accounts = [secrets.randbelow(MAX_BIGINT - 1) + 1 for _ in range(accounts_count)]
    victims = accounts[:max(1, accounts_count // 5)]
    make = lambda part, count: {f'{run_id}-{part}-{i}': (accounts[i % len(accounts)], 100 + i % 7) for i in range(count)}
    early, late = make('a', before), make('b', after)
    with connect(admin=True) as conn:
        with conn.cursor() as cursor:
            cursor.executemany('INSERT INTO accounts(account_id) VALUES (%s)', [(a,) for a in accounts])
        conn.commit()
    created = False
    try:
        for key, value in early.items():
            grant_reward(key, *value)
        emit('before_done', grants=before)
        provider.at_target(accounts)
        # RDS restores to whole seconds, so leave a quiet gap on both sides of the target.
        time.sleep(settle)
        target = now().replace(microsecond=0)
        time.sleep(settle)
        deleted = damage(victims)
        emit('incident', target=target.isoformat(), deleted_grants=deleted)
        for key, value in late.items():
            grant_reward(key, *value)
        emit('after_done', grants=after)
        provider.wait_restorable(target, emit)
        emit('restore_requested')
        created = True
        host, port = provider.restore(target, name, emit)
        first_query(host, port)
        emit('restored_query_ok')
        restored = rows(host, port, accounts)
        restored_check = check(restored, early, accounts)
        emit('restored_checked', **restored_check)
        damaged = check(rows(None, None, accounts), {**early, **late}, accounts)
        fixed = {'skipped': True}
        if restored_check['passed']:  # Never repair from a copy that is itself wrong.
            fixed = repair(rows(None, None, accounts)[0], restored[0])
            emit('repaired', **fixed)
        final = check(rows(None, None, accounts), {**early, **late}, accounts)
        emit('source_checked', **final)
        provider.wait_available(name, emit)
        emit('restored_available')
        report = {'run_id': run_id, 'target': target.isoformat(), 'deleted_grants': deleted,
                  'wait_restorable_seconds': marks.get('restorable', marks['restore_requested']) - marks['incident'],
                  'restore_seconds': marks['restored_query_ok'] - marks['restore_requested'],
                  'restore_available_seconds': marks['restored_available'] - marks['restore_requested'],
                  'incident_to_repaired_seconds': marks['source_checked'] - marks['incident'],
                  'restored': restored_check, 'source_before_repair': damaged, 'repair': fixed, 'source_after_repair': final,
                  'passed': restored_check['passed'] and final['passed'] and fixed.get('lost') == deleted
                            and fixed.get('rerun_granted') == 0}
        (directory / 'summary.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
        return report
    finally:
        if created and not keep:
            provider.delete(name)
            emit('restored_delete_requested', name=name)
        log.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--provider', choices=['rds', 'local'], required=True)
    parser.add_argument('--source', default='pitr-source')
    parser.add_argument('--region', default='ap-northeast-2')
    parser.add_argument('--restored-host', help='local only')
    parser.add_argument('--restored-port', type=int, default=3306)
    parser.add_argument('--before', type=int, default=1000)
    parser.add_argument('--after', type=int, default=300)
    parser.add_argument('--keep', action='store_true', help='Keep the restored instance, for example to look at it.')
    args = parser.parse_args()
    if args.provider == 'rds':
        import boto3
        client = boto3.client('rds', region_name=args.region)
        secret = client.describe_db_instances(DBInstanceIdentifier=args.source)['DBInstances'][0]
        os.environ.setdefault('LAB_DB_HOST', secret['Endpoint']['Address'])
        os.environ.setdefault('LAB_DB_PORT', str(secret['Endpoint']['Port']))
        if 'MYSQL_ROOT_PASSWORD' not in os.environ:
            value = boto3.client('secretsmanager', region_name=args.region).get_secret_value(SecretId=secret['MasterUserSecret']['SecretArn'])
            login = json.loads(value['SecretString'])
            os.environ.update(LAB_ADMIN_USER=login['username'], MYSQL_ROOT_PASSWORD=login['password'])
        os.environ.setdefault('LAB_APP_PASSWORD', secrets.token_urlsafe(24))
        with connect(admin=True) as conn, conn.cursor() as cursor:
            cursor.execute("CREATE USER IF NOT EXISTS 'lab_app'@'%'")
            cursor.execute("ALTER USER 'lab_app'@'%' IDENTIFIED BY %s", (os.environ['LAB_APP_PASSWORD'],))
        from workload.setup import main as setup
        setup()
        provider = RdsProvider(args.source, client)
    else:
        provider = LocalProvider(args.restored_host, args.restored_port)
    report = run(provider, 'pitr-restored-' + uuid4().hex[:8], args.before, args.after, keep=args.keep)
    print(json.dumps(report, indent=2))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
