"""Ask image registries what each tag points at now, without downloading any image.

The controller has no internet access, so it runs this in a short-lived container of the MartinFlix image on
Docker's ordinary network. Two uses:

  registry.py IMAGE...
      prints {"IMAGE": "sha256:..." or null, ...}: the digest each tag points at, from a HEAD request for its manifest,
      which registries don't count as a download.
  registry.py --details IMAGE=VERSION...
      for tags that moved, prints {"IMAGE": {"version": ..., "releases": [...], "more": ..., "link": ...}}: the app
      version in the new image's labels (its small config file, not its layers), and, when that differs from VERSION,
      the app's release notes after VERSION up to the new one, from GitHub or, for Plex, plex.tv.
"""
import json
import platform
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# A multi-platform index first, then a single manifest, in Docker's and OCI's formats.
ACCEPT = ', '.join((
    'application/vnd.oci.image.index.v1+json', 'application/vnd.docker.distribution.manifest.list.v2+json',
    'application/vnd.docker.distribution.manifest.v2+json', 'application/vnd.oci.image.manifest.v1+json'))
DOCKER_HUB = 'registry-1.docker.io'
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')
TIMEOUT = 20
GITHUB_API = 'https://api.github.com'
PLEX_DOWNLOADS = 'https://plex.tv/api/downloads/5.json'
PLEX_NOTES = 'https://forums.plex.tv/t/plex-media-server/30447'
# Where each app's release notes are, by image repository. LinuxServer images package the upstream app.
UPSTREAM = {
    'linuxserver/sonarr': 'Sonarr/Sonarr', 'linuxserver/radarr': 'Radarr/Radarr',
    'linuxserver/prowlarr': 'Prowlarr/Prowlarr', 'linuxserver/bazarr': 'morpheus65535/bazarr',
    'linuxserver/transmission': 'transmission/transmission', 'flaresolverr/flaresolverr': 'FlareSolverr/FlareSolverr',
    'advplyr/audiobookshelf': 'advplyr/audiobookshelf', 'listenarrs/listenarr': 'Listenarrs/Listenarr',
    'linuxserver/jackett': 'Jackett/Jackett', 'cleanuparr/cleanuparr': 'Cleanuparr/Cleanuparr',
}
PLEX = frozenset({'linuxserver/plex', 'plexinc/pms-docker'})
# Sonarr, Radarr and Prowlarr publish every build, nightlies included, with its changes on their own update service,
# which the apps use themselves. GitHub only has some of those builds, most marked pre-release.
SERVARR = {'linuxserver/sonarr': ('https://services.sonarr.tv/v1/update', 'main'),
           'linuxserver/radarr': ('https://radarr.servarr.com/v1/update', 'master'),
           'linuxserver/prowlarr': ('https://prowlarr.servarr.com/v1/update', 'master')}
