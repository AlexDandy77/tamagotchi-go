#!/usr/bin/env python3
"""Portable project lifecycle. Requires Python 3 and Docker Compose v2."""
import argparse
import base64
import io
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
SERVICES = (
    'user-management', 'battle', 'guild', 'package-registry', 'map', 'monster-raid', 'tamagotchi', 'notification',
)
# Every published image startup refreshes: the services, Gateway, Service Discovery and the Message Broker.
IMAGES = (*SERVICES, 'gateway', 'service-discovery', 'message-broker')
SECRET_KEYS = (
    'POSTGRES_PASSWORD', 'USERS_DB_PASSWORD', 'BATTLES_DB_PASSWORD', 'GUILDS_DB_PASSWORD', 'LOCATIONS_DB_PASSWORD',
    'RAIDS_DB_PASSWORD', 'TAMAGOTCHI_DB_PASSWORD', 'NOTIFICATION_DB_PASSWORD',
    'MONGO_ROOT_PASSWORD', 'REGISTRY_DB_PASSWORD', 'SEED_PASSWORD', 'GRAFANA_ADMIN_PASSWORD',
    # Lab 5: Patroni's replication user, the shared cache, the ETL's read-only role, the
    # warehouse, and Grafana's read-only login to the warehouse.
    'POSTGRES_REPLICATION_PASSWORD', 'CACHE_PASSWORD', 'ETL_DB_PASSWORD', 'WAREHOUSE_PASSWORD',
    'WAREHOUSE_READER_PASSWORD',
)
PROJECT = 'tamagotchi-lab1'
# Lab 5 (contracts/replication.md): the database cluster and the Mongo replica set.
POSTGRES_NODES = ('postgres-1', 'postgres-2', 'postgres-3')
MONGO_MEMBERS = ('mongo', 'mongo-2', 'mongo-3')
DATA_SERVICES = ('etcd', *POSTGRES_NODES, 'haproxy', *MONGO_MEMBERS)
# Prepare every service certificate; owners mount them when enabling Gateway transport.
TLS_SERVICES = ('user-management', 'battle', 'guild', 'package-registry', 'map', 'monster-raid', 'tamagotchi', 'notification', 'gateway', 'service-discovery', 'message-broker')
# These images run as an unprivileged user that must read its bind-mounted key.
NON_ROOT_SERVICES = ('guild', 'package-registry', 'map', 'monster-raid', 'tamagotchi', 'notification', 'gateway', 'service-discovery', 'message-broker')
# Already required by Compose; provides the openssl CLI so the host needs no OpenSSL.
TOOLS_IMAGE = 'postgres:17.9'
TLS_SCRIPT = r'''set -eu
cd /tmp
quiet() { "$@" 2>/dev/null; }
quiet openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout ca-key.pem -out ca.pem -days 3650 \
  -subj "/CN=Tamagotchi local development" -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign"
files=ca.pem
for name in "$@"; do
  quiet openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout "$name-key.pem" -out "$name.csr" -subj "/CN=$name"
  printf 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth,clientAuth\nsubjectAltName=DNS:%s,DNS:localhost\n' "$name" > "$name.ext"
  quiet openssl x509 -req -in "$name.csr" -CA ca.pem -CAkey ca-key.pem -CAcreateserial -out "$name.pem" -days 825 -extfile "$name.ext"
  files="$files $name.pem $name-key.pem"
done
tar -cf - $files
'''
# Runs in the tools container against the read-only bundle: prints every certificate that expires
# within RENEW_DAYS. The CA key exists only in the generating container, never on the host.
RENEW_DAYS = 30
# Exit 2 when /tls or a certificate cannot be read: that is an error, not an expiring certificate.
TLS_CHECK_SCRIPT = r'''cd /tls || exit 2
for name in ca "$@"; do
  [ -r "$name.pem" ] || { echo "cannot read $name.pem" >&2; exit 2; }
  openssl x509 -checkend %d -noout -in "$name.pem" >/dev/null 2>&1 || echo "$name"
done
''' % (RENEW_DAYS * 86400)
# Written when the bundle is replaced; the next `up` recreates the containers, then removes it.
TLS_CHANGED_MARKER = 'tls-changed'
# Light profile (compose.light.yaml): the replicas it leaves out, and the optional stacks it moves into profiles.
LIGHT_FILE = 'compose.light.yaml'
LIGHT_EXTRA_REPLICAS = ('guild-2', 'guild-3', 'monster-raid-2', 'monster-raid-3')
LIGHT_OPTIONAL = {'monitoring': ('prometheus', 'loki', 'alloy', 'grafana'), 'analytics': ('warehouse', 'etl')}
GATEWAY_READYZ = 'http://127.0.0.1:8080/readyz'

