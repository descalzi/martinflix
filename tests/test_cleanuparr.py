"""Cleanuparr: installed with Transmission, with an account, connections and rules set up for it."""
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'deploy/bootstrap'))
sys.path.insert(0, str(ROOT / 'deploy/controller'))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import backups  # noqa: E402
import configure  # noqa: E402
import install  # noqa: E402
import restore  # noqa: E402
import server  # noqa: E402
from test_audiobooks import PlanTests  # noqa: E402

KEYS = {'sonarr': 's-key', 'radarr': 'r-key'}


class CleanuparrPlanTests(unittest.TestCase):
    setUp = PlanTests.setUp
    plan = PlanTests.plan

    def test_it_comes_with_transmission_and_stays_off_the_vpn(self):
        self.assertFalse(self.plan(media_path=str(self.media), enable_prowlarr=True)['cleanuparr'])
        for network in ('direct', 'vpn'):
            with patch.object(Path, 'is_char_device', return_value=True):
                plan = self.plan(media_path=str(self.media), download_client='transmission', download_network=network,
                                 dashboard_bind='192.168.4.166')
            self.assertTrue(plan['cleanuparr'])
            self.assertEqual(plan['compose'][plan['compose'].index('cleanuparr') - 1], '--profile')
            services = json.loads((self.root / 'downloads.json').read_text())['services']
            self.assertEqual(services['cleanuparr'], {'ports': ['${MARTINFLIX_CLEANUPARR_BIND}:11011:11011']})
            self.assertEqual(services['dashboard']['environment']['MARTINFLIX_CLEANUPARR'], '1')
            self.assertIn('cleanuparr', plan['app_dirs'])
            self.assertIn(('cleanuparr', '127.0.0.1', 11011), plan['bindings'], 'no account yet, so it starts on loopback')

    def test_it_opens_on_the_lan_once_it_has_an_account(self):
        folder = self.state / 'cleanuparr'
        self.assertTrue(install.cleanuparr_needs_account(self.state, {'cleanuparr_account': True}))
        folder.mkdir(parents=True)
        for name in ('users.db', 'users.db-wal', 'cleanuparr.db'):
            (folder / name).write_text('data')
        self.assertTrue(install.cleanuparr_needs_account(self.state, {}))
        self.assertFalse(install.cleanuparr_needs_account(self.state, {'cleanuparr_account': True}))
        install.remove_cleanuparr_account(folder)
        self.assertEqual([path.name for path in folder.iterdir()], ['cleanuparr.db'], 'its settings stay')


class FakeCleanuparr:
    """Cleanuparr's API, holding what it is given."""

    def __init__(self, account=None):
        self.account, self.complete, self.calls = account, bool(account), []
        self.state = {
            'configuration/sonarr': {'instances': []}, 'configuration/radarr': {'instances': []},
            'configuration/download_client': {'clients': []}, 'queue-rules/stall': [],
            'configuration/general': {'ignoredDownloads': [], 'connectivityCheckUrls': [], 'httpTimeout': 100},
            'configuration/queue_cleaner': {'enabled': False, 'failedImport': {'maxStrikes': 0, 'forceImport': False}},
            'configuration/malware_blocker': {'enabled': False, 'lidarr': {'enabled': False}}}

    def request(self, route, payload=None, method=None):
        self.calls.append((method or ('POST' if payload is not None else 'GET'), route))
        if route == 'auth/status':
            return {'setupCompleted': self.complete}
        if route == 'auth/setup/account':
            if self.account:
                raise configure.AppApiHttpError('Cleanuparr', route, 409)
            self.account = payload['password']
        elif route == 'auth/setup/complete':
            self.complete = True
        elif route == 'auth/login':
            if payload['password'] != self.account:
                raise configure.AppApiHttpError('Cleanuparr', route, 401)
        elif payload is None:
            return json.loads(json.dumps(self.state[route]))
        elif route == 'queue-rules/stall':
            self.state[route].append(payload)
        elif method == 'PUT' and route in self.state:
            self.state[route] = payload
        else:
            base, _, last = route.rpartition('/')
            if method == 'PUT' and last == 'the-id':
                holder = self.state[base.removesuffix('/instances')]
                holder['instances' if base.endswith('instances') else 'clients'] = [payload]
            else:
                holder = self.state[route.removesuffix('/instances')]
                holder['instances' if route.endswith('instances') else 'clients'].append({**payload, 'id': 'the-id'})