SERVARR_QUERY = '?os=linux&runtime=netcore&arch=x64'
TEST_BRANCHES = ('develop', 'nightly')
MAX_RELEASES = 5
MAX_LINES = 30
ARCHITECTURES = {'x86_64': 'amd64', 'amd64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}


def app_version(raw):
    """The app's own version from an image's version label, or None.

    LinuxServer adds its build number (4.0.14.2939-ls283), Alpine packages a revision (4.0.6-r4) and Plex a commit
    (1.41.3.9314-a0bfb8370). None of those change the app, so they are dropped: a weekly rebuild of the same app
    version is not an update worth showing.
    """
    if not isinstance(raw, str):
        return None
    version = raw.strip()
    version = re.sub(r'^Linuxserver\.io version:-\s*(\S+).*$', r'\1', version)
    version = re.sub(r'-ls\d+$', '', version)
    version = re.sub(r'-r\d+$', '', version)
    version = re.sub(r'-[0-9a-f]{7,40}$', '', version)
    version = version.removeprefix('v')
    return version if re.fullmatch(r'\d+(\.\d+)+([-+.][0-9A-Za-z.-]+)?', version) else None


def version_of(labels):
    """The app version an image's labels give, or None."""
    labels = labels or {}
    for key in ('org.opencontainers.image.version', 'build_version', 'version'):
        if found := app_version(labels.get(key)):
            return found
    return None


def version_key(version):
    return tuple(int(part) for part in re.findall(r'\d+', version or ''))


def parse(reference):
    """registry host, repository and tag from an image reference such as lscr.io/linuxserver/sonarr:latest."""
    name, _, digest = reference.partition('@')
    if digest:
        return None
    first, _, rest = name.partition('/')
    if rest and ('.' in first or ':' in first or first == 'localhost'):
        host, path = first, rest
    else:
        host, path = DOCKER_HUB, name
    path, _, tag = path.rpartition(':') if ':' in path.rsplit('/', 1)[-1] else (path, '', 'latest')
    if host in ('docker.io', 'index.docker.io'):
        host = DOCKER_HUB
    if host == DOCKER_HUB and '/' not in path:
        path = f'library/{path}'
    return host, path, tag or 'latest'


def bearer_token(challenge, repository, opener):
    """An anonymous pull token, from the service named in the registry's WWW-Authenticate challenge."""
    fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge or ''))
    realm = fields.get('realm', '')
    if not realm.startswith('https://'):
        return None
    query = {'scope': fields.get('scope') or f'repository:{repository}:pull'}
    if fields.get('service'):
        query['service'] = fields['service']
    with opener.open(realm + '?' + urllib.parse.urlencode(query), timeout=TIMEOUT) as response:
        body = json.loads(response.read(65536))
    return body.get('token') or body.get('access_token')


class RegistryRedirects(urllib.request.HTTPRedirectHandler):
    """Keeps the registry token for registry requests only.

    lscr.io sends every request on to ghcr.io, which needs the token, but registries serve config files from a CDN
    (a signed address outside /v2/) that must not get it.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and not urllib.parse.urlsplit(newurl).path.startswith('/v2/'):
            new.remove_header('Authorization')
        return new


def default_opener():
    return urllib.request.build_opener(RegistryRedirects)


class Registry:
    """Requests to one registry repository, with the anonymous pull token it asks for."""

    def __init__(self, host, repository, opener):
        self.host, self.repository, self.opener = host, repository, opener
        self.token = None

    def open(self, path, accept=ACCEPT, method='GET'):
        url = f'https://{self.host}/v2/{self.repository}/{path}'
        for attempt in range(2):
            headers = {'Accept': accept}
            if self.token:
                headers['Authorization'] = f'Bearer {self.token}'
            try:
                return self.opener.open(urllib.request.Request(url, headers=headers, method=method), timeout=TIMEOUT)
            except urllib.error.HTTPError as exc:
                challenge = exc.headers.get('WWW-Authenticate', '')
                exc.close()
                if exc.code != 401 or attempt or not challenge.lower().startswith('bearer'):
                    return None
                self.token = bearer_token(challenge, self.repository, self.opener)
                if not self.token:
                    return None
        return None

    def json(self, path, accept=ACCEPT):
        response = self.open(path, accept)
        if response is None:
            return None
        with response:
            return json.loads(response.read(4 * 1024 * 1024))


def remote_digest(reference, opener=None):
    """The digest the tag points at in its registry now, or None if it can't be read."""
    parsed = parse(reference)
    if not parsed:
        return None
    host, repository, tag = parsed
    response = Registry(host, repository, opener or default_opener()).open(f'manifests/{urllib.parse.quote(tag)}', method='HEAD')
    if response is None:
        return None
    with response:
        digest = response.headers.get('Docker-Content-Digest', '')
    return digest if DIGEST.fullmatch(digest) else None


def remote_labels(reference, opener=None, machine=None):
    """The labels of the image the tag points at now, for this computer's architecture: two small JSON files."""
    parsed = parse(reference)
    if not parsed:
        return None
    host, repository, tag = parsed
    registry = Registry(host, repository, opener or default_opener())
    manifest = registry.json(f'manifests/{urllib.parse.quote(tag)}')
    if manifest and 'manifests' in manifest:
        architecture = ARCHITECTURES.get(machine or platform.machine(), 'amd64')
        entries = [entry for entry in manifest['manifests'] if (entry.get('platform') or {}).get('architecture') not in (None, 'unknown')]
        chosen = next((entry for entry in entries if entry['platform'].get('architecture') == architecture
                       and entry['platform'].get('os', 'linux') == 'linux'), entries[0] if entries else None)
        manifest = registry.json(f'manifests/{chosen["digest"]}') if chosen else None
    config = (manifest or {}).get('config', {}).get('digest')
    if not config or not DIGEST.fullmatch(config):
        return None
    blob = registry.json(f'blobs/{config}', accept='application/json, */*')
    return ((blob or {}).get('config') or {}).get('Labels') or {}


