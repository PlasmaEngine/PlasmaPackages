import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from unittest.mock import patch

import render_launcher_catalogue as catalogue

REGISTRY = 'https://registry.example'
PAGES = 'https://pages.example/PlasmaPackages'

ICON = b'\x89PNG engine icon'
SMALL = b'\xff\xd8 sample icon'
ICON_SHA = hashlib.sha256(ICON).hexdigest()
SMALL_SHA = hashlib.sha256(SMALL).hexdigest()


def fake_export():
    return {
        'engines': [
            {'version': '0.13.0', 'channel': 'stable', 'download': 'https://dl.example/e-0.13.0.zip',
             'sha256': 'AB' * 32, 'bytes': '1024', 'notes': 'New', 'icon': {'sha256': ICON_SHA, 'mime': 'image/png'}},
            {'version': '0.12.2', 'channel': 'stable', 'download': 'https://dl.example/e-0.12.2.zip',
             'sha256': '', 'bytes': 0, 'notes': '', 'icon': None},
        ],
        'launcher': [
            {'version': '1.3.0', 'channel': 'stable', 'download': 'https://dl.example/l-1.3.0.exe',
             'sha256': 'cd' * 32, 'bytes': 2048, 'notes': '', 'publication': '2026-11-30', 'critical': False},
        ],
        'samples': [
            {'name': 'BlockBreaker', 'description': 'Bricks', 'tags': ['Gameplay'], 'difficulty': 'Beginner',
             'featured': True, 'new': True, 'url': '', 'projectFolder': 'BlockBreaker', 'learn': ['Collisions'],
             'variants': [{'language': 'cpp', 'repoUrl': 'https://git.example/bb-cpp.git'}],
             'preview': {'caption': 'Hit', 'code': {'cpp': 'void Hit();'}, 'graph': []},
             'iconSmall': {'sha256': SMALL_SHA, 'mime': 'image/jpeg'},
             'featuredIcon': {'sha256': ICON_SHA, 'mime': 'image/png'}},
        ],
    }


class FakeServer:
    """Stands in for urlopen: the Registry export, its media endpoint, and an empty Pages site."""

    def __init__(self, export, media):
        self.export = export
        self.media = media
        self.requests = []

    def __call__(self, req, timeout=None):
        url = req.full_url
        self.requests.append((url, dict(req.header_items())))
        if url == REGISTRY + '/api/v1/export/launcher':
            return Response(json.dumps(self.export).encode())
        if url.startswith(REGISTRY + '/api/v1/media/'):
            return Response(self.media[url.rsplit('/', 1)[-1]])
        raise urllib.error.HTTPError(url, 404, 'Not Found', {}, None)


class Response:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self):
        return self.data