class ConfigureTests(unittest.TestCase):
    def configure(self, api, **options):
        configure.configure_cleanuparr(api, options.pop('keys', KEYS), options.pop('password', 'shared'),
                                       **{'behind_vpn': True, 'seed': False, 'log': lambda *a, **k: None, **options})

    def test_it_gets_the_shared_account_once(self):
        api = FakeCleanuparr()
        self.assertTrue(configure.ensure_cleanuparr_account(api, 'shared'))
        self.assertEqual((api.account, api.complete), ('shared', True))
        api.calls.clear()
        self.assertTrue(configure.ensure_cleanuparr_account(api, 'shared'))
        self.assertEqual(api.calls, [('GET', 'auth/status'), ('POST', 'auth/login')])
        self.assertFalse(configure.ensure_cleanuparr_account(FakeCleanuparr('its own'), 'shared'))

    def test_an_account_left_half_made_is_finished(self):
        api = FakeCleanuparr('shared')
        api.complete = False
        self.assertTrue(configure.ensure_cleanuparr_account(api, 'shared'))
        self.assertTrue(api.complete)

    def test_the_first_run_connects_it_and_turns_on_only_the_careful_rules(self):
        api = FakeCleanuparr()
        self.configure(api, seed=True)
        [sonarr] = api.state['configuration/sonarr']['instances']
        self.assertEqual((sonarr['url'], sonarr['apiKey'], sonarr['version']), ('http://sonarr:8989', 's-key', 4))
        [client] = api.state['configuration/download_client']['clients']
        self.assertEqual((client['host'], client['urlBase'], client['password']), ('http://gluetun:9091', 'transmission', 'shared'))
        general = api.state['configuration/general']
        self.assertEqual(general['ignoredDownloads'], ['listenarr'])
        self.assertEqual((general['connectivityCheckEnabled'], general['connectivityCheckUrls']), (True, ['http://gluetun:9999/']))
        self.assertEqual(general['httpTimeout'], 100, 'the rest is kept')
        failed = api.state['configuration/queue_cleaner']['failedImport']
        self.assertEqual((failed['patternMode'], failed['ignorePrivate'], failed['forceImport']), ('Include', True, False))
        self.assertFalse([text for text in failed['patterns'] if text.casefold() in 'Not an upgrade for existing Not enough free space'.casefold()])
        malware = api.state['configuration/malware_blocker']
        self.assertTrue(malware['sonarr']['enabled'] and malware['radarr']['enabled'])
        self.assertFalse(malware['lidarr']['enabled'])
        self.assertNotIn('configuration/download_cleaner', [route for _, route in api.calls])

    def test_later_runs_keep_your_choices_and_follow_the_keys_route_and_password(self):
        api = FakeCleanuparr()
        self.configure(api, seed=True)
        api.state['queue-rules/stall'].clear()
        api.state['configuration/queue_cleaner']['enabled'] = False
        self.configure(api, keys={'sonarr': 'new', 'radarr': 'r-key'}, password='changed', behind_vpn=False)
        self.assertEqual(api.state['configuration/sonarr']['instances'][0]['apiKey'], 'new')
        client = api.state['configuration/download_client']['clients'][0]
        self.assertEqual((client['host'], client['password']), ('http://transmission:9091', 'changed'))
        self.assertEqual(api.state['configuration/general']['connectivityCheckUrls'], [configure.CLEANUPARR_BLOCKLIST])
        self.assertEqual((api.state['queue-rules/stall'], api.state['configuration/queue_cleaner']['enabled']), ([], False))
        api.state['configuration/radarr']['instances'].clear()
        self.configure(api)
        self.assertEqual(api.state['configuration/radarr']['instances'], [], 'removed in Cleanuparr, so not added again')


