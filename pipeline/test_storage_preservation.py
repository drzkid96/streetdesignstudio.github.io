"""Focused local-only preservation tests. No GitHub writes, network calls, or token reads."""
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
PIPELINE = ROOT if (ROOT / 'asset_store.py').is_file() else ROOT / 'pipeline'
sys.path.insert(0, str(PIPELINE))
from current_catalog import BASE as SITE_BASE
RUNS = Path(tempfile.mkdtemp(prefix='sss-storage-tests-'))
catalog = types.ModuleType('current_catalog')
catalog.BASE = SITE_BASE
sys.modules['current_catalog'] = catalog


def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, PIPELINE / filename)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


asset = module('proposed_asset', 'asset_store.py')
media = module('proposed_media', 'media_shards.py')


class FakeAPI:
    def __init__(self, assets):
        self.assets = list(assets)
        self.calls = []

    def __call__(self, method, url, token, data=None, kind='application/json'):
        self.calls.append((method, url))
        if method == 'GET' and '/releases/tags/' in url:
            return {'id': 1, 'upload_url': 'https://uploads.github.com/repos/example/site/releases/1/assets{?name}'}
        if method == 'GET' and '/assets?' in url:
            return list(self.assets)
        if method == 'POST' and 'uploads.github.com' in url:
            from urllib.parse import parse_qs, urlparse
            name = parse_qs(urlparse(url).query)['name'][0]
            new = {'id': len(self.assets) + 1, 'name': name, 'size': len(data),
                   'digest': 'sha256:' + hashlib.sha256(data).hexdigest()}
            self.assets.append(new)
            return new
        raise AssertionError(f'Unexpected or destructive API call: {method} {url}')


class AssetPreservation(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix='assets-', dir=RUNS))
        asset.DIST = self.work / 'dist'
        (asset.DIST / 'downloads').mkdir(parents=True)
        self.rules = {'minBytes': 1, 'release': 'download-store', 'names': {}, 'keep': []}

    def entry(self, content=b'first-version', name='example.zip'):
        p = asset.DIST / 'downloads' / name
        p.write_bytes(content)
        return asset.plan(self.rules, 'example/site')[0]

    def test_changed_content_gets_different_immutable_url(self):
        first = self.entry()
        second = self.entry(b'second-version')
        self.assertNotEqual(first['url'], second['url'])
        self.assertIn(first['sha256'], first['name'])
        self.assertIn(second['sha256'], second['name'])

    def test_old_canonical_asset_is_retained_without_delete_or_rename(self):
        entry = self.entry()
        old = {'id': 900, 'name': 'example.zip', 'size': 13, 'digest': 'sha256:' + '0' * 64}
        api = FakeAPI([old])
        with mock.patch.object(asset, 'api', api):
            self.assertEqual(asset.upload([entry], self.rules, 'example/site', 'not-used'), 1)
        self.assertIn(old, api.assets)
        self.assertEqual({m for m, _ in api.calls}, {'GET', 'POST'})
        self.assertEqual(api.assets[0], old)

    def test_verified_existing_version_is_reused(self):
        entry = self.entry()
        have = {'id': 2, 'name': entry['name'], 'size': entry['bytes'], 'digest': 'sha256:' + entry['sha256']}
        api = FakeAPI([have])
        with mock.patch.object(asset, 'api', api):
            self.assertEqual(asset.upload([entry], self.rules, 'example/site', 'not-used'), 0)
        self.assertEqual({m for m, _ in api.calls}, {'GET'})

    def test_same_name_hash_conflict_is_rejected_without_mutation(self):
        entry = self.entry()
        have = {'id': 2, 'name': entry['name'], 'size': entry['bytes'], 'digest': 'sha256:' + 'a' * 64}
        api = FakeAPI([have])
        with mock.patch.object(asset, 'api', api), self.assertRaises(SystemExit):
            asset.upload([entry], self.rules, 'example/site', 'not-used')
        self.assertEqual(api.assets, [have])
        self.assertEqual({m for m, _ in api.calls}, {'GET'})

    def test_missing_digest_is_download_verified_not_size_only(self):
        entry = self.entry()
        have = {'id': 2, 'name': entry['name'], 'size': entry['bytes'],
                'browser_download_url': 'https://github.com/example/site/releases/download/tag/file.zip'}
        api = FakeAPI([have])
        with mock.patch.object(asset, 'api', api), mock.patch.object(asset, 'remote_sha', return_value=('b' * 64, entry['bytes'])) as check:
            with self.assertRaises(SystemExit):
                asset.upload([entry], self.rules, 'example/site', 'not-used')
            check.assert_called_once()
        self.assertEqual({m for m, _ in api.calls}, {'GET'})

    def test_duplicate_identical_entries_upload_only_once(self):
        entry = self.entry()
        api = FakeAPI([])
        with mock.patch.object(asset, 'api', api):
            self.assertEqual(asset.upload([entry, dict(entry)], self.rules, 'example/site', 'not-used'), 1)
        self.assertEqual(len(api.assets), 1)

    def test_release_capacity_fails_without_deleting_prior_assets(self):
        entry = self.entry()
        old = [{'id': i, 'name': f'old-{i}'} for i in range(1000)]
        # A paginated stub is used so the test does not repeat the same page indefinitely.
        api = FakeAPI(old)
        def paged(method, url, token, data=None, kind='application/json'):
            if method == 'GET' and '/assets?' in url:
                from urllib.parse import parse_qs, urlparse
                page = int(parse_qs(urlparse(url).query)['page'][0])
                api.calls.append((method, url))
                return old[(page - 1) * 100:page * 100]
            return api(method, url, token, data, kind)
        with mock.patch.object(asset, 'api', paged), self.assertRaises(SystemExit):
            asset.upload([entry], self.rules, 'example/site', 'not-used')
        self.assertEqual(len(api.assets), 1000)
        self.assertEqual({m for m, _ in api.calls}, {'GET'})


