"""The controller's daily check for newer app images, and how the dashboard shows it."""
import io
import json
import sys
import unittest
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'deploy/controller'))
sys.path.insert(0, str(ROOT))
import controller  # noqa: E402
import registry  # noqa: E402
import server  # noqa: E402

SONARR, PLEX, LISTENARR = 'lscr.io/linuxserver/sonarr:latest', 'plexinc/pms-docker:latest', 'ghcr.io/listenarrs/listenarr:canary-1.10.6'
D = {name: 'sha256:' + name * 64 for name in 'abcdef'}


class FakeStack(controller.Stack):
    def __init__(self, remote, running):
        self.remote, self.running = remote, running
        self.repo_digests = {'img-s1': [f'lscr.io/linuxserver/sonarr@{D["a"]}'], 'img-p1': [f'plexinc/pms-docker@{D["c"]}'],
                             'img-l1': [f'ghcr.io/listenarrs/listenarr@{D["e"]}'], 'img-built': []}
        self.labels = {'img-s1': {'org.opencontainers.image.version': '4.0.14.2939-ls283'}}
        # What --details answers for each moved tag; by default Sonarr has a new app version.
        self.details = {SONARR: {'version': '4.0.15.2941', 'link': 'https://github.com/Sonarr/Sonarr/releases', 'more': 0,
                                 'releases': [{'version': '4.0.15.2941', 'notes': [{'text': 'Fixed a thing'}]}]}}
        self.calls = []
        self.app_updates = None

    def config(self):
        return {'env': {'MARTINFLIX_IMAGE': 'ghcr.io/descalzi/martinflix:edge'}}

    def controllable(self):
        return {'sonarr': {'image': SONARR}, 'plex': {'image': PLEX}, 'listenarr': {'image': LISTENARR},
                'dashboard': {'image': 'ghcr.io/descalzi/martinflix:edge'}}

    def compose(self, *args, timeout=900):
        self.calls.append(('compose', *args))
        if args[0] == 'up':
            self.running[args[-1]] = 'img-new'
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    def run(self, args, timeout=900):
        self.calls.append(tuple(args))
        if args[0] == 'run':
            references = args[args.index('/app/deploy/controller/registry.py') + 1:]
            if references[:1] == ['--details']:
                if self.details is None:
                    return SimpleNamespace(returncode=1, stdout='', stderr='no network')
                asked = dict(item.partition('=')[::2] for item in references[1:])
                return SimpleNamespace(returncode=0, stdout=json.dumps({ref: self.details.get(ref) for ref in asked}), stderr='')
            return SimpleNamespace(returncode=0, stdout=json.dumps({ref: self.remote.get(ref) for ref in references}), stderr='')
        image = args[-1]
        return SimpleNamespace(returncode=0, stderr='', stdout=json.dumps(
            [{'RepoDigests': self.repo_digests.get(image, []), 'Config': {'Labels': self.labels.get(image)}}]))

    def containers(self):
        return {name: {'state': 'running', 'imageId': image, 'id': image} for name, image in self.running.items()}