class LauncherCatalogueTests(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp()
        self.cfg = {'registry_url': REGISTRY, 'pages_base': PAGES}

    def tearDown(self):
        shutil.rmtree(self.out)

    def run_render(self, server, **kwargs):
        with patch.object(catalogue.urllib.request, 'urlopen', side_effect=server), \
                redirect_stdout(io.StringIO()) as stdout:
            catalogue.render(self.out, self.cfg, 'read-token', **kwargs)
        return stdout.getvalue()

    def read(self, name):
        with io.open(os.path.join(self.out, name), encoding='utf-8') as fh:
            return fh.read()

    def test_renders_files_with_pages_image_urls_and_verified_media(self):
        server = FakeServer(fake_export(), {ICON_SHA: ICON, SMALL_SHA: SMALL})
        self.run_render(server)

        engines = json.loads(self.read('engines.json'))
        self.assertEqual(engines['schema'], 1)
        self.assertEqual([e['version'] for e in engines['engines']], ['0.13.0', '0.12.2'])
        self.assertEqual(engines['engines'][0]['icon'],
                         {'sha256': ICON_SHA, 'url': '%s/media/%s.png' % (PAGES, ICON_SHA)})
        self.assertEqual(engines['engines'][0]['sha256'], 'ab' * 32)
        self.assertEqual(engines['engines'][0]['bytes'], 1024)
        self.assertIsNone(engines['engines'][1]['icon'])
        self.assertEqual(engines['engines'][1]['sha256'], '')

        samples = json.loads(self.read('samples.json'))['samples']
        self.assertEqual(samples[0]['iconSmall']['url'], '%s/media/%s.jpg' % (PAGES, SMALL_SHA))
        self.assertEqual(samples[0]['variants'], [{'language': 'cpp', 'repoUrl': 'https://git.example/bb-cpp.git'}])

        launcher = json.loads(self.read('launcher.json'))['launcher']
        self.assertEqual(launcher[0]['publication'], '2026-11-30')

        with io.open(os.path.join(self.out, 'media', ICON_SHA + '.png'), 'rb') as fh:
            self.assertEqual(fh.read(), ICON)
        self.assertTrue(os.path.isfile(os.path.join(self.out, 'media', SMALL_SHA + '.jpg')))
        # The export is fetched with the read token; nothing else carries it.
        auth = [url for url, headers in server.requests if 'Authorization' in headers]
        self.assertEqual(auth, [REGISTRY + '/api/v1/export/launcher'])
        self.assertEqual(server.requests[0][1]['Authorization'], 'Bearer read-token')

    def test_output_is_byte_stable_and_skips_existing_media(self):
        self.run_render(FakeServer(fake_export(), {ICON_SHA: ICON, SMALL_SHA: SMALL}))
        first = {n: self.read(n) for n in ('engines.json', 'launcher.json', 'samples.json')}

        server = FakeServer(fake_export(), {})
        self.run_render(server)
        self.assertEqual(first, {n: self.read(n) for n in first})
        self.assertFalse([u for u, _ in server.requests if '/media/' in u])
        self.assertNotIn('generated', first['engines.json'])

    def test_hash_mismatch_fails_and_writes_nothing(self):
        server = FakeServer(fake_export(), {ICON_SHA: b'tampered', SMALL_SHA: SMALL})
        with self.assertRaises(catalogue.CatalogueError) as err:
            self.run_render(server)
        self.assertIn('hash mismatch', str(err.exception))
        self.assertFalse(os.path.exists(os.path.join(self.out, 'engines.json')))
        self.assertFalse(os.path.exists(os.path.join(self.out, 'media', ICON_SHA + '.png')))

    def test_dry_run_prints_and_writes_nothing(self):
        server = FakeServer(fake_export(), {})
        output = self.run_render(server, dry_run=True)
        self.assertIn('would write', output)
        self.assertIn('would download media/%s.png' % ICON_SHA, output)
        self.assertEqual(os.listdir(self.out), [])

    def test_stale_media_is_pruned(self):
        os.makedirs(os.path.join(self.out, 'media'))
        stale = os.path.join(self.out, 'media', 'ee' * 32 + '.png')
        io.open(stale, 'wb').close()
        self.run_render(FakeServer(fake_export(), {ICON_SHA: ICON, SMALL_SHA: SMALL}))
        self.assertFalse(os.path.exists(stale))

    def test_empty_export_is_refused(self):
        server = FakeServer({'engines': [], 'launcher': [], 'samples': []}, {})
        with self.assertRaises(catalogue.CatalogueError):
            self.run_render(server)

    def test_bad_image_and_release_fields_are_refused(self):
        export = fake_export()
        export['engines'][0]['icon']['mime'] = 'image/gif'
        with self.assertRaises(catalogue.CatalogueError):
            self.run_render(FakeServer(export, {}))

        export = fake_export()
        export['launcher'][0]['sha256'] = 'not-a-hash'
        with self.assertRaises(catalogue.CatalogueError):
            self.run_render(FakeServer(export, {ICON_SHA: ICON, SMALL_SHA: SMALL}))


if __name__ == '__main__':
    unittest.main()