def note_lines(body):
    """Release notes as short plain lines: Markdown, links, commit hashes and contributor lists taken out."""
    lines = []
    fenced = False
    for raw in (body or '').replace('\r', '').splitlines():
        text = raw.strip()
        if text.startswith('```'):
            fenced = not fenced
            continue
        if fenced or not text or text.startswith(('<!--', '|', '---')):
            continue
        heading = text.startswith('#') or bool(re.fullmatch(r'\*\*[^*]+\*\*:?', text))
        text = re.sub(r'^#+\s*|^[-*+]\s+|^\d+\.\s+', '', text)
        text = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', text)
        text = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', text)
        text = re.sub(r'<[^>]+>', '', text)
        text = re.sub(r'(\*\*|__|`)', '', text)
        text = re.sub(r'^[0-9a-f]{7,40}\s+', '', text).strip()
        if not text or text.lower().startswith(('full changelog', 'new contributors')) or 'made their first contribution' in text:
            continue
        if len(lines) == MAX_LINES:
            lines.append({'text': 'And more: see the full notes.', 'more': True})
            break
        lines.append({'text': text[:300], 'heading': True} if heading else {'text': text[:300]})
    return lines


def github_json(path, opener):
    request = urllib.request.Request(GITHUB_API + path, headers={
        'Accept': 'application/vnd.github+json', 'User-Agent': 'MartinFlix controller'})
    with opener.open(request, timeout=TIMEOUT) as response:
        return json.loads(response.read(8 * 1024 * 1024))


def github_releases(repository, have, latest, opener, prereleases=False):
    """Releases after `have` up to `latest`, newest first. Without `have`, only `latest` (or the newest release).
    Pre-releases count only for an image that follows a test branch, such as develop."""
    found = []
    for release in github_json(f'/repos/{repository}/releases?per_page=30', opener):
        if release.get('draft') or (release.get('prerelease') and not prereleases):
            continue
        version = app_version(release.get('tag_name'))
        if not version:
            continue
        key = version_key(version)
        if latest and key > version_key(latest):
            continue
        if have and key <= version_key(have):
            continue
        found.append({'version': version, 'date': release.get('published_at'), 'url': release.get('html_url'),
                      'notes': note_lines(release.get('body'))})
    found.sort(key=lambda item: version_key(item['version']), reverse=True)
    if not have:
        found = found[:1]
    return found


def image_branch(tag):
    """The test branch an image tag follows, such as develop for develop-5.17.0.9608-ls150, or None for releases."""
    first = (tag or '').lower().split('-')[0]
    return first if first in TEST_BRANCHES else None


def in_range(items, have, latest):
    """Items after `have` up to `latest`, newest first; without `have`, only the newest. Builds without notes are left
    out when others have some, and counted."""
    chosen = sorted((item for item in items if (not latest or version_key(item['version']) <= version_key(latest))
                     and (not have or version_key(item['version']) > version_key(have))),
                    key=lambda item: version_key(item['version']), reverse=True)
    if not have:
        chosen = chosen[:1]
    noted = [item for item in chosen if item['notes']]
    return (noted, len(chosen) - len(noted)) if noted else (chosen[:1], max(0, len(chosen) - 1))