def run(args, **kwargs):
    kwargs.setdefault('check', True)
    return subprocess.run(args, cwd=ROOT, **kwargs)

def compose(*args, **kwargs):
    return run(['docker', 'compose', *args], **kwargs)

def environment(env_file=None):
    values = {}
    for line in (env_file if env_file is not None else ROOT / '.env').read_text().splitlines():
        if line and not line.startswith('#'):
            key, value = line.split('=', 1)
            values[key] = value
    values.update(os.environ)
    return values

def write_private(path, data, mode=0o600):
    with path.open('xb' if isinstance(data, bytes) else 'x') as stream:
        os.chmod(path, mode)
        stream.write(data)

def env_file():
    """Creates .env, or appends variables introduced since it was created; existing values are kept."""
    path = ROOT / '.env'
    example = (ROOT / '.env.example').read_text()
    generate = lambda key, value: secrets.token_hex(24) if key in SECRET_KEYS else value
    if not path.exists():
        data = re.sub(r'^([A-Z0-9_]+)=(.*)$', lambda m: m[1] + '=' + generate(m[1], m[2]), example, flags=re.M)
        write_private(path, data)
        return
    present = set(re.findall(r'^([A-Z0-9_]+)=', path.read_text(), flags=re.M))
    missing = [(key, value) for key, value in re.findall(r'^([A-Z0-9_]+)=(.*)$', example, flags=re.M) if key not in present]
    if missing:
        with path.open('a') as stream:
            stream.write('\n# Added by setup for newly introduced services.\n')
            stream.writelines(key + '=' + generate(key, value) + '\n' for key, value in missing)
        print('Added to .env:', ', '.join(key for key, _ in missing))
    upgrade_image_lines(path)

def is_pinned(image):
    """Whether an image reference ends in an explicit MAJOR.MINOR.PATCH tag."""
    return bool(re.search(r':\d+\.\d+\.\d+$', image or ''))

def pinned_images():
    """Each team image variable with the released image Compose defaults to (`${KEY:-repository:X.Y.Z}`)."""
    return dict(re.findall(r'\$\{([A-Z0-9_]+_IMAGE):-([^}]+)\}', (ROOT / 'compose.yaml').read_text()))

def upgrade_image_lines(path):
    """Comments out `*_IMAGE=<team repository>:latest` lines of an older .env so the pins in compose.yaml
    apply. Any other image value is an explicit choice and is kept."""
    pins = pinned_images()
    commented = []
    def comment(match):
        key, value = match[1], match[2]
        if key in pins and value.strip() == pins[key].rsplit(':', 1)[0] + ':latest':
            commented.append(key)
            return '# ' + match[0]
        return match[0]
    text = path.read_text()
    upgraded = re.sub(r'^([A-Z0-9_]+_IMAGE)=(.*)$', comment, text, flags=re.M)
    if commented:
        path.write_text(upgraded)
        print('Commented out in .env, so the images pinned in compose.yaml apply:', ', '.join(commented))
    kept = [key for key in re.findall(r'^([A-Z0-9_]+_IMAGE)=', upgraded, flags=re.M) if key in pins]
    if kept:
        print('Kept existing image selections:', ', '.join(kept),
              '- they override the pins in compose.yaml; comment them out to test the released versions.')

