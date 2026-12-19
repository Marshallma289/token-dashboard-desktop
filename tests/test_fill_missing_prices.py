import tempfile
import unittest
from pathlib import Path

from backend import DashboardDB
from tests.test_review_regressions import FIXTURE_NOW, session, turn, usage, write_lines
from tests.test_pricing_rules import rule


class MissingPriceTests(unittest.TestCase):
    def test_fill_without_repricing_existing_or_unresolved_models(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        folder = Path(tmp) / 'sessions'
        folder.mkdir()
        for model in ('gpt-6.3-astra', 'custom-x', 'custom-y', 'custom-zero'):
            write_lines(folder / (model + '.jsonl'), [
                session(model), turn(model), usage(model, model, 100)])
        db = DashboardDB(Path(tmp) / 'db.sqlite3', roots=[folder], timezone_name='UTC',
                         clock=lambda: FIXTURE_NOW)
        self.addCleanup(db.close)
        db.set_pricing_rules([rule('zero', model='custom-zero', multiplier=0)])
        db.scan()

        def snapshot():
            return {r['model']: (r['pricing_status'], r['rate_snapshot'], r['cost_after_discount_usd'])
                    for r in db._connection.execute('SELECT * FROM usage_records')}

        before = snapshot()
        db.set_pricing_rules([rule('new', model='custom-x'), rule('changed', model='gpt-6.3-astra'),
                              rule('now-paid', model='custom-zero')])
        self.assertEqual(db.reprice_preview()['request_count'], 4)
        with self.assertRaises(ValueError):
            db.reprice_preview(only_unpriced='false')
        self.assertEqual(db.reprice_preview(only_unpriced=True, model='custom-y')['unpriced_request_count'], 1)
        missing = db.reprice_preview(only_unpriced=True)
        self.assertEqual((missing['request_count'], missing['unpriced_request_count']), (2, 1))
        result = db.reprice_apply(missing['preview_token'])
        self.assertEqual(result['updated_count'], 1)
        self.assertTrue(Path(result['backup_path']).is_file())
        after = snapshot()
        self.assertEqual(after.pop('custom-x')[0], 'priced')
        before.pop('custom-x')
        self.assertEqual(after, before)
        with self.assertRaises(ValueError):
            db.reprice_apply(missing['preview_token'])
