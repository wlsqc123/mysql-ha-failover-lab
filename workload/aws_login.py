"""Log in to an RDS-managed database from the lab EC2: read its secret and prepare the app user."""
import json
import os
import secrets

from workload.client import connect


def prepare(secret_arn, host, port, region):
    import boto3  # Only the AWS runs need it.
    os.environ.setdefault('LAB_DB_HOST', host)
    os.environ.setdefault('LAB_DB_PORT', str(port))
    if 'MYSQL_ROOT_PASSWORD' not in os.environ:
        value = boto3.client('secretsmanager', region_name=region).get_secret_value(SecretId=secret_arn)
        login = json.loads(value['SecretString'])
        os.environ.update(LAB_ADMIN_USER=login['username'], MYSQL_ROOT_PASSWORD=login['password'])
    os.environ.setdefault('LAB_APP_PASSWORD', secrets.token_urlsafe(24))
    with connect(admin=True) as conn, conn.cursor() as cursor:
        cursor.execute("CREATE USER IF NOT EXISTS 'lab_app'@'%'")
        cursor.execute("ALTER USER 'lab_app'@'%' IDENTIFIED BY %s", (os.environ['LAB_APP_PASSWORD'],))
    from workload.setup import main as setup
    setup()