def expiring_certificates(tls_dir):
    """Names of the certificates (the CA included) that expire within RENEW_DAYS, checked in the tools container."""
    result = run(['docker', 'run', '--rm', '--entrypoint', 'sh', '-v', f'{tls_dir}:/tls:ro', TOOLS_IMAGE,
                  '-c', TLS_CHECK_SCRIPT, '--', *TLS_SERVICES], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode:
        detail = (result.stderr or b'').decode(errors='replace').strip() or f'exit status {result.returncode}'
        raise SystemExit(f'Cannot check the TLS certificates in {tls_dir} ({detail}); fix the directory or remove it to regenerate.')
    return result.stdout.decode().split()

def tls_bundle(directory):
    """One development CA and a certificate per service (CN = service name). Replaces an incomplete
    bundle, and one with a certificate that expires within RENEW_DAYS. Returns whether it generated a bundle."""
    tls_dir = directory / 'tls'
    expected = {'ca.pem'} | {f'{s}.pem' for s in TLS_SERVICES} | {f'{s}-key.pem' for s in TLS_SERVICES}
    backup = reason = None
    if tls_dir.exists():
        try:
            present = set(os.listdir(tls_dir))
        except OSError as error:
            raise SystemExit(f'Cannot read {tls_dir} ({error}); fix the directory or remove it to regenerate.')
        if expected <= present:
            expiring = expiring_certificates(tls_dir)
            if not expiring:
                return False
            reason = f'a certificate expires within {RENEW_DAYS} days ({", ".join(expiring)})'
        else:
            reason = 'incomplete'
        backup = directory / time.strftime('tls.replaced-%Y%m%d%H%M%S')
    result = run(['docker', 'run', '--rm', '-i', '--entrypoint', 'sh', TOOLS_IMAGE, '-s', '--', *TLS_SERVICES],
                 input=TLS_SCRIPT.encode(), stdout=subprocess.PIPE)
    # Whenever a bundle is generated, the next `up` recreates the containers (a first bundle included), then
    # removes the marker. It is written before the old bundle moves, so an interrupted run still recreates.
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    (directory / TLS_CHANGED_MARKER).touch()
    if backup:
        tls_dir.rename(backup)
        print(f'Replaced the TLS bundle ({reason}); the old one is kept in {backup.relative_to(ROOT)}. '
              'The next `up` recreates the containers that use it.')
    tls_dir.mkdir(mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        for member in archive.getmembers():
            if member.name not in expected:
                raise ValueError('Unexpected certificate filename')
            # The CA key never leaves the container; add a service by regenerating the whole bundle.
            public = member.name.endswith('.pem') and not member.name.endswith('-key.pem')
            readable = public or member.name.removesuffix('-key.pem') in NON_ROOT_SERVICES
            write_private(tls_dir / member.name, archive.extractfile(member).read(), 0o444 if readable else 0o600)
    return True

# Defaults that earlier setups wrote to .env, before every service adopted discovery routing.
PREVIOUS_MANAGED_DEFAULTS = ('user-management,battle,map,monster-raid,tamagotchi,notification',)

def managed_services():
    """Move a previously shipped default to the current list; an explicit selection is kept."""
    path = ROOT / '.env'
    data = path.read_text()
    match = re.search(r'^DISCOVERY_MANAGED_SERVICES=(.*)$', data, re.M)
    if not match or match[1].strip() not in PREVIOUS_MANAGED_DEFAULTS:
        return
    current = re.search(r'^DISCOVERY_MANAGED_SERVICES=(.*)$', (ROOT / '.env.example').read_text(), re.M)[1]
    path.write_text(data.replace(match[0], 'DISCOVERY_MANAGED_SERVICES=' + current))
    print('Updated DISCOVERY_MANAGED_SERVICES from the previous default to', current)

def broker_defaults():
    """Upgrade only previously shipped selections; preserve explicit custom lists."""
    path = ROOT / '.env'
    data = path.read_text()
    defaults = {'BROKER_SERVICES': ('tamagotchi,notification,message-broker',
                                    'user-management,battle,tamagotchi,notification,message-broker',
                                    'user-management,battle,map,monster-raid,tamagotchi,notification,message-broker',
                                    'user-management,battle,guild,package-registry,map,monster-raid,tamagotchi,notification,message-broker'),
                'BROKER_DESTINATIONS': ('tamagotchi,notification', 'user-management,battle,tamagotchi,notification',
                                        'user-management,battle,map,monster-raid,tamagotchi,notification',
                                        'user-management,battle,guild,package-registry,map,monster-raid,tamagotchi,notification')}
    example = dict(re.findall(r'^([A-Z0-9_]+)=(.*)$', (ROOT / '.env.example').read_text(), re.M))
    for key, previous in defaults.items():
        match = re.search(r'^' + key + r'=(.*)$', data, re.M)
        if match and match[1] in previous:
            data = data[:match.start()] + key + '=' + example[key] + data[match.end():]
    if data != path.read_text():
        path.write_text(data)
        print('Updated the previous broker migration defaults; custom selections preserved.')


def raid_join_default():
    """Lab 5: the raid join became a two-phase commit once Tamagotchi 5.0.1 served its routes. An .env
    on compensation, the previous default, is moved to two-phase on every setup, which cannot tell it
    from a deliberate choice: compensation is chosen with the shell variable, which overrides .env."""
    path = ROOT / '.env'
    data = path.read_text()
    upgraded = re.sub(r'^MONSTER_RAID_JOIN_COMMIT=compensation$', 'MONSTER_RAID_JOIN_COMMIT=two-phase', data, flags=re.M)
    if upgraded != data:
        path.write_text(upgraded)
        print('Raid joins now use the two-phase commit (MONSTER_RAID_JOIN_COMMIT=two-phase).')


def deployment_name():
    """Compose passes DEPLOYMENT_NAME to Service Discovery; the machine's host name, as a valid instance name, unless set."""
    path = ROOT / '.env'
    data = path.read_text()
    if re.search(r'^DEPLOYMENT_NAME=.+$', data, re.M) or os.environ.get('DEPLOYMENT_NAME', '').strip():
        return
    name = re.sub(r'[^a-z0-9-]', '-', socket.gethostname().lower().split('.')[0]).strip('-') or 'lab'
    data = re.sub(r'^DEPLOYMENT_NAME=.*\n?', '', data, flags=re.M)
    path.write_text(data + ('' if data.endswith('\n') or not data else '\n') + 'DEPLOYMENT_NAME=' + name + '\n')
    print('Set DEPLOYMENT_NAME to', name)


def demo_admin():
    """Fill only the local demo default; explicit admins always win."""
    path = ROOT / '.env'
    if environment().get('REGISTRY_ADMIN_USER_IDS', '').strip():
        return
    data = path.read_text()
    alice = str(uuid.uuid5(uuid.NAMESPACE_URL, 'tamagotchi-demo:alice'))
    line = 'REGISTRY_ADMIN_USER_IDS=' + alice
    if re.search(r'^REGISTRY_ADMIN_USER_IDS=.*$', data, re.M):
        data = re.sub(r'^REGISTRY_ADMIN_USER_IDS=.*$', line, data, flags=re.M)
    else:
        data += '\n' + line + '\n'
    path.write_text(data)
    print('Configured the local demo Registry administrator.')


def setup():
    env_file()
    managed_services()
    broker_defaults()
    raid_join_default()
    demo_admin()
    deployment_name()
    directory = ROOT / '.secrets'
    directory.mkdir(mode=0o700, exist_ok=True)
    key = directory / 'jwt.pem'
    if not key.exists():
        # The service itself generates its key; no host OpenSSL dependency.
        image = environment().get('USER_MANAGEMENT_IMAGE') or pinned_images()['USER_MANAGEMENT_IMAGE']
        result = run(['docker', 'run', '--rm', image, 'gen-key'], stdout=subprocess.PIPE)
        write_private(key, result.stdout)
    keyfile = directory / 'mongo-keyfile'
    if not keyfile.exists():
        # Replica-set members authenticate each other with this shared key (base64 characters only).
        write_private(keyfile, base64.b64encode(os.urandom(756)).decode())
    tls_bundle(directory)
    print('Local configuration ready; existing credentials and keys preserved.')

def check_password(value):
    if not re.fullmatch(r'[A-Za-z0-9_-]{24,128}', value):
        raise ValueError('Use a URL-safe database password of 24–128 characters')
    return value

def psql(sql, database='postgres', capture=False, host='postgres', timeout=None):
    """Runs SQL as the superuser through HAProxy (postgres:5432 is always the primary).

    A throwaway client container on the Compose network, so this works whichever node is
    primary or stopped. The password travels in the environment, never in arguments.
    """
    env = {**os.environ, 'PGPASSWORD': environment()['POSTGRES_PASSWORD']}
    limits = []
    if timeout:
        # The server cancels a statement (or a commit waiting for a standby) after `timeout` seconds.
        env.update(PGCONNECT_TIMEOUT='3', PGOPTIONS=f'-c statement_timeout={int(timeout * 1000)}')
        limits = ['-e', 'PGCONNECT_TIMEOUT', '-e', 'PGOPTIONS']
    result = run(['docker', 'run', '--rm', '-i', '--network', f'{PROJECT}_default', '-e', 'PGPASSWORD', *limits, TOOLS_IMAGE,
                  'psql', '-h', host, '-U', 'postgres', '-d', database, '-v', 'ON_ERROR_STOP=1', '-qAt'],
                 input=sql.encode(), env=env, stdout=subprocess.PIPE if capture else subprocess.DEVNULL)
    return result.stdout.decode().strip() if capture else None

def wait_for_primary(timeout=120):
    """Patroni elects a leader after its first start; HAProxy then routes postgres:5432 to it."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            if psql('SELECT NOT pg_is_in_recovery()', capture=True) == 't':
                return
        except subprocess.CalledProcessError:
            pass
        if time.monotonic() > deadline:
            raise SystemExit('The PostgreSQL cluster elected no primary; see: docker compose logs postgres-1')
        time.sleep(2)

def ensure_cluster_settings():
    """Patroni reads its bootstrap settings only when a cluster is first created; applying them to
    the live cluster configuration keeps existing clusters in line (contracts/replication.md)."""
    running = set(compose('ps', '--services', '--status', 'running', stdout=subprocess.PIPE).stdout.decode().split())
    node = next(n for n in POSTGRES_NODES if n in running)
    compose('exec', '-T', node, 'patronictl', 'edit-config', '--force', '--quiet',
            '--set', 'synchronous_mode=true', '--set', 'synchronous_mode_strict=true', '--set', 'failsafe_mode=true',
            '--set', 'postgresql.parameters.max_prepared_transactions=64',
            stdout=subprocess.DEVNULL)
    if psql('SHOW max_prepared_transactions', capture=True) == '64':
        return
    # max_prepared_transactions takes effect only after a restart. Patroni flags the nodes within
    # one loop (10 s), then restarts them one at a time, before any service connects.
    print('Restarting the database nodes once to enable prepared transactions.', flush=True)
    for _ in range(30):
        listing = compose('exec', '-T', node, 'patronictl', 'list', '--format', 'json', stdout=subprocess.PIPE).stdout
        if any(member.get('Pending restart') for member in json.loads(listing or b'[]')):
            break
        time.sleep(1)
    compose('exec', '-T', node, 'patronictl', 'restart', 'tamagotchi', '--pending', '--force',
            stdout=subprocess.DEVNULL)
    wait_for_primary()

def copy_lab4_database():
    """Once: copies Lab 4's single-server volume into the cluster, leaving the old volume untouched.

    Each database is restored with --create --clean, so a copy that was interrupted (Ctrl-C, a
    Docker hiccup) simply runs again on the next `up`; only a finished copy sets the marker."""
    if psql("SELECT to_regclass('public.lab5_copied_from_lab4') IS NOT NULL", capture=True) == 't':
        return
    volume = f'{PROJECT}_postgres-data'
    has_old = run(['docker', 'volume', 'inspect', volume], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode == 0
    has_user_databases = psql("SELECT count(*) FROM pg_database WHERE datname NOT IN ('postgres','template0','template1')", capture=True) != '0'
    interrupted = psql("SELECT to_regclass('public.lab5_copy_started') IS NOT NULL", capture=True) == 't'
    if has_old and (interrupted or not has_user_databases):
        users = run(['docker', 'ps', '-q', '--filter', f'volume={volume}'], stdout=subprocess.PIPE).stdout.decode().split()
        if users:
            # A second server on a data directory that a running Lab 4 server still uses would
            # corrupt it, and that server would also answer for the alias postgres.
            raise SystemExit(f'The Lab 4 volume {volume} is still in use by container {users[0]}; '
                             'stop the Lab 4 stack (python3 scripts/lab.py down) and run up again.')
        print('Copying the Lab 4 database volume into the cluster (once).', flush=True)
        psql('CREATE TABLE IF NOT EXISTS lab5_copy_started (at timestamptz NOT NULL DEFAULT now())')
        name = f'{PROJECT}-lab4-copy'
        run(['docker', 'run', '-d', '--rm', '--name', name, '-v', f'{volume}:/var/lib/postgresql/data', TOOLS_IMAGE], stdout=subprocess.DEVNULL)
        try:
            for _ in range(60):
                if run(['docker', 'exec', name, 'pg_isready', '-U', 'postgres'], stdout=subprocess.DEVNULL, check=False).returncode == 0:
                    break
                time.sleep(1)
            psql(tolerant_roles(run(['docker', 'exec', name, 'pg_dumpall', '-U', 'postgres', '--globals-only'],
                                    stdout=subprocess.PIPE).stdout.decode()))
            databases = run(['docker', 'exec', name, 'psql', '-U', 'postgres', '-Atc',
                             "SELECT datname FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres'"],
                            stdout=subprocess.PIPE).stdout.decode().split()
            for database in databases:
                dump = run(['docker', 'exec', name, 'pg_dump', '-U', 'postgres', '-Fc', database], stdout=subprocess.PIPE).stdout
                restore(dump)
        finally:
            run(['docker', 'stop', name], stdout=subprocess.DEVNULL, check=False)
    psql('CREATE TABLE IF NOT EXISTS lab5_copied_from_lab4 (at timestamptz NOT NULL DEFAULT now())')
    psql('DROP TABLE IF EXISTS lab5_copy_started')

def tolerant_roles(globals_sql):
    """The roles of a globals dump, safe to apply again: CREATE ROLE skips a role that exists, and
    the cluster's own superuser is left alone."""
    lines = []
    for line in globals_sql.splitlines():
        if re.match(r'^(DROP|CREATE|ALTER) ROLE (IF EXISTS )?postgres\b', line):
            continue
        created = re.match(r'^CREATE ROLE ([^;]+);$', line)
        if created:
            line = f'DO $$ BEGIN CREATE ROLE {created.group(1)}; EXCEPTION WHEN duplicate_object THEN NULL; END $$;'
        lines.append(line)
    return '\n'.join(lines)

def restore(dump):
    """Restores one custom-format database dump on the primary, replacing that database if it exists."""
    env = {**os.environ, 'PGPASSWORD': environment()['POSTGRES_PASSWORD']}
    run(['docker', 'run', '--rm', '-i', '--network', f'{PROJECT}_default', '-e', 'PGPASSWORD', TOOLS_IMAGE,
         'pg_restore', '-h', 'postgres', '-U', 'postgres', '-d', 'postgres', '--create', '--clean', '--if-exists',
         '--exit-on-error'], input=dump, env=env, stdout=subprocess.DEVNULL)

def provision():
    env = environment()
    for entry in json.loads((ROOT / 'deployment/databases.json').read_text()):
        database, role = entry['database'], entry['role']
        if not all(re.fullmatch(r'[a-z][a-z0-9_]{0,62}', v) for v in (database, role)):
            raise ValueError('Database and role names must be lowercase SQL identifiers')
        password = check_password(env[entry['password_env']])
        # Names/passwords validated; stdin avoids secrets in process arguments.
        sql = f"""SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', '{role}', '{password}')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname='{role}')\n\\gexec
SELECT format('CREATE DATABASE %I OWNER %I', '{database}', '{role}')
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname='{database}')\n\\gexec
REVOKE CONNECT ON DATABASE {database} FROM PUBLIC;
GRANT CONNECT ON DATABASE {database} TO {role};
"""
        psql(sql)
    # Lab 5 (contracts/data-warehouse.md): one read-only login for the ETL. Roles are
    # cluster-wide; it may connect to every service database but reads only their etl views.
    etl_password = check_password(env['ETL_DB_PASSWORD'])
    databases = [entry['database'] for entry in json.loads((ROOT / 'deployment/databases.json').read_text())]
    grants = ''.join(f'GRANT CONNECT ON DATABASE {database} TO etl_reader;\n' for database in databases)
    psql(f"""SELECT format('CREATE ROLE etl_reader LOGIN PASSWORD %L', '{etl_password}')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname='etl_reader')\\gexec
{grants}""")
    check_password(env['REGISTRY_DB_PASSWORD'])
    # Initiates the replica set, adds its members and creates the registry user; passwords come
    # from the container environment.
    script = (ROOT / 'deployment/mongo-init.js').read_text()
    compose('exec', '-T', '-e', 'MONGO_MEMBERS=' + ','.join(m + ':27017' for m in MONGO_MEMBERS), 'mongo',
            'mongosh', '--quiet', '--nodb', '--eval', script, stdout=subprocess.DEVNULL)
    print('Missing databases/roles created; existing data and passwords preserved.')

def refresh_images(offline=False):
    """Pulls the team images Compose resolves (the pins, or an .env override) on every startup; offline starts from the cache."""
    if offline:
        print('Offline: no images are pulled; starting from the cached images.', flush=True)
        return
    print('Checking Docker Hub for the pinned service images before startup.', flush=True)
    # A missing/inaccessible tag aborts before migrations or container changes. Only the team's
    # images are refreshed; the others (databases, cache, monitoring) are pulled when missing.
    compose('pull', '--policy', 'always', *IMAGES)
    compose('pull', '--policy', 'missing')


def unhealthy_containers():
    """Services of the deployment whose container is not running, or is not healthy, per `docker compose ps`."""
    output = compose('ps', '--format', 'json', stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False).stdout.decode()
    try:
        rows = json.loads(output)
    except ValueError:  # older Compose prints one JSON object per line
        rows = [json.loads(line) for line in output.splitlines() if line.strip()]
    rows = rows if isinstance(rows, list) else [rows]
    return sorted({row.get('Service') or row.get('Name') for row in rows
                   if row.get('State') != 'running' or row.get('Health') in ('unhealthy', 'starting')} - {None})


def report_gateway_readiness():
    """After a failed `up`: names the owners Gateway's /readyz reports as not ready (each `field` of
    error.details whose `reason` is "not ready" in its 503 answer); without that, lists the containers
    `docker compose ps` shows as unhealthy."""
    owners, status = None, None
    try:
        try:
            with urllib.request.urlopen(GATEWAY_READYZ, timeout=5) as response:
                status, body = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, body = error.code, error.read()
        if status == 200:
            return
        try:
            details = json.loads(body)['error']['details']
            owners = [d['field'] for d in details if isinstance(d, dict) and d.get('reason') == 'not ready'
                      and isinstance(d.get('field'), str)] or None
        except (ValueError, KeyError, TypeError):
            owners = None
    except Exception as error:  # unreachable, or a broken answer (http.client.HTTPException included)
        print(f'Gateway /readyz is not reachable ({error}); see: docker compose logs gateway')
    if owners:
        print(f'Gateway /readyz answers {status}. Owners not ready: {", ".join(owners)}.')
        return
    if status is not None:
        print(f'Gateway /readyz answers {status} without naming the owners that are not ready.')
    try:
        unhealthy = unhealthy_containers()
    except Exception:
        unhealthy = None
    if unhealthy:
        print('Containers not running or not healthy:', ', '.join(unhealthy))
    elif unhealthy is None:
        print('Could not list the containers; run: docker compose ps')


def light_cleanup():
    """Switching a running full lab to the light one: removes the containers the light profile leaves out
    (data volumes stay). Stacks enabled with COMPOSE_PROFILES are kept."""
    enabled = set(environment().get('COMPOSE_PROFILES', '').split(','))
    names = [*LIGHT_EXTRA_REPLICAS, *(n for group, members in LIGHT_OPTIONAL.items() if group not in enabled for n in members)]
    result = compose('rm', '-sf', *names, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False)
    if result.returncode:
        detail = (result.stderr or b'').decode(errors='replace').strip()
        print(f'Warning: could not remove the containers the light profile leaves out ({detail or "exit status " + str(result.returncode)}); '
              'they may still be running.')


def recreate_after_new_certificates(light):
    """A replaced TLS bundle (new CA) only reaches containers that are recreated."""
    marker = ROOT / '.secrets' / TLS_CHANGED_MARKER
    if not marker.exists():
        return
    print('The TLS bundle changed; recreating the containers that use it.', flush=True)
    names = (*IMAGES, *(() if light else LIGHT_EXTRA_REPLICAS))
    compose('up', '-d', '--no-deps', '--pull', 'never', '--force-recreate', *names)
    marker.unlink()


def grant_etl_reader():
    """After migrations: lets etl_reader read every service's etl views, including databases
    migrated before the role existed. Owners keep control of what their views contain."""
    for entry in json.loads((ROOT / 'deployment/databases.json').read_text()):
        psql("""DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_namespace WHERE nspname = 'etl') THEN
    GRANT USAGE ON SCHEMA etl TO etl_reader;
    GRANT SELECT ON ALL TABLES IN SCHEMA etl TO etl_reader;
  END IF;
END $$;""", database=entry['database'])

def db_status():
    """Lab 5 demo: which node is primary, which replica is synchronous, and their lag."""
    running = set(compose('ps', '--services', '--status', 'running', stdout=subprocess.PIPE).stdout.decode().split())
    node = next((n for n in POSTGRES_NODES if n in running), None)
    if node is None:
        raise SystemExit('No PostgreSQL node is running.')
    compose('exec', '-T', node, 'patronictl', 'list')
    # The first member holds the root password in its environment, so it never appears in arguments.
    script = ("db = connect('mongodb://root:' + encodeURIComponent(process.env.MONGO_INITDB_ROOT_PASSWORD) + "
              "'@localhost:27017/admin?directConnection=true');"
              "rs.status().members.forEach(m => print(m.name.padEnd(16) + m.stateStr))")
    if 'mongo' in running:
        compose('exec', '-T', 'mongo', 'mongosh', '--quiet', '--nodb', '--eval', script)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['setup', 'up', 'provision', 'migrate', 'seed', 'down', 'status', 'db-status', 'etl'])
    parser.add_argument('--full', action='store_true', help='etl: empty the warehouse and rebuild it from scratch')
    parser.add_argument('--offline', action='store_true', help='up: pull nothing; start from the cached images')
    parser.add_argument('--light', action='store_true', help='up/down/status: one replica per service, monitoring and analytics off (compose.light.yaml)')
    arguments = parser.parse_args()
    command = arguments.command
    if arguments.light:
        os.environ['COMPOSE_FILE'] = os.pathsep.join(['compose.yaml', LIGHT_FILE])
    if command == 'setup':
        setup()
    elif command == 'up':
        refresh_images(arguments.offline)
        # Certificates that expire within 30 days are replaced here too, before any container needs them.
        tls_bundle(ROOT / '.secrets')
        if arguments.light:
            light_cleanup()
        # --remove-orphans first: a Lab 4 postgres container left running would still answer for
        # the alias postgres and hold the volume the copy reads.
        compose('up', '-d', '--wait', '--pull', 'never', '--remove-orphans', *DATA_SERVICES)
        wait_for_primary()
        ensure_cluster_settings()
        copy_lab4_database()
        provision()
        for service in SERVICES:
            compose('run', '--rm', '--no-deps', '--pull', 'never', service, 'migrate')
            compose('run', '--rm', '--no-deps', '--pull', 'never', service, 'seed')
        grant_etl_reader()
        # --remove-orphans drops containers of services Compose no longer defines, such as Kafka.
        try:
            recreate_after_new_certificates(arguments.light)
            compose('up', '-d', '--wait', '--pull', 'never', '--remove-orphans')
        except subprocess.CalledProcessError:
            report_gateway_readiness()
            raise
    elif command == 'provision':
        provision()
    elif command in ('migrate', 'seed'):
        for service in SERVICES:
            compose('run', '--rm', '--no-deps', service, command)
    elif command == 'db-status':
        db_status()
    elif command == 'etl':
        # One ETL pass now (Lab 5 demo), instead of waiting for the next 5-minute run.
        compose('run', '--rm', '--no-deps', '--pull', 'never', 'etl', '--full' if arguments.full else '--once')
    elif command == 'down':
        compose('down', '--remove-orphans')  # Deliberately retains all data volumes.
    else:
        compose('ps')

if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError:
        raise SystemExit('Docker operation failed; resolve the error above and retry. No stale-image fallback is used.')
