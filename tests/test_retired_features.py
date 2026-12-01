import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class RetiredFeaturesTest(unittest.TestCase):
    def test_no_promo_step_in_funnel(self):
        from app import funnel_board
        self.assertNotIn('winback', funnel_board.CONDITION_IDS)
        self.assertIn('winback', funnel_board.RETIRED_CONDITIONS)

    def test_promo_codes_cannot_be_redeemed_or_created(self):
        from app import admin, db, web
        self.assertFalse(hasattr(web, 'api_promo'))
        self.assertFalse(hasattr(db, 'redeem_promo_code'))
        self.assertFalse(hasattr(db, 'create_promo_code'))
        self.assertNotIn('/api/promo', (ROOT / 'webapp/cab.js').read_text())
        self.assertTrue(hasattr(admin, 'api_promo_codes'))  # history stays readable for the export
