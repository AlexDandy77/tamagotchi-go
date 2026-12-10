"""Ensure the deployment audit catches REST bypasses without exposing secrets."""
import json
import unittest
from check_lab2 import audit
from lab import SERVICES


def compliant():
    services = {name: {'image': 'owner/' + name + ':5.0.0', 'pull_policy': 'always',
                      'environment': {'TASK_TIMEOUT_SECONDS': '5', 'MAX_CONCURRENT_TASKS': '64',
                                      'GATEWAY_ONLY': 'true', 'GATEWAY_CERT_FILE': '/run/tls/gateway.pem',
                                      'USER_MANAGEMENT_URL': 'https://gateway:8443/services/user-management'}}
                for name in (*SERVICES, 'gateway')}
    services['gateway']['environment'].update(UPSTREAMS_JSON=json.dumps({s: 'https://' + s + ':8443' for s in SERVICES}), READY_SERVICES=','.join(SERVICES), MAX_CONCURRENT_SERVICE_TASKS='64', SOCKET_TICKETS_ENABLED='true')
    for name in ('monster-raid', 'guild'):
        services[name]['environment']['SOCKET_TICKETS_ENABLED'] = 'true'
    return {'services': services}


class DeploymentTests(unittest.TestCase):
    def test_complete_configuration_and_direct_socket_port(self):
        config = compliant()
        config['services']['guild']['ports'] = [{'target': 8080}]
        self.assertEqual(audit(config), [])

    def test_detects_direct_calls_compatibility_and_stale_images(self):
        config = compliant()
        service = config['services']['battle']
        service['image'] = 'owner/battle:latest'
        service['ports'] = [{'target': 8080}]
        service['environment']['REGISTRY_URL'] = 'http://package-registry:8080/private-secret'
        service['environment']['GATEWAY_ALLOW_DIRECT'] = 'true'
        failures = '\n'.join(audit(config))
        for text in ('image is not pinned', 'direct REST port', 'bypasses Gateway', 'compatibility'):
            self.assertIn(text, failures)
        self.assertNotIn('private-secret', failures)

    def test_image_must_be_pinned_but_an_env_override_is_allowed(self):
        config = compliant()
        config['services']['battle']['image'] = 'registry:5000/me/battle:5.0.4'
        self.assertEqual(audit(config), [])
        for image in ('owner/battle', 'owner/battle:latest', 'owner/battle:5.0', 'owner/battle:5.0.3-rc1', 'owner/battle:5.0.3@sha256:abc'):
            config['services']['battle']['image'] = image
            self.assertEqual(audit(config), ['battle: image is not pinned to a MAJOR.MINOR.PATCH tag'], image)
        config['services']['gateway']['image'] = 'owner/gateway:latest'
        self.assertIn('gateway: image is not pinned to a MAJOR.MINOR.PATCH tag', audit(config))

    def test_detects_missing_service_limits_and_upstream(self):
        config = compliant()
        del config['services']['notification']
        env = config['services']['guild']['environment']
        env.pop('TASK_TIMEOUT_SECONDS')
        env.pop('GATEWAY_CERT_FILE')
        env['GATEWAY_ONLY'] = 'false'
        config['services']['gateway']['environment']['UPSTREAMS_JSON'] = '{}'
        failures = '\n'.join(audit(config))
        for text in ('missing from Compose', 'TASK_TIMEOUT_SECONDS', 'Gateway verification', 'Gateway-only', 'missing Gateway'):
            self.assertIn(text, failures)

    def test_rejects_legacy_url_settings_even_when_they_use_gateway(self):
        config = compliant()
        config['services']['monster-raid']['environment']['REGISTRY_INTERNAL_URL'] = 'https://gateway:8443/services/package-registry'
        config['services']['gateway']['environment']['JWKS_URL'] = 'https://user-management:8443/.well-known/jwks.json'
        failures = '\n'.join(audit(config))
        self.assertIn('monster-raid: REGISTRY_INTERNAL_URL must use a single', failures)
        self.assertIn('gateway: JWKS_URL must use a single', failures)

    def test_socket_destinations_require_tickets_exactly_when_the_gateway_issues_them(self):
        for name in ('monster-raid', 'guild'):
            with self.subTest(name):
                message = f'{name}: SOCKET_TICKETS_ENABLED must match the Gateway, which issues the tickets'
                config = compliant()
                del config['services'][name]['environment']['SOCKET_TICKETS_ENABLED']
                self.assertIn(message, audit(config))
                # Without the setting the Gateway still issues tickets.
                del config['services']['gateway']['environment']['SOCKET_TICKETS_ENABLED']
                self.assertIn(message, audit(config))

                config = compliant()
                config['services']['gateway']['environment']['SOCKET_TICKETS_ENABLED'] = 'false'
                self.assertIn(message, audit(config))
                for socket_service in ('monster-raid', 'guild'):
                    config['services'][socket_service]['environment']['SOCKET_TICKETS_ENABLED'] = 'false'
                self.assertEqual(audit(config), [])

    def test_requires_gateway_service_budget(self):
        config = compliant()
        del config['services']['gateway']['environment']['MAX_CONCURRENT_SERVICE_TASKS']
        self.assertIn('gateway: service task budget is not configured', audit(config))

    def test_only_the_service_discovery_control_plane_may_skip_the_gateway(self):
        config = compliant()
        config['services']['map']['environment']['SERVICE_DISCOVERY_URL'] = 'https://service-discovery:8443'
        self.assertEqual(audit(config), [])
        config['services']['map']['environment']['SERVICE_DISCOVERY_URL'] = 'https://service-discovery:9443'
        config['services']['battle']['environment']['GUILD_URL'] = 'https://service-discovery:8443'
        failures = audit(config)
        self.assertIn('map: SERVICE_DISCOVERY_URL bypasses Gateway', failures)
        self.assertIn('battle: GUILD_URL bypasses Gateway', failures)