class BackupTests(unittest.TestCase):
    def test_it_is_backed_up_while_paused_and_restored_without_newer_write_ahead_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'state/cleanuparr'
            (folder / 'logs').mkdir(parents=True)
            for name in ('cleanuparr.db', 'cleanuparr.db-wal', 'events.db', 'users.db', 'jwt-key.bin', 'logs/today.log'):
                (folder / name).write_text('then')
            calls = []

            def compose(*args, timeout=600):
                calls.append(args)
                return SimpleNamespace(returncode=0, stdout='', stderr='')
            stack = SimpleNamespace(compose=compose, controllable=lambda: {'cleanuparr': {}}, config=lambda: {
                'stateDir': str(root / 'state'), 'backupDir': str(root / 'backups'), 'host': 'test'})
            taker = backups.Backups(stack, clock=lambda: 0, sleep=lambda _: None)
            self.assertEqual(taker.run('manual')['errors'], [])
            self.assertEqual(calls, [('pause', 'cleanuparr'), ('unpause', 'cleanuparr')])
            backup = taker.root() / os.listdir(taker.root())[0]
            with tarfile.open(backup / 'cleanuparr.tar.gz') as archive:
                self.assertEqual(sorted(archive.getnames()),
                                 ['cleanuparr.db', 'cleanuparr.db-wal', 'events.db', 'jwt-key.bin', 'users.db'])
            for name in ('cleanuparr.db', 'users.db', 'users.db-wal'):
                (folder / name).write_text('now')
            restore.Restorer(root / 'state', root / 'aside', log=lambda *_: None).restore(restore.Backup(backup))
            self.assertEqual(((folder / 'cleanuparr.db').read_text(), (folder / 'cleanuparr.db-wal').read_text(),
                              (folder / 'users.db').read_text()), ('then', 'then', 'then'))
            self.assertFalse((folder / 'users.db-wal').exists())


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.app = app = {'password': 'old password', 'client': None}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, status, body=None):
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_GET(self):
                self.answer(200, {'clients': [{'id': 'c1', 'name': 'MartinFlix Transmission', 'host': 'http://gluetun:9091',
                                               'password': '••••••••'}]})

            def do_PUT(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if self.headers.get('X-Api-Key') != 'c-key':
                    return self.answer(401)
                if self.path == '/api/account/password':
                    if body['currentPassword'] != app['password']:
                        return self.answer(400)
                    app['password'] = body['newPassword']
                else:
                    app['client'] = (self.path, body['host'], body['password'])
                self.answer(200, {})

        web = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / 'transmission_password'
        self.file.write_text('old password')
        real_open = server.arr_open
        for patcher in (patch.dict('os.environ', {'MARTINFLIX_CLEANUPARR': '1', 'MARTINFLIX_CLEANUPARR_KEY': 'c-key',
                                                  'MARTINFLIX_TRANSMISSION_PASSWORD_FILE': str(self.file)}, clear=True),
                        patch.object(server, 'CLEANUPARR_ADDRESS', f'http://127.0.0.1:{web.server_address[1]}'),
                        patch.object(server, 'synced_apps', return_value=['cleanuparr', 'transmission']),
                        patch.object(server, 'arr_connection', return_value=('http://app', 'k')),
                        patch.object(server, 'arr_open', side_effect=lambda connection, *a, **k: real_open(connection, *a, **k)
                                     if connection[0] != 'http://app' else MagicMock(
                                         __enter__=lambda self: io.BytesIO(b'[]'), __exit__=lambda *args: False))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_it_follows_the_dashboard_password_and_a_retry_finishes_the_job(self):
        with patch.object(server, 'controller_request', side_effect=server.ControllerError(502, 'busy')):
            with self.assertRaises(ValueError):
                server.sync_app_passwords('new password')
        self.assertEqual((self.app['password'], self.app['client']), ('new password', None))
        with patch.object(server, 'controller_request'):
            server.sync_app_passwords('new password')
        self.assertEqual(self.app['client'], ('/api/configuration/download_client/c1', 'http://gluetun:9091', 'new password'))

    def test_a_password_set_in_cleanuparr_is_explained_before_anything_changes(self):
        self.app['password'] = 'its own password'
        with self.assertRaisesRegex(server.SyncProblem, 'Cleanuparr has a password of its own'):
            server.sync_app_passwords('new password')
        self.assertEqual((self.app['password'], self.file.read_text()), ('its own password', 'old password'))

    def test_the_dashboard_knows_it(self):
        self.assertTrue((ROOT / 'web/assets' / f'{server.CATALOG["apps"]["cleanuparr"]["icon"]}.webp').is_file())


if __name__ == '__main__':
    unittest.main()
