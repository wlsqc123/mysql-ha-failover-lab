"""Switch the writer under load and record who served each commit.

--provider aurora calls failover-db-cluster. --provider local rehearses the same flow on the
Docker lab with group_replication_set_as_primary; it needs no AWS access.
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from uuid import uuid4

from workload.aws_login import prepare
from workload.analyze_aurora import summarize, write_report
from workload.client import connect
from workload.verify import verify

ROLE_SQL = {
    'aurora': 'SELECT @@aurora_server_id, @@innodb_read_only',
    'mysql': 'SELECT @@report_host, @@GLOBAL.super_read_only',
}


def now():
    return datetime.now(timezone.utc).isoformat()


class AuroraProvider:
    kind = 'aurora'

    def __init__(self, cluster_id, region, client=None):
        if client is None:
            import boto3  # Only the AWS run needs it.
            client = boto3.client('rds', region_name=region)
        self.rds = client
        self.cluster_id = cluster_id

    def describe(self):
        cluster = self.rds.describe_db_clusters(DBClusterIdentifier=self.cluster_id)['DBClusters'][0]
        roles = {m['DBInstanceIdentifier']: m['IsClusterWriter'] for m in cluster['DBClusterMembers']}
        instances = {}
        for name in roles:
            found = self.rds.describe_db_instances(DBInstanceIdentifier=name)['DBInstances'][0]
            instances[name] = {'host': found.get('Endpoint', {}).get('Address'), 'port': cluster['Port'],
                               'status': found['DBInstanceStatus'], 'az': found.get('AvailabilityZone'),
                               'instance_class': found['DBInstanceClass'], 'writer': roles[name]}
        return {'endpoint': cluster['Endpoint'], 'port': cluster['Port'], 'status': cluster['Status'],
                'engine_version': cluster['EngineVersion'], 'instances': instances}

    def fail_over(self, state):
        self.rds.failover_db_cluster(DBClusterIdentifier=self.cluster_id)

    def service_events(self, started):
        events = []
        sources = [('db-cluster', self.cluster_id)] + [('db-instance', n) for n in self.describe()['instances']]
        for kind, name in sources:
            pages = self.rds.get_paginator('describe_events').paginate(
                SourceType=kind, SourceIdentifier=name, StartTime=started - timedelta(minutes=1))
            events += [e for page in pages for e in page['Events']]
        return sorted(events, key=lambda e: e['Date'])


class LocalProvider:
    kind = 'mysql'
    names = ('mysql-1', 'mysql-2', 'mysql-3')

    def describe(self):
        for host in self.names:
            try:
                with connect(admin=True, host=host, port=3306, timeout=3) as conn, conn.cursor() as cursor:
                    cursor.execute('SELECT MEMBER_HOST, MEMBER_STATE, MEMBER_ROLE, MEMBER_ID, @@version '
                                   'FROM performance_schema.replication_group_members')
                    rows = cursor.fetchall()
                break
            except Exception as error:
                last = error
        else:
            raise RuntimeError('No local member reachable') from last
        return {'endpoint': os.getenv('LAB_DB_HOST', 'router'), 'port': int(os.getenv('LAB_DB_PORT', '6446')),
                'status': 'available', 'engine_version': rows[0][4],
                'instances': {r[0]: {'host': r[0], 'port': 3306, 'writer': r[2] == 'PRIMARY', 'uuid': r[3],
                                     'status': 'available' if r[1] == 'ONLINE' else r[1]} for r in rows}}

    def fail_over(self, state):
        target = next(i for _, i in sorted(state['instances'].items()) if not i['writer'])
        with connect(admin=True, host=target['host'], port=target['port'], timeout=60) as conn, conn.cursor() as cursor:
            cursor.execute('SELECT group_replication_set_as_primary(%s)', (target['uuid'],))
            cursor.fetchall()

    def service_events(self, started):
        return []


def writer_of(state):
    """Return the only writer; refuse to inject into anything but a healthy cluster."""
    writers = [n for n, i in state['instances'].items() if i['writer']]
    unhealthy = {n: i['status'] for n, i in state['instances'].items() if i['status'] != 'available'}
    if state['status'] != 'available' or unhealthy:
        raise RuntimeError(f"Cluster not available: {state['status']} {unhealthy}")
    if len(writers) != 1 or len(state['instances']) < 2:
        raise RuntimeError('Expected exactly one writer and at least one reader')
    return writers[0]


class Timeline:
    def __init__(self, path):
        self.stream = path.open('x', encoding='utf-8')
        self.lock = threading.Lock()

    def record(self, event, **fields):
        with self.lock:
            if not self.stream.closed:
                self.stream.write(json.dumps({'event': event, 'time_utc': now(), **fields}, default=str) + '\n')
                self.stream.flush()

    def close(self):
        with self.lock:
            self.stream.close()


def poll(stop, interval, sample):
    while not stop.is_set():
        started = time.monotonic()
        sample()
        stop.wait(max(0, interval - (time.monotonic() - started)))


def observe_role(timeline, kind, name, instance):
    try:
        # A short timeout keeps one dead instance from hiding the role change.
        with connect(admin=True, host=instance['host'], port=instance['port'], timeout=2) as conn, conn.cursor() as cursor:
            cursor.execute(ROLE_SQL[kind])
            server_id, read_only = cursor.fetchone()
        timeline.record('role', instance=name, server_id=server_id, writer=not int(read_only))
    except Exception as error:  # Any failure is an observation; the loop must survive it.
        timeline.record('role_error', instance=name, error=str(error))


def observe_dns(timeline, endpoint, addresses):
    try:
        address = socket.gethostbyname(endpoint)
        timeline.record('dns', address=address, instance=addresses.get(address))
    except OSError as error:
        timeline.record('dns_error', error=str(error))


def count_acks(path):
    return path.read_text(encoding='utf-8').count('"event": "commit_ack"') if path.exists() else 0


def wait_for(check, timeout, message, interval=0.25):
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise RuntimeError(message)
        time.sleep(interval)


def settled(provider, old_writer):
    try:
        return writer_of(provider.describe()) != old_writer
    except RuntimeError:
        return False


def run(provider, args):
    started = datetime.now(timezone.utc)
    state = provider.describe()
    old_writer = writer_of(state)
    run_id = provider.kind + '-failover-' + started.strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex[:8]
    directory = Path('results') / run_id
    environment = {**os.environ, 'LAB_DB_HOST': state['endpoint'], 'LAB_DB_PORT': str(state['port'])}
    workload = subprocess.Popen(
        [sys.executable, '-m', 'workload.runner', '--run-id', run_id, '--requests', str(args.requests),
         '--workers', '4', '--interval', '0.05', '--retry-budget', str(args.retry_budget), '--retry-delay', '0.5',
         '--track-server', provider.kind], env=environment)
    stop = threading.Event()
    threads = []
    timeline = None
    try:
        events = directory / 'events.jsonl'
        wait_for(lambda: events.exists() or workload.poll() is not None, 60, 'Workload did not start')
        timeline = Timeline(directory / 'cluster-events.jsonl')
        timeline.record('baseline', provider=provider.kind, old_writer=old_writer, state=state)
        addresses = {socket.gethostbyname(i['host']): n for n, i in state['instances'].items()}
        samples = [lambda n=n, i=i: observe_role(timeline, provider.kind, n, i) for n, i in state['instances'].items()]
        if provider.kind == 'aurora':
            samples.append(lambda: observe_dns(timeline, state['endpoint'], addresses))
        threads = [threading.Thread(target=poll, args=(stop, 1, s), daemon=True) for s in samples]
        for thread in threads:
            thread.start()
        wait_for(lambda: count_acks(events) >= 20 or workload.poll() is not None, 60, 'Workload not ready; nothing injected')
        if workload.poll() is not None:
            raise RuntimeError('Workload ended before injection; nothing injected')
        if writer_of(provider.describe()) != old_writer:
            raise RuntimeError('Writer changed before injection; nothing injected')
        timeline.record('failover_requested', old_writer=old_writer)
        provider.fail_over(state)
        timeline.record('failover_accepted')
        print(f'Failover requested; old writer {old_writer}; {directory}', flush=True)
        workload_exit = workload.wait(timeout=args.requests + args.retry_budget)
        # The API can lag behind SQL, so wait for it before calling the cluster healthy.
        wait_for(lambda: settled(provider, old_writer), 600, 'Cluster did not settle within 10 minutes', 2)
        final = provider.describe()
        timeline.record('settled', state=final)
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=15)
        if timeline:
            timeline.close()
        if workload.poll() is None:
            workload.terminate()  # Our own child; its log and granted rows stay for reprocessing.
            workload.wait()
    checks = {n: verify(directory, i['host'], i['port'], f'verification-{n}.json') for n, i in final['instances'].items()}
    (directory / 'service-events.json').write_text(
        json.dumps(provider.service_events(started), indent=2, default=str) + '\n', encoding='utf-8')
    report = summarize(read_jsonl(directory / 'cluster-events.jsonl'), read_jsonl(events), checks)
    report['workload_exit_code'] = workload_exit
    report['passed'] = report['passed'] and workload_exit == 0
    write_report(directory, report)
    print(json.dumps(report, indent=2))
    return 0 if report['passed'] else 1


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider', choices=['aurora', 'local'], required=True)
    parser.add_argument('--cluster-id')
    parser.add_argument('--region', default='ap-northeast-2')
    parser.add_argument('--requests', type=int, default=1600)
    parser.add_argument('--retry-budget', type=float, default=120)
    args = parser.parse_args()
    if args.provider == 'aurora' and not args.cluster_id:
        parser.error('--cluster-id is required for aurora')
    if args.provider == 'local':
        raise SystemExit(run(LocalProvider(), args))
    aurora = AuroraProvider(args.cluster_id, args.region)
    found = aurora.rds.describe_db_clusters(DBClusterIdentifier=args.cluster_id)['DBClusters'][0]
    prepare(found['MasterUserSecret']['SecretArn'], found['Endpoint'], found['Port'], args.region)
    raise SystemExit(run(aurora, args))
