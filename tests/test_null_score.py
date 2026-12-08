"""A role with a null matchPercent must not take the board down (RC1-752)."""
import unittest

import _fixtures  # noqa: F401
import render


def _jobs():
    return {"roles": [
        {"id": "acme-a", "company": "Acme", "title": "Senior TPM", "url": "http://a",
         "matchPercent": 90, "rationale": "r"},
        {"id": "manual-b", "company": "Beta", "title": "Release Strategist", "url": "http://b",
         "matchPercent": None, "rationale": "r"},   # hand-added, not yet scored
    ]}


class NullScoreTests(unittest.TestCase):
    def test_board_renders_null_score_as_zero(self):
        html = render.render_html(_jobs(), {"jobs": {}})
        self.assertIn('data-score="0"', html)
        self.assertIn('<div class="match">0</div>', html)
        self.assertNotIn("None", html)
        self.assertLess(html.index('data-id="acme-a"'), html.index('data-id="manual-b"'))

    def test_table_renders_null_score_as_zero(self):
        html = render.render_table_html(_jobs(), {"jobs": {}})
        self.assertIn('<td class="c-score">0</td>', html)
        self.assertNotIn(">None<", html)


if __name__ == "__main__":
    unittest.main()
