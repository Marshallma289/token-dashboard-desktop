import os
import io
import zipfile
import stat
from unittest import skipUnless
import skills_sources as sources
import json
import sqlite3
from contextlib import closing
from tests.test_skills_sources import archive_bytes, doc
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from skills_core import SkillLibrary, SkillError, link_directory, linked
from skills_shared import SharedLibrary
from skills_service import SkillsService, InvalidSkillsRequest


class SharedSkillsTests(TestCase):
    def setUp(self):
        root = self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, 'home', return_value=root))
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(root / 'codex'),
            HERMES_HOME=str(root / 'hermes'), ANTIGRAVITY_SKILLS_HOME=str(root / 'agy'),
            CLAUDE_CONFIG_DIR=str(root / 'claude'), XDG_CONFIG_HOME=str(root / 'config')))
        self.lib = SharedLibrary(root / 'data')
        self.src = root / 'src' / 'alpha'
        self.src.mkdir(parents=True)
        self.write('alpha', 'one')
        self.lib.import_path(self.src)
        self.codex = root / 'codex/skills/alpha'
        self.hermes = root / 'hermes/skills/alpha'

    def write(self, name, content):
        (self.src / 'SKILL.md').write_text(f'---\nname: {name}\n---\n{content}', encoding='utf8')

    def change(self, **targets):
        row = self.lib.state()['skills'][0]
        return dict(id=row['id'], revision=row['revision'], targets=targets)

    def apply(self, *changes, ok=True):
        result = self.lib.action('distribute', {'changes': list(changes), 'confirm': True})
        self.assertIs(result['ok'], ok, result)
        return result

    def test_mixed_modes_update_rollback_disable_and_reservation(self):
        change = self.change(codex='auto', hermes='copy', antigravity='copy', gemini='copy',
                             claude='copy', opencode='copy')
        result = self.apply(change)
        cells = result['state']['skills'][0]['targets']
        self.assertEqual(len(cells), 6)
        self.assertEqual(cells['hermes']['status'], 'copy')
        self.assertEqual(cells['codex']['status'], 'link' if linked(self.codex.lstat()) else 'copy')
        self.assertEqual(self.apply(change, ok=False)['code'], 'shared_stale')
        self.assertFalse(self.lib.action('delete', {'id': 'alpha'})['ok'])
        codex = SkillLibrary(self.lib.data_dir, 'codex')
        self.assertFalse(codex.action('root', {'path': str(self.root / 'new')})['ok'])
        self.write('alpha', 'two')
        self.lib.import_path(self.src)
        for cell in cells.values():
            self.assertTrue((Path(cell['path']) / 'SKILL.md').read_text().endswith('two'))
        self.assertTrue(self.lib.action('rollback', {'id': 'alpha', 'version': 1})['ok'])
        self.assertTrue((self.hermes / 'SKILL.md').read_text().endswith('one'))
        self.apply(self.change(**dict.fromkeys(cells, 'off')))
        self.assertFalse(any(Path(c['path']).exists() for c in cells.values()))
        self.assertTrue(self.lib.skill_path('alpha').is_dir())
        self.assertTrue(codex.action('root', {'path': str(self.root / 'new')})['ok'])

    def test_external_duplicate_and_modified_copy_roll_back_entire_operation(self):
        other = self.hermes.parent / 'nested' / 'different'
        other.mkdir(parents=True)
        (other / 'SKILL.md').write_text('---\nname: alpha\n---\nexternal')
        self.assertEqual(self.apply(self.change(codex='copy', hermes='copy'), ok=False)['code'], 'shared_conflict')
        self.assertFalse(self.codex.exists())
        self.assertTrue((other / 'SKILL.md').read_text().endswith('external'))
        self.apply(self.change(codex='copy', claude='copy'))
        (self.root / 'claude/skills/alpha/SKILL.md').write_text('local')
        self.write('alpha', 'two')
        with self.assertRaises(SkillError):
            self.lib.import_path(self.src)
        self.assertTrue((self.codex / 'SKILL.md').read_text().endswith('one'))
        self.assertTrue((self.lib.skill_path('alpha') / 'SKILL.md').read_text().endswith('one'))
        self.apply(self.change(codex='off', claude='off'), ok=False)
        self.assertTrue(self.codex.exists())
        self.assertEqual((self.root / 'claude/skills/alpha/SKILL.md').read_text(), 'local')

    def test_auto_fallback_and_missing_repair(self):
        with patch('skills_core.link_directory', side_effect=OSError):
            state = self.apply(self.change(codex='auto'))['state']
        self.assertEqual(state['skills'][0]['targets']['codex']['status'], 'copy')
        self.codex.rename(self.root / 'saved')
        self.assertEqual(self.lib.state()['skills'][0]['targets']['codex']['status'], 'missing')
        self.apply(self.change(codex='copy'))
        self.assertTrue(self.codex.exists())

    def test_antigravity_never_links_even_on_explicit_request(self):
        for mode in ('auto', 'link'):
            state = self.apply(self.change(antigravity=mode))['state']
            self.assertEqual(state['skills'][0]['targets']['antigravity']['status'], 'copy')
            self.assertFalse(linked((self.root / 'agy/alpha').lstat()))
        local = SkillLibrary(self.lib.data_dir, 'antigravity')
        self.apply(self.change(antigravity='off'))
        local.import_path(self.src)
        self.assertTrue(local.action('install', {'id': 'alpha', 'mode': 'link'})['ok'])
        self.assertFalse(linked((self.root / 'agy/alpha').lstat()))

    def migration_fixture(self):
        cc = self.root / 'ccswitch'
        central = cc / 'skills/beta'
        central.mkdir(parents=True)
        content = '---\nname: beta\n---\noriginal'
        (central / 'SKILL.md').write_text(content)
        with closing(sqlite3.connect(cc / 'cc-switch.db')) as db:
            db.execute('CREATE TABLE skills(directory,repo_owner,repo_name,repo_branch,readme_url,'
                       'enabled_codex,enabled_agy,enabled_claude)')
            db.execute("INSERT INTO skills VALUES('beta','test','demo','main',"
                       "'https://github.com/test/demo/blob/main/f/beta/SKILL.md',1,1,0)")
            db.commit()
        link = self.codex.parent / 'beta'
        link.parent.mkdir(parents=True)
        try:
            link_directory(central, link)
        except OSError:
            self.skipTest('Directory links unavailable')
        copy = self.root / 'agy/beta'
        copy.mkdir(parents=True)
        (copy / 'SKILL.md').write_text(content)
        service = SkillsService(self.lib.data_dir)
        def call(op, **payload):
            return service.dispatch(dict(agent='shared', op='migration_' + op, payload=payload))
        return central, link, copy, call

    def test_migrate_verified_targets_backup_and_replay(self):
        central, link, copy, call = self.migration_fixture()
        plan = call('preview', path=str(central.parent))
        self.assertTrue(link.samefile(central))
        self.assertEqual(plan['ready'][0]['source']['subdir'], 'f/beta')
        self.assertEqual(set(plan['ready'][0]['targets']), {'codex', 'antigravity'})
        args = dict(preview_id=plan['preview_id'], confirm=True)
        with self.assertRaises(InvalidSkillsRequest):
            call('apply', preview_id=plan['preview_id'], confirm=1)
        result = call('apply', **args)
        self.assertEqual(result['count'], 1)
        self.assertTrue(link.samefile(self.lib.skill_path('beta')))
        self.assertFalse(link.samefile(central))
        self.assertFalse(linked(copy.lstat()))
        backup = Path(result['backup'])
        self.assertTrue((backup / 'manifest.json').is_file())
        self.assertEqual((backup / 'files/beta/SKILL.md').read_bytes(), (central / 'SKILL.md').read_bytes())
        with self.assertRaises(InvalidSkillsRequest):
            call('apply', **args)
        self.assertFalse(call('preview', path=str(central.parent))['ready'])

    def test_migration_rechecks_copy_and_rolls_back_partial_link_swap(self):
        central, link, copy, call = self.migration_fixture()
        plan = call('preview', path=str(central.parent))
        (copy / 'SKILL.md').write_text('local')
        with self.assertRaises(InvalidSkillsRequest):
            call('apply', preview_id=plan['preview_id'], confirm=True)
        self.assertFalse(call('preview', path=str(central.parent))['ready'])
        self.assertEqual((copy / 'SKILL.md').read_text(), 'local')
        (copy / 'SKILL.md').write_bytes((central / 'SKILL.md').read_bytes())
        plan = call('preview', path=str(central.parent))
        with patch.object(SharedLibrary, '_state', side_effect=OSError):
            with self.assertRaises(InvalidSkillsRequest):
                call('apply', preview_id=plan['preview_id'], confirm=True)
        self.assertTrue(link.samefile(central))
        self.assertEqual([s['id'] for s in self.lib.state()['skills']], ['alpha'])

    def test_discovery_does_not_take_over_external_link(self):
        central = self.root / 'ccswitch' / 'skills' / 'alpha'
        central.mkdir(parents=True)
        self.codex.parent.mkdir(parents=True)
        try:
            link_directory(central, self.codex)
        except OSError:
            self.skipTest('Links unavailable')
        state = self.lib.state()
        self.assertIn(str(central.parent), [s['path'] for s in state['sources']])
        self.assertEqual(state['skills'][0]['targets']['codex']['status'], 'external')
        self.apply(self.change(codex='off'), ok=False)
        self.assertTrue(self.codex.is_dir())

    def test_service_scope_and_local_backup(self):
        service = SkillsService(self.lib.data_dir)
        def dispatch(agent, op, **payload):
            return service.dispatch(dict(agent=agent, op=op, payload=payload))
        for agent, op in [('shared', 'root'), ('shared', 'install'), ('hermes', 'distribute')]:
            with self.assertRaises(InvalidSkillsRequest):
                dispatch(agent, op)
        for targets in ({'../a': 'off'}, {'codex': 'bad'}):
            self.apply(self.change(**targets), ok=False)
        self.assertIn('agents', dispatch('shared', 'state'))
        dispatch('shared', 'backup_create')
        dispatch('shared', 'distribute', changes=[self.change(codex='copy')], confirm=True)
        self.assertTrue(self.codex.exists())
        with self.assertRaises(InvalidSkillsRequest):
            dispatch('shared', 'distribute', changes=[self.change(codex='off')], confirm=1)

    def test_batch_rollback_and_read_only_discovery(self):
        second = self.root / 'src/beta'
        second.mkdir()
        (second / 'SKILL.md').write_text('---\nname: beta\n---\nsecond')
        self.lib.import_path(second)
        external = self.hermes.parent / 'beta'
        external.mkdir(parents=True)
        (external / 'SKILL.md').write_text('external')
        state = self.lib.state()
        self.assertIn(str(external), [entry['path'] for entry in state['discovered']])
        changes = [dict(id=row['id'], revision=row['revision'], targets={'hermes': 'copy'})
                   for row in state['skills']]
        self.apply(*changes, ok=False)
        self.assertFalse(self.hermes.exists())
        self.assertEqual((external / 'SKILL.md').read_text(), 'external')
        self.assertTrue(all(not row['installed'] for row in self.lib.state()['skills']))

    def test_cc_switch_opt_in_subdir_mapping_and_six_github_refs(self):
        cc = self.root / 'ccswitch'
        folder = cc / 'skills'
        with closing(sqlite3.connect(cc_db := self.root / 'cc-switch.db')) as db:
            db.execute('CREATE TABLE skills(directory,repo_owner,repo_name,repo_branch,readme_url,repo_host)')
            for i in range(8):
                sid = f'cc-{i}'
                directory = folder / sid
                directory.mkdir(parents=True)
                (directory / 'SKILL.md').write_text(doc(sid))
                repo = f'repo{i % 6}'
                url = f'https://github.com/test/{repo}/blob/main/skills/{sid}/SKILL.md'
                db.execute('INSERT INTO skills VALUES(?,?,?,?,?,?)', (sid, 'test', repo, 'main', url,
                           'not-github.example' if i == 7 else 'github.com'))
            db.commit()
        cc_db.rename(cc / 'cc-switch.db')
        svc = SkillsService(self.lib.data_dir)
        def call(op, **payload):
            return svc.dispatch(dict(agent='shared', op=op, payload=payload))
        preview = call('local_preview', path=str(folder))
        candidates = preview['candidates']
        self.assertEqual(sum('github_hint' in c for c in candidates), 7)
        result = call('import_selected', preview_id=preview['preview_id'],
                      ids=[c['id'] for c in candidates], track_github=True)
        self.assertFalse(result['errors'])
        rows = {s['id']: s for s in call('state')['skills']}
        self.assertEqual(rows['cc-7']['source']['kind'], 'local')
        self.assertEqual(rows['cc-1']['source']['subdir'], 'skills/cc-1')
        self.assertNotIn('revision', rows['cc-1']['source'])
        downloads = []
        def fetch(url, limit, output=None):
            if '/commits?' in url:
                return json.dumps([{'sha': 'c' * 40}]).encode()
            downloads.append(url)
            output.write(archive_bytes([(f'r/skills/cc-{i}/SKILL.md', doc(f'cc-{i}', 'new'))
                                        for i in range(7)]))
        with patch('skills_sources._fetch', side_effect=fetch):
            updates = call('check_updates', ids=[f'cc-{i}' for i in range(7)])['updates']
            self.assertEqual(len(downloads), 6)
            self.assertEqual([u['status'] for u in updates], ['available'] * 7)
            preview = call('update_preview', id='cc-0')
            call('apply_update', id='cc-0', confirm=True, update_token=preview['update_token'])
            self.assertEqual(call('detail', id='cc-0')['skill']['source']['revision'], 'c' * 40)
        self.assertEqual((folder / 'cc-0/SKILL.md').read_text(), doc('cc-0'))

    def test_manual_repository_change_pins_preview_and_refreshes_targets(self):
        self.apply(self.change(codex='copy', hermes='auto'))
        svc = SkillsService(self.lib.data_dir)
        def call(op, **payload):
            return svc.dispatch(dict(agent='shared', op=op, payload=payload))
        head = ['a' * 40]
        def fetch(url, limit, output=None):
            if '/commits?' in url:
                return json.dumps([{'sha': head[0]}]).encode()
            output.write(archive_bytes([('r/sub/alpha/SKILL.md', doc('alpha', url[-40:]))]))
        with patch('skills_sources._fetch', side_effect=fetch):
            preview = call('update_preview', id='alpha', github={
                'url':'https://github.com/test/repo/blob/main/sub/alpha/SKILL.md'})
            head[0] = 'b' * 40
            self.assertTrue(preview['changes'])
            self.assertTrue((self.codex / 'SKILL.md').read_text().endswith('one'))
            call('apply_update', id='alpha', confirm=True, update_token=preview['update_token'])
            self.assertEqual(call('detail', id='alpha')['skill']['source']['revision'], 'a' * 40)
            self.assertEqual(call('check_updates')['updates'][0]['status'], 'available')
            for directory in (self.hermes, self.codex):
                self.assertIn('a' * 40, (directory / 'SKILL.md').read_text())
            call('rollback', id='alpha', version=1)
            self.assertTrue((self.hermes / 'SKILL.md').read_text().endswith('one'))

    def test_archive_scope_skips_unrelated_skill_links_but_rejects_selected_ones(self):
        link = zipfile.ZipInfo('r/other/data')
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        raw = archive_bytes([('r/alpha/SKILL.md', doc('alpha')), ('r/other/SKILL.md', doc('other')),
                             (link, '../../escape')])
        sources._unzip(io.BytesIO(raw), self.root / 'ok', github=True, folders=['alpha'])
        self.assertFalse((self.root / 'ok/r/other').exists())
        with self.assertRaises(sources.SourceError):
            sources._unzip(io.BytesIO(raw), self.root / 'bad', github=True, folders=['other'])

    def test_public_archive_cache_is_commit_specific(self):
        url = 'https://codeload.github.com/test/demo/zip/'
        def download(address, limit, stream):
            stream.write(address.encode())
        self.addCleanup(sources._expire_archives, float('inf'))
        with patch.object(sources, '_fetch_network', side_effect=download) as fetch:
            for letter in ('a', 'a', 'b'):
                output = io.BytesIO()
                sources._fetch(url + letter * 40, sources.MAX_ARCHIVE, output)
                self.assertEqual(output.getvalue(), (url + letter * 40).encode())
            self.assertEqual(fetch.call_count, 2)

    @skipUnless(os.name == 'nt', 'Windows transient file locks')
    def test_transient_rename_lock_retries_without_overwrite(self):
        import skills_core
        source, target = self.root / 'old', self.root / 'new'
        source.mkdir()
        original = os.rename
        attempts = []
        def rename(a, b):
            attempts.append(1)
            if len(attempts) == 1:
                raise PermissionError(13, 'locked', str(a), 5)
            original(a, b)
        with patch.object(os, 'rename', side_effect=rename):
            skills_core.rename_new(source, target)
        self.assertEqual(len(attempts), 2)
        self.assertTrue(target.is_dir())
        source.mkdir()
        with self.assertRaises(OSError):
            skills_core.rename_new(source, target)
        self.assertTrue(source.is_dir())
