import os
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