class AppUpdateTests(unittest.TestCase):
    def stack(self, remote=None):
        stack = FakeStack(remote or {SONARR: D['b'], PLEX: D['c'], LISTENARR: D['e']},
                          {'sonarr': 'img-s1', 'plex': 'img-p1', 'listenarr': 'img-l1', 'dashboard': 'img-m'})
        stack.app_updates = controller.AppUpdates(stack, clock=lambda: 0)
        return stack

    def test_only_apps_whose_tag_moved_are_flagged_and_nothing_is_downloaded(self):
        stack = self.stack()
        stack.app_updates.check()
        self.assertFalse(any(call[:2] == ('compose', 'pull') or call[0] == 'pull' for call in stack.calls))
        run = next(call for call in stack.calls if call[0] == 'run')
        self.assertIn('--rm', run)
        self.assertEqual(run[run.index('--network') + 1], 'bridge', 'the controller itself has no internet')
        status = stack.status()['services']
        self.assertEqual({name: item['updateAvailable'] for name, item in status.items()},
                         {'sonarr': True, 'plex': False, 'listenarr': False, 'dashboard': False})

    def test_unknown_digests_flag_nothing(self):
        stack = self.stack({SONARR: None, PLEX: D['d']})
        stack.running['plex'] = 'img-built'
        stack.app_updates.check()
        self.assertEqual(stack.app_updates.available, {}, 'no answer, or an image built here, is left alone')

    def test_the_flag_goes_once_the_app_runs_another_image(self):
        stack = self.stack()
        stack.app_updates.check()
        stack.running['sonarr'] = 'img-recreated'
        self.assertFalse(stack.status()['services']['sonarr']['updateAvailable'], 'recreated by setup, say')
        stack.running['sonarr'] = 'img-s1'
        stack.update('sonarr')
        self.assertNotIn('sonarr', stack.app_updates.available)

    def test_nothing_is_checked_while_setup_runs(self):
        stack = self.stack()
        stack.app_updates.busy = lambda: True
        stack.app_updates.check()
        self.assertEqual(stack.calls, [])

    def test_the_dashboard_passes_the_flag_on(self):
        services = [{'name': 'sonarr', 'state': 'running'}]
        server.apply_control_status(services, {'sonarr': {'state': 'running', 'updateAvailable': True,
                                                          'updateFrom': '4.0.14.2939', 'updateTo': '4.0.15.2941'}})
        self.assertTrue(services[0]['control']['updateAvailable'])
        self.assertEqual((services[0]['control']['updateFrom'], services[0]['control']['updateTo']), ('4.0.14.2939', '4.0.15.2941'))

    def test_versions_from_and_to_and_the_notes_come_with_an_update(self):
        stack = self.stack()
        stack.app_updates.check()
        details = next(call for call in stack.calls if call[0] == 'run' and '--details' in call)
        self.assertEqual(details[details.index('--details') + 1:], (f'{SONARR}=4.0.14.2939',), 'only the tag that moved')
        sonarr = stack.status()['services']['sonarr']
        self.assertEqual((sonarr['updateFrom'], sonarr['updateTo']), ('4.0.14.2939', '4.0.15.2941'))
        notes = stack.app_updates.notes()
        self.assertEqual(list(notes), ['sonarr'])
        self.assertEqual(notes['sonarr']['releases'][0]['notes'], [{'text': 'Fixed a thing'}])
        self.assertNotIn('imageId', notes['sonarr'])
        stack.running['sonarr'] = 'img-s1'
        self.assertEqual(stack.update('sonarr')['version'], '4.0.15.2941')

    def test_a_rebuild_of_the_same_app_version_is_not_shown(self):
        stack = self.stack()
        stack.details[SONARR] = {'version': '4.0.14.2939', 'releases': []}
        stack.app_updates.check()
        self.assertEqual(stack.app_updates.available, {}, 'LinuxServer rebuilds each week without a new app')
        self.assertFalse(stack.status()['services']['sonarr']['updateAvailable'])

    def test_an_update_whose_versions_cannot_be_read_still_shows(self):
        stack = self.stack()
        stack.details = None
        stack.app_updates.check()
        sonarr = stack.status()['services']['sonarr']
        self.assertTrue(sonarr['updateAvailable'])
        self.assertEqual((sonarr['updateFrom'], sonarr['updateTo']), ('4.0.14.2939', None))
        stack.labels = {}
        stack.details = {SONARR: {'version': None, 'releases': []}}
        stack.app_updates.check()
        self.assertTrue(stack.status()['services']['sonarr']['updateAvailable'], 'no labels on either side')

    def test_the_update_message_names_the_new_version(self):
        message = server.control_message({'action': 'update', 'service': 'sonarr', 'updated': True, 'followed': [],
                                          'version': '4.0.15.2941'})
        self.assertIn('updated to 4.0.15.2941', message)

    def test_a_sign_in_lasts_a_month(self):
        self.assertEqual(server.SESSION_SECONDS, 30 * 24 * 3600)


class FakeResponse:
    def __init__(self, headers=None, body=b''):
        self.headers = Message()
        for key, value in (headers or {}).items():
            self.headers[key] = value
        self.body = body

    def read(self, limit=-1):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeOpener:
    """A registry that wants an anonymous token, like Docker Hub, GHCR and lscr.io."""

    def __init__(self):
        self.requests = []

    def open(self, request, timeout):
        url = request if isinstance(request, str) else request.full_url
        self.requests.append((getattr(request, 'method', 'GET'), url, dict(getattr(request, 'headers', {}))))
        if url.startswith('https://auth.example/token'):
            return FakeResponse(body=b'{"token": "anon"}')
        if request.headers.get('Authorization') != 'Bearer anon':
            headers = Message()
            headers['WWW-Authenticate'] = 'Bearer realm="https://auth.example/token",service="registry.example",scope="repository:linuxserver/sonarr:pull"'
            raise urllib.error.HTTPError(url, 401, 'Unauthorized', headers, io.BytesIO(b''))
        return FakeResponse({'Docker-Content-Digest': D['f']})