def servarr_releases(service, branch, have, latest, opener):
    """Builds on the app's own update branch after `have` up to `latest`, with what each adds and fixes."""
    request = urllib.request.Request(f'{service}/{branch}/changes{SERVARR_QUERY}', headers={
        'Accept': 'application/json', 'User-Agent': 'MartinFlix controller'})
    with opener.open(request, timeout=TIMEOUT) as response:
        entries = json.loads(response.read(4 * 1024 * 1024))
    items = []
    for entry in entries:
        version = app_version(entry.get('version'))
        if not version:
            continue
        changes = entry.get('changes') or {}
        text = []
        for title, field in (('New', 'new'), ('Fixed', 'fixed')):
            listed = [str(line) for line in changes.get(field) or [] if str(line).strip()]
            if listed:
                text.append(f'# {title}')
                text.extend(f'- {line}' for line in listed)
        released = entry.get('releaseDate')
        items.append({'version': version, 'url': None, 'notes': note_lines('\n'.join(text)),
                      'date': released + 'Z' if isinstance(released, str) and re.fullmatch(r'[\d\-T:.]+', released) else released})
    return in_range(items, have, latest)


def plex_release(latest, opener):
    """The newest public Plex Media Server for Linux and what it adds and fixes, if that is the version on offer."""
    request = urllib.request.Request(PLEX_DOWNLOADS, headers={'Accept': 'application/json', 'User-Agent': 'MartinFlix controller'})
    with opener.open(request, timeout=TIMEOUT) as response:
        linux = (json.loads(response.read(2 * 1024 * 1024)).get('computer') or {}).get('Linux') or {}
    version = app_version(linux.get('version'))
    if not version or (latest and version != latest):
        return []
    notes = []
    for title, field in (('New', 'items_added'), ('Fixed', 'items_fixed')):
        items = [line.strip() for line in (linux.get(field) or '').splitlines() if line.strip()]
        if items:
            notes.append({'text': title, 'heading': True})
            notes.extend({'text': item[:300]} for item in items)
    if len(notes) > MAX_LINES:
        notes = notes[:MAX_LINES] + [{'text': 'And more: see the full notes.', 'more': True}]
    date = linux.get('release_date')
    published = (datetime.fromtimestamp(date, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                 if isinstance(date, int) and not isinstance(date, bool) else None)
    return [{'version': version, 'date': published, 'url': PLEX_NOTES, 'notes': notes}]


def details(reference, have, opener=None):
    """What a moved tag now holds: its app version and, if that is new, the release notes since `have`."""
    opener = opener or default_opener()
    parsed = parse(reference)
    if not parsed:
        return None
    repository = parsed[1]
    try:
        latest = version_of(remote_labels(reference, opener))
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        latest = None
    result = {'version': latest, 'releases': [], 'more': 0, 'unnoted': 0, 'link': None}
    if latest and have and latest == have:
        return result
    branch = image_branch(parsed[2])
    try:
        if repository in PLEX:
            result['releases'] = plex_release(latest, opener)
            result['link'] = PLEX_NOTES
        elif repository in UPSTREAM or repository in SERVARR:
            github = UPSTREAM.get(repository)
            # Nightly builds aren't on GitHub, so there is no page of notes to send anyone to.
            result['link'] = f'https://github.com/{github}/releases' if github and branch != 'nightly' else None
            releases, unnoted = [], 0
            if repository in SERVARR:
                service, default = SERVARR[repository]
                try:
                    releases, unnoted = servarr_releases(service, branch or default, have, latest, opener)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    releases = []
                if result['link']:
                    for release in releases:
                        release['url'] = f'https://github.com/{github}/releases/tag/v{release["version"]}'
            if not releases and github:
                releases = github_releases(github, have, latest, opener, prereleases=bool(branch))
                unnoted = 0
            result['releases'], result['more'] = releases[:MAX_RELEASES], max(0, len(releases) - MAX_RELEASES)
            result['unnoted'] = unnoted
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    if not latest and result['releases']:
        # No version label on the image: its tag follows the app's newest release.
        result['version'] = result['releases'][0]['version']
    return result


def main(arguments):
    found = {}
    if arguments[:1] == ['--details']:
        for argument in arguments[1:]:
            reference, _, have = argument.partition('=')
            try:
                found[reference] = details(reference, app_version(have))
            except (OSError, ValueError):
                found[reference] = None
    else:
        for reference in arguments:
            try:
                found[reference] = remote_digest(reference)
            except (OSError, ValueError):
                found[reference] = None
    print(json.dumps(found))


if __name__ == '__main__':
    main(sys.argv[1:])