class MediaPreservation(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix='media-', dir=RUNS))
        self.remote = self.work / 'remote.git'
        subprocess.run(['git', 'init', '--bare', '-q', str(self.remote)], check=True, capture_output=True)
        media.MEDIA = self.work / 'stage1'
        self.stage = media.MEDIA / 'sss-media-test'
        self.stage.mkdir(parents=True)
        self.rules = {'owner': 'example', 'shards': {'sss-media-test': []},
                      'limitBytes': 100000, 'warnBytes': 90000}

    def git(self, *args):
        return subprocess.run(['git', '--git-dir', str(self.remote), *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def publish(self):
        return media.publish_revision('sss-media-test', self.rules, remote_url=str(self.remote), work_parent=self.work)

    def next_stage(self):
        media.MEDIA = self.work / 'stage2'
        self.stage = media.MEDIA / 'sss-media-test'
        self.stage.mkdir(parents=True)

    def test_fast_forward_keeps_history_and_unmentioned_old_files(self):
        (self.stage / 'current.txt').write_text('version one')
        (self.stage / 'old-only.txt').write_text('preserve this')
        first = self.publish()
        self.next_stage()
        (self.stage / 'current.txt').write_text('version two')
        second = self.publish()
        self.assertEqual(second['parent'], first['commit'])
        self.assertEqual(self.git('rev-list', '--count', 'gh-pages'), '2')
        self.assertEqual(self.git('show', 'gh-pages:old-only.txt'), 'preserve this')
        self.assertEqual(self.git('show', first['commit'] + ':current.txt'), 'version one')
        self.assertEqual(self.git('show', 'gh-pages:current.txt'), 'version two')

    def test_identical_republish_creates_no_extra_commit(self):
        (self.stage / 'current.txt').write_text('unchanged')
        first = self.publish()
        second = self.publish()
        self.assertFalse(second['changed'])
        self.assertEqual(first['commit'], second['commit'])
        self.assertEqual(self.git('rev-list', '--count', 'gh-pages'), '1')

    def test_retained_payload_limit_stops_before_push(self):
        (self.stage / 'old.bin').write_bytes(b'x' * 2000)
        first = self.publish()
        self.next_stage()
        (self.stage / 'new.txt').write_text('small')
        self.rules['limitBytes'] = 1000
        with self.assertRaises(SystemExit):
            self.publish()
        self.assertEqual(self.git('rev-parse', 'gh-pages'), first['commit'])
        self.assertEqual(len(self.git('show', 'gh-pages:old.bin')), 2000)

    def test_racing_push_is_rejected_without_rewriting_the_other_writer(self):
        (self.stage / 'current.txt').write_text('initial')
        self.publish()
        competitor = self.work / 'competitor'
        subprocess.run(['git', 'clone', '-q', '--branch', 'gh-pages', str(self.remote), str(competitor)], check=True, capture_output=True)
        def cgit(*args):
            return subprocess.run(['git', '-C', str(competitor), '-c', 'user.name=test', '-c',
                                   'user.email=test@example.invalid', *args], check=True, capture_output=True, text=True)
        (competitor / 'other-writer.txt').write_text('must survive')
        cgit('add', '-A')
        cgit('commit', '-qm', 'Concurrent writer')
        competitor_head = cgit('rev-parse', 'HEAD').stdout.strip()
        self.next_stage()
        (self.stage / 'current.txt').write_text('our proposed update')
        original = subprocess.run
        fired = False
        def intercept(command, **kwargs):
            nonlocal fired
            if not fired and 'push' in command and 'HEAD:refs/heads/gh-pages' in command:
                fired = True
                original(['git', '-C', str(competitor), 'push', '-q', 'origin', 'gh-pages'], check=True, capture_output=True)
            return original(command, **kwargs)
        with mock.patch.object(media.subprocess, 'run', intercept), self.assertRaises(subprocess.CalledProcessError):
            self.publish()
        self.assertTrue(fired)
        self.assertEqual(self.git('rev-parse', 'gh-pages'), competitor_head)
        self.assertEqual(self.git('show', 'gh-pages:other-writer.txt'), 'must survive')
        self.assertEqual(self.git('show', 'gh-pages:current.txt'), 'initial')

    def test_manifest_is_stable_and_excludes_git_database(self):
        (self.stage / 'current.txt').write_text('stable')
        first = media.manifest('sss-media-test')
        (self.stage / '.git').mkdir()
        (self.stage / '.git' / 'not-a-site-file').write_text('internal')
        self.assertEqual(first, media.manifest('sss-media-test'))
        self.assertEqual(first, media.manifest('sss-media-test'))

    def test_nonempty_staging_is_not_deleted(self):
        marker = self.stage / 'earlier-output.txt'
        marker.write_text('keep')
        with self.assertRaises(SystemExit):
            media.split(self.rules)
        self.assertEqual(marker.read_text(), 'keep')


class MediaLinkRewriting(unittest.TestCase):
    def test_root_and_project_links_preserve_external_and_already_sharded_urls(self):
        rules = {'shards': {'streetdesign-media-1': ['figs/']}}
        for base in ('', '/legacy-base'):
            with self.subTest(base=base), mock.patch.object(media, 'BASE', base):
                rewrite = media.rewriter(rules)
                original = json.dumps({'local': base + '/figs/example.svg',
                    'external': 'https://example.org' + base + '/figs/example.svg',
                    'published': '/streetdesign-media-1/figs/example.svg'})
                expected = json.loads(original)
                expected['local'] = '/streetdesign-media-1/figs/example.svg'
                rewritten = rewrite(original, True)
                self.assertEqual(json.loads(rewritten), expected)
                self.assertEqual(rewrite(rewritten, True), rewritten)

    def test_root_build_rewrites_json_and_gzip_without_false_stale_paths(self):
        import gzip
        with tempfile.TemporaryDirectory(prefix='root-links-', dir=RUNS) as temp:
            work = Path(temp)
            dist, staging = work / 'dist', work / 'media'
            (dist / 'figs').mkdir(parents=True)
            (dist / 'figs/example.svg').write_text('<svg/>')
            original = '{"image":"/figs/example.svg","source":"https://example.org/figs/example.svg"}'
            (dist / 'catalog.json').write_text(original)
            (dist / 'catalog.json.gz').write_bytes(gzip.compress(original.encode()))
            rules = {'shards': {'streetdesign-media-1': ['figs/']},
                     'limitBytes': 100000, 'warnBytes': 90000}
            with mock.patch.object(media, 'BASE', ''), mock.patch.object(media, 'DIST', dist), \
                 mock.patch.object(media, 'MEDIA', staging):
                totals = media.split(rules)
                self.assertEqual(media.rewrite_dist(rules), 2)
                media.check(rules, totals)
            expected = {'image': '/streetdesign-media-1/figs/example.svg',
                        'source': 'https://example.org/figs/example.svg'}
            self.assertEqual(json.loads((dist / 'catalog.json').read_text()), expected)
            self.assertEqual(json.loads(gzip.decompress((dist / 'catalog.json.gz').read_bytes())), expected)


class PlanMode(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix='plan-', dir=RUNS))
        (self.work / 'dist/figs').mkdir(parents=True)
        (self.work / 'dist/figs/example.svg').write_text('<svg/>')
        (self.work / 'dist/index.html').write_text(f'<img src="{SITE_BASE}/figs/example.svg">')
        (self.work / 'data/reference').mkdir(parents=True)
        (self.work / 'data/reference/storage.json').write_text(json.dumps({
            'owner': 'example', 'shards': {'sss-media-test': ['figs/']},
            'limitBytes': 100000, 'warnBytes': 90000}))
        self.env = dict(os.environ)
        self.env.pop('MEDIA_TOKEN', None)

    def invoke(self, *flags):
        return subprocess.run([sys.executable, str(PIPELINE / 'media_shards.py'), *flags],
                              cwd=self.work, env=self.env, capture_output=True, text=True)

    def test_plan_without_credentials_rewrites_only_its_build_copy(self):
        result = self.invoke('--plan')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('PLAN ONLY', result.stdout)
        self.assertNotIn(': live', result.stdout)
        self.assertTrue((self.work / 'media/sss-media-test/figs/example.svg').is_file())
        self.assertIn('/sss-media-test/figs/example.svg', (self.work / 'dist/index.html').read_text())

    def test_unconfigured_real_deploy_preserves_unsplit_output(self):
        result = self.invoke('--deploy')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('media stays on the main site', result.stdout)
        self.assertNotIn(': live', result.stdout)
        self.assertTrue((self.work / 'dist/figs/example.svg').is_file())
        self.assertFalse((self.work / 'media').exists())

    def test_plan_and_deploy_are_mutually_exclusive(self):
        result = self.invoke('--plan', '--deploy')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.work / 'media').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