class JsonOpener:
    """Answers requests from a table of URL → JSON body, and records them."""

    def __init__(self, answers):
        self.answers, self.requests = answers, []

    def open(self, request, timeout):
        url = request if isinstance(request, str) else request.full_url
        self.requests.append((url, dict(getattr(request, 'headers', {}))))
        for prefix, body in self.answers.items():
            if url.startswith(prefix):
                return FakeResponse(body=json.dumps(body).encode())
        raise urllib.error.HTTPError(url, 404, 'Not Found', Message(), io.BytesIO(b''))


class VersionTests(unittest.TestCase):
    def test_app_versions_leave_out_what_only_the_packaging_changes(self):
        cases = {'4.0.14.2939-ls283': '4.0.14.2939', 'v1.5.1-ls290': '1.5.1', '4.0.6-r4-ls270': '4.0.6',
                 '1.41.3.9314-a0bfb8370-ls250': '1.41.3.9314', 'v2.17.5': '2.17.5', '3.3.21': '3.3.21',
                 'Linuxserver.io version:- 5.16.3.9541-ls250 Build-date:- 2024-12-01': '5.16.3.9541',
                 'latest': None, 'main': None, '': None, None: None}
        for raw, expected in cases.items():
            self.assertEqual(registry.app_version(raw), expected, raw)
        self.assertEqual(registry.version_of({'org.opencontainers.image.version': 'latest', 'build_version': 'Linuxserver.io version:- 1.2.3-ls1 Build-date:- x'}), '1.2.3')
        self.assertLess(registry.version_key('4.0.9.2244'), registry.version_key('4.0.14.2939'), 'compared as numbers')

    def test_release_notes_become_short_plain_lines(self):
        body = ('## Changes\r\n- abc1234def Fixed: **episode** search in [Sonarr](https://sonarr.tv)\n'
                '* New: `thing`\n<!-- hidden -->\n```\ncode\n```\n![img](x.png)\n'
                '**Full Changelog**: https://github.com/a/b/compare/v1...v2\n## New Contributors\n* @x made their first contribution\n')
        self.assertEqual(registry.note_lines(body), [{'text': 'Changes', 'heading': True},
                                                     {'text': 'Fixed: episode search in Sonarr'}, {'text': 'New: thing'}])
        long = registry.note_lines('\n'.join(f'- line {n}' for n in range(50)))
        self.assertEqual(len(long), registry.MAX_LINES + 1)
        self.assertTrue(long[-1]['more'])

    def test_releases_after_the_running_version_up_to_the_new_one(self):
        releases = [{'tag_name': tag, 'body': f'- {tag}', 'html_url': f'https://github.com/r/{tag}', 'published_at': '2026-12-01T00:00:00Z',
                     'prerelease': tag.endswith('beta'), 'draft': False}
                    for tag in ('v4.0.17.1', 'v4.0.16.1', 'v4.0.16.0-beta', 'v4.0.15.2', 'v4.0.14.2939', 'v4.0.13.1')]
        opener = JsonOpener({'https://api.github.com/repos/Sonarr/Sonarr/releases': releases})
        found = registry.github_releases('Sonarr/Sonarr', '4.0.14.2939', '4.0.16.1', opener)
        self.assertEqual([item['version'] for item in found], ['4.0.16.1', '4.0.15.2'], 'not the newer one or the beta')
        self.assertEqual(found[0]['notes'], [{'text': 'v4.0.16.1'}])
        self.assertEqual(opener.requests[0][1].get('User-agent'), 'MartinFlix controller')
        only = registry.github_releases('Sonarr/Sonarr', None, '4.0.16.1', opener)
        self.assertEqual([item['version'] for item in only], ['4.0.16.1'], 'without the running version, just the new one')

    def test_labels_come_from_this_architectures_config_not_the_layers(self):
        index = {'manifests': [{'digest': D['b'], 'platform': {'architecture': 'unknown', 'os': 'unknown'}},
                               {'digest': D['c'], 'platform': {'architecture': 'amd64', 'os': 'linux'}},
                               {'digest': D['d'], 'platform': {'architecture': 'arm64', 'os': 'linux'}}]}
        base = 'https://lscr.io/v2/linuxserver/sonarr/'
        opener = JsonOpener({base + 'manifests/latest': index, base + f'manifests/{D["d"]}': {'config': {'digest': D['e']}},
                             base + f'blobs/{D["e"]}': {'config': {'Labels': {'org.opencontainers.image.version': '4.0.15.2941-ls284'}}}})
        labels = registry.remote_labels('lscr.io/linuxserver/sonarr:latest', opener, machine='aarch64')
        self.assertEqual(registry.version_of(labels), '4.0.15.2941')
        self.assertFalse(any('/blobs/' in url and url.endswith(D['a']) for url, _ in opener.requests))
        self.assertEqual(len(opener.requests), 3, 'an index, a manifest and a config file: no layers')

    def test_the_token_goes_to_registries_but_not_to_their_download_cdn(self):
        handler = registry.RegistryRedirects()
        request = urllib.request.Request('https://lscr.io/v2/linuxserver/sonarr/blobs/' + D['a'], headers={'Authorization': 'Bearer anon'})
        to_ghcr = handler.redirect_request(request, None, 307, 'Temporary Redirect', {}, 'https://ghcr.io/v2/linuxserver/sonarr/blobs/' + D['a'])
        self.assertEqual(to_ghcr.get_header('Authorization'), 'Bearer anon')
        to_cdn = handler.redirect_request(request, None, 307, 'Temporary Redirect', {}, 'https://pkg-containers.githubusercontent.com/ghcr1/blobs/sha256:x?sig=1')
        self.assertIsNone(to_cdn.get_header('Authorization'))

    def test_details_skip_the_notes_for_a_rebuild(self):
        base = 'https://lscr.io/v2/linuxserver/sonarr/'
        opener = JsonOpener({base + 'manifests/latest': {'config': {'digest': D['e']}},
                             base + f'blobs/{D["e"]}': {'config': {'Labels': {'org.opencontainers.image.version': '4.0.14.2939-ls284'}}}})
        found = registry.details('lscr.io/linuxserver/sonarr:latest', '4.0.14.2939', opener)
        self.assertEqual(found['version'], '4.0.14.2939')
        self.assertFalse(any('api.github.com' in url for url, _ in opener.requests))

    def test_test_branches_are_read_from_the_image_tag(self):
        self.assertEqual(registry.image_branch('nightly'), 'nightly')
        self.assertEqual(registry.image_branch('develop-5.17.0.9608-ls150'), 'develop')
        for tag in ('latest', '4.0.14.2939-ls283', '', None):
            self.assertIsNone(registry.image_branch(tag))

    def test_a_nightly_radarr_reads_the_apps_own_update_feed(self):
        feed = [{'version': '7.1.2.11038', 'releaseDate': '2026-12-07T17:37:33.844662', 'branch': 'nightly', 'changes': None},
                {'version': '7.1.1.11037', 'releaseDate': '2026-12-07T16:41:08', 'branch': 'nightly', 'changes': {'new': [], 'fixed': []}},
                {'version': '7.1.1.11035', 'releaseDate': '2026-12-07T14:14:43', 'branch': 'nightly',
                 'changes': {'new': ['Support for parsing H.266'], 'fixed': ['Keep **Set-Cookie** headers separate']}},
                {'version': '7.1.1.11003', 'releaseDate': '2026-12-02T18:46:45', 'branch': 'nightly', 'changes': {}}]
        base = 'https://lscr.io/v2/linuxserver/radarr/'
        opener = JsonOpener({base + 'manifests/nightly': {'config': {'digest': D['e']}},
                             base + f'blobs/{D["e"]}': {'config': {'Labels': {'org.opencontainers.image.version': '7.1.2.11038-ls40'}}},
                             'https://radarr.servarr.com/v1/update/nightly/changes': feed})
        found = registry.details('lscr.io/linuxserver/radarr:nightly', '7.1.1.11003', opener)
        self.assertEqual(found['version'], '7.1.2.11038')
        self.assertEqual([item['version'] for item in found['releases']], ['7.1.1.11035'], 'the builds with notes')
        self.assertEqual(found['unnoted'], 2)
        self.assertEqual(found['releases'][0]['notes'], [{'text': 'New', 'heading': True}, {'text': 'Support for parsing H.266'},
                                                         {'text': 'Fixed', 'heading': True}, {'text': 'Keep Set-Cookie headers separate'}])
        self.assertEqual(found['releases'][0]['date'], '2026-12-07T14:14:43Z')
        self.assertIsNone(found['link'], 'nightlies have no GitHub page')
        self.assertFalse(any('api.github.com' in url for url, _ in opener.requests))

    def test_a_release_sonarr_reads_the_main_branch_and_links_each_release(self):
        feed = [{'version': '4.0.15.2941', 'releaseDate': '2026-12-01T00:00:00', 'changes': {'fixed': ['A fix']}}]
        base = 'https://lscr.io/v2/linuxserver/sonarr/'
        opener = JsonOpener({base + 'manifests/latest': {'config': {'digest': D['e']}},
                             base + f'blobs/{D["e"]}': {'config': {'Labels': {'org.opencontainers.image.version': '4.0.15.2941-ls290'}}},
                             'https://services.sonarr.tv/v1/update/main/changes': feed})
        found = registry.details('lscr.io/linuxserver/sonarr:latest', '4.0.14.2939', opener)
        self.assertEqual(found['releases'][0]['url'], 'https://github.com/Sonarr/Sonarr/releases/tag/v4.0.15.2941')
        self.assertEqual(found['link'], 'https://github.com/Sonarr/Sonarr/releases')

    def test_when_the_feed_fails_a_develop_image_falls_back_to_github_pre_releases(self):
        releases = [{'tag_name': 'v7.1.1.11035', 'body': '- H.266', 'prerelease': True, 'draft': False, 'html_url': 'u'}]
        base = 'https://lscr.io/v2/linuxserver/radarr/'
        opener = JsonOpener({base + 'manifests/develop': {'config': {'digest': D['e']}},
                             base + f'blobs/{D["e"]}': {'config': {'Labels': {'org.opencontainers.image.version': '7.1.1.11035-ls280'}}},
                             'https://api.github.com/repos/Radarr/Radarr/releases': releases})
        found = registry.details('lscr.io/linuxserver/radarr:develop', '7.1.1.11003', opener)
        self.assertEqual([item['version'] for item in found['releases']], ['7.1.1.11035'])

    def test_plex_notes_come_from_plex_tv_when_they_match(self):
        downloads = {'computer': {'Linux': {'version': '1.41.4.9463-630c9f557', 'release_date': 1733000000,
                                            'items_added': '(Music) Something new', 'items_fixed': 'A crash\nAnother crash'}}}
        opener = JsonOpener({registry.PLEX_DOWNLOADS: downloads})
        found = registry.plex_release('1.41.4.9463', opener)
        self.assertEqual(found[0]['notes'], [{'text': 'New', 'heading': True}, {'text': '(Music) Something new'},
                                             {'text': 'Fixed', 'heading': True}, {'text': 'A crash'}, {'text': 'Another crash'}])
        self.assertEqual(registry.plex_release('1.41.3.9314', opener), [], 'plex.tv is on a different version')


