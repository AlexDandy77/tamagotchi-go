"""Check upgrade hints without reading or changing real local credentials."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import lab


class SetupTests(unittest.TestCase):
    def test_upgrade_preserves_existing_credentials_and_comments_out_latest_images(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "compose.yaml").write_text(
                "    image: ${USER_MANAGEMENT_IMAGE:-team/users:1.2.3}\n    image: ${GATEWAY_IMAGE:-team/gateway:2.0.0}\n"
                "    image: ${BATTLE_IMAGE:-team/battle:3.0.1}\n"
            )
            (root / ".env.example").write_text("SEED_PASSWORD=generated-by-setup\n# GATEWAY_IMAGE=team/gateway:2.0.0\n")
            original = (
                "SEED_PASSWORD=private-local-test-value\nUSER_MANAGEMENT_IMAGE=team/users:latest\n"
                "GATEWAY_IMAGE=team/gateway:2.0.0\nBATTLE_IMAGE=other/battle:latest\n"
            )
            (root / ".env").write_text(original)
            output = io.StringIO()
            with patch.object(lab, "ROOT", root), contextlib.redirect_stdout(output):
                lab.env_file()
                after = (root / ".env").read_text()
                lab.env_file()
            self.assertEqual(
                after,
                "SEED_PASSWORD=private-local-test-value\n# USER_MANAGEMENT_IMAGE=team/users:latest\n"
                "GATEWAY_IMAGE=team/gateway:2.0.0\nBATTLE_IMAGE=other/battle:latest\n",
            )
            self.assertEqual((root / ".env").read_text(), after)
            self.assertIn("Commented out in .env, so the images pinned in compose.yaml apply: USER_MANAGEMENT_IMAGE", output.getvalue())
            self.assertIn("Kept existing image selections: GATEWAY_IMAGE, BATTLE_IMAGE", output.getvalue())
            self.assertNotIn("private-local-test-value", output.getvalue())

    def test_new_env_has_no_image_lines_so_the_pins_apply(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "compose.yaml").write_text("    image: ${GATEWAY_IMAGE:-team/gateway:2.0.0}\n")
            (root / ".env.example").write_text("SEED_PASSWORD=generated-by-setup\n# GATEWAY_IMAGE=team/gateway:2.0.0\n")
            with patch.object(lab, "ROOT", root), contextlib.redirect_stdout(io.StringIO()):
                lab.env_file()
            self.assertNotIn("\nGATEWAY_IMAGE=", "\n" + (root / ".env").read_text())

    def test_compose_pins_every_team_image_to_a_release(self):
        pins = lab.pinned_images()
        self.assertEqual(set(pins), {s.upper().replace("-", "_") + "_IMAGE" for s in lab.IMAGES})
        for image in pins.values():
            self.assertRegex(image, r":\d+\.\d+\.\d+$")

    def test_environment_honors_overrides_with_custom_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.env"
            path.write_text("SEED_PASSWORD=file-value\n")
            with patch.dict(os.environ, {"SEED_PASSWORD": "override"}, clear=True):
                self.assertEqual(lab.environment(path)["SEED_PASSWORD"], "override")

    def test_notification_is_prepared_in_initial_tls_bundle(self):
        self.assertIn("notification", lab.TLS_SERVICES)
        self.assertIn("notification", lab.NON_ROOT_SERVICES)

    def test_service_discovery_gets_a_readable_certificate_and_its_image_refreshes(self):
        self.assertIn("service-discovery", lab.TLS_SERVICES)
        self.assertIn("service-discovery", lab.NON_ROOT_SERVICES)
        self.assertEqual(lab.IMAGES, (*lab.SERVICES, "gateway", "service-discovery", "message-broker"))
        self.assertIn("message-broker", lab.TLS_SERVICES)
        self.assertIn("message-broker", lab.NON_ROOT_SERVICES)
        # It has no database, so setup neither migrates nor seeds it.
        self.assertNotIn("service-discovery", lab.SERVICES)

class StartupImagesTests(unittest.TestCase):
    def test_startup_pulls_the_team_images_compose_resolves(self):
        output = io.StringIO()
        with patch.object(lab, 'compose') as compose, patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(output):
            lab.refresh_images()
            # Compose picks the pins or an .env override; startup rewrites nothing.
            self.assertEqual(os.environ, {})
            # Only the team's images are refreshed; everything else is pulled when missing.
            self.assertEqual([c.args for c in compose.call_args_list],
                             [('pull', '--policy', 'always', *lab.IMAGES), ('pull', '--policy', 'missing')])

    def test_offline_startup_pulls_nothing(self):
        with patch.object(lab, 'compose') as compose, patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(io.StringIO()):
            lab.refresh_images(offline=True)
            self.assertEqual(os.environ, {})
        compose.assert_not_called()

    def test_startup_completes_without_deleted_demo_helper(self):
        with patch.object(lab, 'refresh_images'), patch.object(lab, 'tls_bundle'), patch.object(lab, 'provision'), patch.object(lab, 'compose') as compose, \
                patch.object(lab, 'wait_for_primary') as wait, patch.object(lab, 'ensure_cluster_settings'), \
                patch.object(lab, 'copy_lab4_database') as copy, patch.object(lab, 'grant_etl_reader') as grant, \
                patch('sys.argv', ['lab.py', 'up']):
            lab.main()
        # The data stores start first (Lab 5: the Patroni cluster, HAProxy and the Mongo replica set);
        # every event goes through the Message Broker, so no Kafka.
        self.assertEqual(compose.call_args_list[0].args, ('up', '-d', '--wait', '--pull', 'never', '--remove-orphans', *lab.DATA_SERVICES))
        self.assertIn('haproxy', lab.DATA_SERVICES)
        wait.assert_called_once_with()
        copy.assert_called_once_with()
        grant.assert_called_once_with()  # after migrations, so every service's etl views are readable
        self.assertEqual(compose.call_args.args, ('up', '-d', '--wait', '--pull', 'never', '--remove-orphans'))

    def run_up(self, *flags, marker=False, fail=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.secrets').mkdir()
            (root / '.env').write_text('')
            if marker:
                (root / '.secrets' / lab.TLS_CHANGED_MARKER).touch()
            calls = []

            def fake_compose(*args, **kwargs):
                calls.append(args)
                if fail and args[:2] == ('up', '-d') and '--wait' in args and '--remove-orphans' in args and len(calls) > 2:
                    raise subprocess.CalledProcessError(1, 'up')
                return subprocess.CompletedProcess(args, 0, stdout=b'', stderr=b'')

            with patch.object(lab, 'ROOT', root), patch.object(lab, 'refresh_images') as refresh, \
                    patch.object(lab, 'tls_bundle') as bundle, patch.object(lab, 'provision'), \
                    patch.object(lab, 'compose', side_effect=fake_compose), patch.object(lab, 'wait_for_primary'), \
                    patch.object(lab, 'ensure_cluster_settings'), patch.object(lab, 'copy_lab4_database'), \
                    patch.object(lab, 'grant_etl_reader'), patch.object(lab, 'report_gateway_readiness') as report, \
                    patch.dict(os.environ, {}, clear=True), patch('sys.argv', ['lab.py', 'up', *flags]):
                try:
                    lab.main()
                except subprocess.CalledProcessError:
                    pass
                self.assertEqual(os.environ.get('COMPOSE_FILE'), os.pathsep.join(['compose.yaml', lab.LIGHT_FILE]) if '--light' in flags else None)
            return calls, refresh, bundle, report, (root / '.secrets' / lab.TLS_CHANGED_MARKER).exists()

    def test_up_checks_certificates_and_passes_offline_to_the_image_refresh(self):
        calls, refresh, bundle, _, _ = self.run_up('--offline')
        refresh.assert_called_once_with(True)
        bundle.assert_called_once()
        self.assertFalse(any(c[0] == 'rm' for c in calls))

    def test_up_recreates_the_containers_once_after_new_certificates(self):
        calls, _, _, _, left = self.run_up(marker=True)
        recreate = [c for c in calls if '--force-recreate' in c]
        self.assertEqual(len(recreate), 1)
        self.assertEqual(recreate[0][-len(lab.IMAGES) - 4:], (*lab.IMAGES, *lab.LIGHT_EXTRA_REPLICAS))
        self.assertFalse(left)

    def test_light_up_removes_what_the_profile_leaves_out_and_skips_the_extra_replicas(self):
        calls, _, _, _, _ = self.run_up('--light', marker=True)
        removed = next(c for c in calls if c[0] == 'rm')
        self.assertIn('guild-2', removed)
        self.assertIn('grafana', removed)
        recreate = next(c for c in calls if '--force-recreate' in c)
        self.assertNotIn('guild-2', recreate)
        self.assertIn('guild', recreate)

    def test_light_up_keeps_the_stacks_enabled_by_profile_in_the_shell_or_in_env(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for shell, file in (({'COMPOSE_PROFILES': 'monitoring'}, ''), ({}, 'COMPOSE_PROFILES=monitoring\n')):
                (root / '.env').write_text(file)
                with patch.object(lab, 'ROOT', root), patch.dict(os.environ, shell, clear=True), \
                        patch.object(lab, 'compose', return_value=subprocess.CompletedProcess([], 0, stderr=b'')) as compose:
                    lab.light_cleanup()
                removed = compose.call_args.args
                self.assertIn('warehouse', removed)
                self.assertNotIn('grafana', removed)

    def test_light_up_reports_a_failed_removal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.env').write_text('')
            output = io.StringIO()
            with patch.object(lab, 'ROOT', root), patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(output), \
                    patch.object(lab, 'compose', return_value=subprocess.CompletedProcess([], 1, stderr=b'daemon down')):
                lab.light_cleanup()
        self.assertIn('could not remove', output.getvalue())
        self.assertIn('daemon down', output.getvalue())

    def test_a_failed_up_reports_gateway_readiness(self):
        _, _, _, report, _ = self.run_up(marker=True, fail=True)
        report.assert_called_once_with()

    def test_missing_release_aborts_startup(self):
        import subprocess
        with patch.object(lab, 'refresh_images', side_effect=subprocess.CalledProcessError(1, 'pull')), patch.object(lab, 'compose') as compose, patch('sys.argv', ['lab.py', 'up']):
            with self.assertRaises(subprocess.CalledProcessError):
                lab.main()
            compose.assert_not_called()


class RaidJoinDefaultTests(unittest.TestCase):
    def test_moves_the_previous_default_to_two_phase_and_keeps_other_values(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for before, after in (('compensation', 'two-phase'), ('two-phase', 'two-phase')):
                (root / '.env').write_text(f'SEED_PASSWORD=x\nMONSTER_RAID_JOIN_COMMIT={before}\n')
                with patch.object(lab, 'ROOT', root), contextlib.redirect_stdout(io.StringIO()):
                    lab.raid_join_default()
                self.assertEqual((root / '.env').read_text(), f'SEED_PASSWORD=x\nMONSTER_RAID_JOIN_COMMIT={after}\n')


class DemoAdminTests(unittest.TestCase):
    def test_sets_demo_admin_once_without_changing_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = 'SEED_PASSWORD=private-demo-value\nREGISTRY_ADMIN_USER_IDS=\n'
            (root / '.env').write_text(original)
            with patch.object(lab, 'ROOT', root), patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(io.StringIO()):
                lab.demo_admin()
                once = (root / '.env').read_text()
                lab.demo_admin()
            self.assertEqual(once, (root / '.env').read_text())
            self.assertIn('SEED_PASSWORD=private-demo-value', once)
            self.assertNotIn('REGISTRY_ADMIN_USER_IDS=\n', once)

    def test_preserves_explicit_admin_in_file_and_process_override(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for value, override in [('custom-admin', {}), ('', {'REGISTRY_ADMIN_USER_IDS': 'override-admin'})]:
                original = 'REGISTRY_ADMIN_USER_IDS=' + value + '\n'
                (root / '.env').write_text(original)
                with patch.object(lab, 'ROOT', root), patch.dict(os.environ, override, clear=True):
                    lab.demo_admin()
                self.assertEqual((root / '.env').read_text(), original)


class ManagedServicesTests(unittest.TestCase):
    CURRENT = 'user-management,battle,guild,package-registry,map,monster-raid,tamagotchi,notification'

    def run_setup(self, root, value):
        (root / '.env.example').write_text('DISCOVERY_MANAGED_SERVICES=' + self.CURRENT + '\n')
        (root / '.env').write_text('SEED_PASSWORD=private-value\nDISCOVERY_MANAGED_SERVICES=' + value + '\n')
        with patch.object(lab, 'ROOT', root), contextlib.redirect_stdout(io.StringIO()):
            lab.managed_services()
        return (root / '.env').read_text()

    def test_moves_the_previous_default_to_every_service(self):
        with tempfile.TemporaryDirectory() as directory:
            after = self.run_setup(Path(directory), lab.PREVIOUS_MANAGED_DEFAULTS[0])
        self.assertEqual(after, 'SEED_PASSWORD=private-value\nDISCOVERY_MANAGED_SERVICES=' + self.CURRENT + '\n')

    def test_keeps_an_explicit_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            for value in ('map,monster-raid', ''):
                after = self.run_setup(Path(directory), value)
                self.assertIn('DISCOVERY_MANAGED_SERVICES=' + value + '\n', after)


class AppEnvTests(unittest.TestCase):
    def test_setup_adds_development_mode_to_an_older_env_and_keeps_a_value_already_set(self):
        example = (Path(lab.__file__).resolve().parents[1] / '.env.example').read_text()
        self.assertIn('\nAPP_ENV=development\n', example)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.env.example').write_text(example)
            (root / 'compose.yaml').write_text((Path(lab.__file__).resolve().parents[1] / 'compose.yaml').read_text())
            for original, expected in (('SEED_PASSWORD=x\n', 'APP_ENV=development\n'), ('APP_ENV=production\n', None)):
                (root / '.env').write_text(original)
                with patch.object(lab, 'ROOT', root), contextlib.redirect_stdout(io.StringIO()):
                    lab.env_file()
                after = (root / '.env').read_text()
                if expected:
                    self.assertIn(expected, after)
                else:
                    self.assertEqual(after.count('APP_ENV='), 1)
                    self.assertIn('APP_ENV=production\n', after)


class DeploymentNameTests(unittest.TestCase):
    def run_setup(self, original, shell=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.env').write_text(original)
            with patch.object(lab, 'ROOT', root), patch.dict(os.environ, shell or {}, clear=True), \
                    patch.object(lab.socket, 'gethostname', return_value='Alexs-MacBook.local'), contextlib.redirect_stdout(io.StringIO()):
                lab.deployment_name()
                lab.deployment_name()
            return (root / '.env').read_text()

    def test_writes_the_lowercased_host_name_once_when_it_is_missing(self):
        self.assertEqual(self.run_setup('SEED_PASSWORD=x\n'), 'SEED_PASSWORD=x\nDEPLOYMENT_NAME=alexs-macbook\n')
        self.assertEqual(self.run_setup('DEPLOYMENT_NAME=\nSEED_PASSWORD=x'), 'SEED_PASSWORD=x\nDEPLOYMENT_NAME=alexs-macbook\n')

    def test_keeps_a_name_already_set_in_the_file_or_the_shell(self):
        self.assertEqual(self.run_setup('DEPLOYMENT_NAME=lab-a\n'), 'DEPLOYMENT_NAME=lab-a\n')
        self.assertEqual(self.run_setup('SEED_PASSWORD=x\n', {'DEPLOYMENT_NAME': 'shell'}), 'SEED_PASSWORD=x\n')

    def test_compose_passes_the_name_and_the_cors_origins(self):
        import yaml
        root = Path(lab.__file__).resolve().parents[1]
        services = yaml.safe_load((root / 'compose.yaml').read_text())['services']
        self.assertEqual(services['service-discovery']['environment']['DEPLOYMENT_NAME'], '${DEPLOYMENT_NAME:-}')
        self.assertEqual(services['gateway']['environment']['CORS_ORIGINS'], '${CORS_ORIGINS:-}')


class CertificateTests(unittest.TestCase):
    def test_generated_validity_is_ten_years_for_the_ca_and_825_days_for_services(self):
        self.assertIn('-out ca.pem -days 3650', lab.TLS_SCRIPT)
        self.assertIn('-out "$name.pem" -days 825', lab.TLS_SCRIPT)
        self.assertIn('-checkend %d' % (30 * 86400), lab.TLS_CHECK_SCRIPT)

    def bundle(self, root):
        tls = root / '.secrets' / 'tls'
        tls.mkdir(parents=True)
        for name in ('ca', *lab.TLS_SERVICES):
            (tls / f'{name}.pem').write_text('x')
        for name in lab.TLS_SERVICES:
            (tls / f'{name}-key.pem').write_text('x')
        return tls

    def test_a_valid_bundle_is_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tls = self.bundle(root)
            with patch.object(lab, 'ROOT', root), patch.object(lab, 'expiring_certificates', return_value=[]), \
                    patch.object(lab, 'run') as run:
                self.assertFalse(lab.tls_bundle(root / '.secrets'))
            run.assert_not_called()
            self.assertTrue(tls.exists())
            self.assertFalse((root / '.secrets' / lab.TLS_CHANGED_MARKER).exists())

    def test_a_bundle_with_an_expiring_certificate_is_replaced_and_marked(self):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode='w') as out:
            for name in ('ca.pem', *(f'{s}{suffix}' for s in lab.TLS_SERVICES for suffix in ('.pem', '-key.pem'))):
                data = b'new'
                info = tarfile.TarInfo(name)
                info.size = len(data)
                out.addfile(info, io.BytesIO(data))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.bundle(root)
            output = io.StringIO()
            with patch.object(lab, 'ROOT', root), patch.object(lab, 'expiring_certificates', return_value=['gateway']), \
                    patch.object(lab, 'run', return_value=subprocess.CompletedProcess([], 0, stdout=archive.getvalue())), \
                    contextlib.redirect_stdout(output):
                self.assertTrue(lab.tls_bundle(root / '.secrets'))
            self.assertEqual((root / '.secrets' / 'tls' / 'ca.pem').read_bytes(), b'new')
            self.assertFalse(any((root / '.secrets' / 'tls' / n).exists() for n in ('ca-key.pem',)))
            self.assertTrue((root / '.secrets' / lab.TLS_CHANGED_MARKER).exists())
            self.assertEqual(len([n for n in os.listdir(root / '.secrets') if n.startswith('tls.replaced-')]), 1)
            self.assertIn('expires within 30 days (gateway)', output.getvalue())

    def archive(self):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode='w') as out:
            for name in ('ca.pem', *(f'{s}{suffix}' for s in lab.TLS_SERVICES for suffix in ('.pem', '-key.pem'))):
                info = tarfile.TarInfo(name)
                info.size = 3
                out.addfile(info, io.BytesIO(b'new'))
        return archive.getvalue()

    def test_a_missing_bundle_is_generated_marked_and_creates_secrets_with_its_parents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            secrets_dir = root / 'nested' / '.secrets'
            with patch.object(lab, 'ROOT', root), contextlib.redirect_stdout(io.StringIO()), \
                    patch.object(lab, 'run', return_value=subprocess.CompletedProcess([], 0, stdout=self.archive())):
                self.assertTrue(lab.tls_bundle(secrets_dir))
            self.assertTrue((secrets_dir / lab.TLS_CHANGED_MARKER).exists())
            self.assertEqual((secrets_dir / 'tls' / 'ca.pem').read_bytes(), b'new')

    def test_the_marker_is_written_before_the_old_bundle_moves(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.bundle(root)
            (root / '.secrets' / 'tls' / 'gateway.pem').unlink()
            with patch.object(lab, 'ROOT', root), contextlib.redirect_stdout(io.StringIO()), \
                    patch.object(lab, 'run', return_value=subprocess.CompletedProcess([], 0, stdout=b'not a tar')):
                with self.assertRaises(Exception):
                    lab.tls_bundle(root / '.secrets')
            self.assertTrue((root / '.secrets' / lab.TLS_CHANGED_MARKER).exists())

    def test_an_unreadable_bundle_is_an_error_and_is_not_regenerated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tls = self.bundle(root)
            failed = subprocess.CompletedProcess([], 2, stdout=b'', stderr=b'cannot read gateway.pem')
            with patch.object(lab, 'ROOT', root), patch.object(lab, 'run', return_value=failed) as run:
                with self.assertRaises(SystemExit) as stopped:
                    lab.tls_bundle(root / '.secrets')
            self.assertIn('cannot read gateway.pem', str(stopped.exception))
            self.assertEqual(run.call_count, 1)
            self.assertTrue((tls / 'ca.pem').exists())
            self.assertFalse((root / '.secrets' / lab.TLS_CHANGED_MARKER).exists())

    def test_the_check_script_fails_instead_of_listing_an_unreadable_certificate(self):
        self.assertIn('cd /tls || exit 2', lab.TLS_CHECK_SCRIPT)
        self.assertIn('exit 2', lab.TLS_CHECK_SCRIPT.split('for name')[1])

    def test_the_check_runs_in_the_tools_container_on_a_read_only_mount(self):
        with patch.object(lab, 'run', return_value=subprocess.CompletedProcess([], 0, stdout=b'ca\ngateway\n')) as run:
            self.assertEqual(lab.expiring_certificates(Path('/x/tls')), ['ca', 'gateway'])
        command = run.call_args.args[0]
        self.assertIn('/x/tls:/tls:ro', command)
        self.assertIn(lab.TOOLS_IMAGE, command)


class GatewayReadinessTests(unittest.TestCase):
    NOT_READY = (b'{"error":{"code":"NOT_READY","message":"Required destination not ready","details":['
                 b'{"field":"guild","reason":"not ready"},{"field":"tamagotchi","reason":"not ready"}]}}')

    def report(self, status, body, containers=None):
        import urllib.error
        output = io.StringIO()
        error = urllib.error.HTTPError(lab.GATEWAY_READYZ, status, 'x', {}, io.BytesIO(body))
        rows = json.dumps(containers or []).encode()
        with patch('urllib.request.urlopen', side_effect=error), \
                patch.object(lab, 'compose', return_value=subprocess.CompletedProcess([], 0, stdout=rows)), \
                contextlib.redirect_stdout(output):
            lab.report_gateway_readiness()
        return output.getvalue()

    def test_names_the_owners_in_error_details_not_ready(self):
        text = self.report(503, self.NOT_READY)
        self.assertIn('answers 503', text)
        self.assertIn('Owners not ready: guild, tamagotchi.', text)

    def test_falls_back_to_the_unhealthy_containers_when_the_answer_names_no_owner(self):
        containers = [{'Service': 'guild', 'State': 'running', 'Health': 'unhealthy'},
                      {'Service': 'map', 'State': 'running', 'Health': 'healthy'},
                      {'Service': 'battle', 'State': 'exited', 'Health': ''}]
        for body in (b'{"error":{"code":"NOT_READY"}}', b'not json', b'{"error":{"details":[{"field":"guild","reason":"invalid"}]}}', b'{"error":{"details":{"notReady":["guild"]}}}'):
            text = self.report(503, body, containers)
            self.assertIn('without naming the owners', text)
            self.assertIn('Containers not running or not healthy: battle, guild', text)
            self.assertNotIn('map', text)

    def test_the_fallback_reads_one_object_per_line_too(self):
        rows = b'{"Service":"guild","State":"running","Health":"unhealthy"}\n{"Service":"map","State":"running"}\n'
        with patch.object(lab, 'compose', return_value=subprocess.CompletedProcess([], 0, stdout=rows)):
            self.assertEqual(lab.unhealthy_containers(), ['guild'])

    def test_a_ready_gateway_prints_nothing(self):
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return b'{"status":"ready"}'
        output = io.StringIO()
        with patch('urllib.request.urlopen', return_value=Response()), contextlib.redirect_stdout(output):
            lab.report_gateway_readiness()
        self.assertEqual(output.getvalue(), '')

    def test_an_unreachable_gateway_or_a_broken_answer_is_reported_and_falls_back(self):
        import http.client
        for failure in (OSError('refused'), http.client.IncompleteRead(b'')):
            output = io.StringIO()
            with patch('urllib.request.urlopen', side_effect=failure), \
                    patch.object(lab, 'compose', side_effect=RuntimeError('no docker')), contextlib.redirect_stdout(output):
                lab.report_gateway_readiness()
            self.assertIn('not reachable', output.getvalue())
            self.assertIn('docker compose ps', output.getvalue())


class LightProfileTests(unittest.TestCase):
    def test_the_light_file_only_names_services_of_the_default_deployment(self):
        import yaml
        root = Path(lab.__file__).resolve().parents[1]
        base = yaml.safe_load((root / 'compose.yaml').read_text())['services']
        light = yaml.safe_load((root / lab.LIGHT_FILE).read_text())['services']
        self.assertLessEqual(set(light), set(base))
        self.assertEqual({n for n, v in light.items() if v.get('deploy', {}).get('replicas') == 1},
                         {n for n, v in base.items() if v.get('deploy', {}).get('replicas') == 3})
        self.assertEqual({n for n, v in light.items() if v.get('profiles') == ['full']}, set(lab.LIGHT_EXTRA_REPLICAS))
        optional = {n for members in lab.LIGHT_OPTIONAL.values() for n in members}
        self.assertEqual({n for n, v in light.items() if v.get('profiles') and v['profiles'] != ['full']}, optional)
        for member in lab.MONGO_MEMBERS:
            self.assertEqual(light[member]['command'][-2:], ['--wiredTigerCacheSizeGB', '0.25'])
        # Three Patroni nodes stay, and nothing the light file drops is a dependency of what stays.
        self.assertFalse(set(light) & set(lab.POSTGRES_NODES))
        dropped = set(lab.LIGHT_EXTRA_REPLICAS) | optional
        for name, service in base.items():
            if name not in dropped:
                depends = service.get('depends_on') or []
                self.assertFalse(dropped & set(depends), name)
        # 11 data stores + Gateway, Discovery, Broker + 8 services, one container each
        self.assertEqual(len(base) - len(dropped), 22)


if __name__ == "__main__":
    unittest.main()

class BrokerDefaultsTests(unittest.TestCase):
    def test_upgrades_old_defaults_but_preserves_custom_and_final_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.env.example').write_text('BROKER_SERVICES=\nBROKER_DESTINATIONS=\n')
            previous = ('tamagotchi,notification,message-broker', 'user-management,battle,tamagotchi,notification,message-broker',
                        'user-management,battle,map,monster-raid,tamagotchi,notification,message-broker',
                        'user-management,battle,guild,package-registry,map,monster-raid,tamagotchi,notification,message-broker')
            for value in [*previous, 'battle', 'user-management,battle', '']:
                original = 'SEED_PASSWORD=private-value\nBROKER_SERVICES=' + value + '\n'
                (root / '.env').write_text(original)
                with patch.object(lab, 'ROOT', root), contextlib.redirect_stdout(io.StringIO()):
                    lab.broker_defaults()
                    once = (root / '.env').read_text()
                    lab.broker_defaults()
                self.assertEqual((root / '.env').read_text(), once)
                self.assertIn('SEED_PASSWORD=private-value', once)
                if value in previous:
                    self.assertEqual(once, 'SEED_PASSWORD=private-value\nBROKER_SERVICES=\n')
                else:
                    self.assertEqual(once, original)
            for value, expected in (('user-management,battle,guild,package-registry,map,monster-raid,tamagotchi,notification', ''),
                                    ('monster-raid', 'monster-raid')):
                (root / '.env').write_text('BROKER_DESTINATIONS=' + value + '\n')
                with patch.object(lab, 'ROOT', root), contextlib.redirect_stdout(io.StringIO()):
                    lab.broker_defaults()
                self.assertEqual((root / '.env').read_text(), 'BROKER_DESTINATIONS=' + expected + '\n')


class Lab4CopyTests(unittest.TestCase):
    def test_roles_can_be_applied_again_and_the_superuser_is_left_alone(self):
        dump = '\n'.join(['CREATE ROLE postgres;', 'ALTER ROLE postgres WITH SUPERUSER;', 'CREATE ROLE users;',
                          "ALTER ROLE users WITH LOGIN PASSWORD 'SCRAM-SHA-256$x';", 'GRANT etl_reader TO users;'])
        sql = lab.tolerant_roles(dump)
        self.assertNotIn('ROLE postgres', sql)
        self.assertIn('DO $$ BEGIN CREATE ROLE users; EXCEPTION WHEN duplicate_object THEN NULL; END $$;', sql)
        self.assertIn("ALTER ROLE users WITH LOGIN PASSWORD 'SCRAM-SHA-256$x';", sql)
        self.assertIn('GRANT etl_reader TO users;', sql)

    def test_a_volume_still_in_use_is_never_copied(self):
        answers = {"SELECT to_regclass('public.lab5_copied_from_lab4') IS NOT NULL": 'f',
                   "SELECT count(*) FROM pg_database WHERE datname NOT IN ('postgres','template0','template1')": '0',
                   "SELECT to_regclass('public.lab5_copy_started') IS NOT NULL": 'f'}

        def fake_run(args, **kwargs):
            if args[:3] == ['docker', 'ps', '-q']:
                return subprocess.CompletedProcess(args, 0, stdout=b'abc123\n')
            return subprocess.CompletedProcess(args, 0, stdout=b'')

        with patch.object(lab, 'psql', side_effect=lambda sql, **kw: answers.get(sql)), \
                patch.object(lab, 'run', side_effect=fake_run) as run:
            with self.assertRaises(SystemExit) as stopped:
                lab.copy_lab4_database()
        self.assertIn('still in use by container abc123', str(stopped.exception))
        self.assertFalse(any(call.args[0][:3] == ['docker', 'run', '-d'] for call in run.call_args_list))