class RegistryTests(unittest.TestCase):
    def test_references_are_read_like_docker_does(self):
        self.assertEqual(registry.parse('lscr.io/linuxserver/sonarr:latest'), ('lscr.io', 'linuxserver/sonarr', 'latest'))
        self.assertEqual(registry.parse('plexinc/pms-docker'), ('registry-1.docker.io', 'plexinc/pms-docker', 'latest'))
        self.assertEqual(registry.parse('nginx:1.27'), ('registry-1.docker.io', 'library/nginx', '1.27'))
        self.assertEqual(registry.parse('localhost:5000/app:v1'), ('localhost:5000', 'app', 'v1'))
        self.assertIsNone(registry.parse(f'nginx@{D["a"]}'))

    def test_a_head_request_with_an_anonymous_token_gives_the_digest(self):
        opener = FakeOpener()
        self.assertEqual(registry.remote_digest('lscr.io/linuxserver/sonarr:latest', opener), D['f'])
        methods = [method for method, url, _ in opener.requests if '/v2/' in url]
        self.assertEqual(methods, ['HEAD', 'HEAD'], 'no manifest or layer is downloaded')
        self.assertIn('application/vnd.oci.image.index.v1+json', opener.requests[0][2]['Accept'])


if __name__ == '__main__':
    unittest.main()
