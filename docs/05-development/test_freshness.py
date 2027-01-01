"""Check real markers and source changes in a private fixture."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import freshness
import project_docs


class TestProfile(unittest.TestCase):
    def test_baseline(self):
        self.assertEqual(freshness.check(), 0)

    def missing(self, area):
        path, snippets, _, _ = project_docs.RULES[area]
        with TemporaryDirectory() as scratch:
            variant = Path(scratch) / "source.txt"
            variant.write_text(freshness.read(path).replace(snippets[0], "REMOVED"))
            with patch.object(project_docs, "read", side_effect=lambda p:
                              variant.read_text() if p == path else freshness.read(p)):
                with self.assertRaisesRegex(ValueError, "no longer matches"):
                    project_docs.facts()

    def test_api_changed(self):
        self.missing("api")

    def contract_change(self, area, before, after, message):
        target = project_docs.RULES[area][0]
        original = freshness.read(target)
        self.assertIn(before, original)
        variant = original.replace(before, after)
        with patch.object(project_docs, "read", side_effect=lambda path:
                          variant if path == target else freshness.read(path)):
            with self.assertRaisesRegex(ValueError, message):
                project_docs.facts()

    def test_dashboard_calls_other_existing_route(self):
        self.contract_change("guides", "/dashboard/summary-simple?", "/dashboard/summary?",
                             "summary request changed")

    def test_summary_handler_removed(self):
        self.contract_change("api", '"/summary-simple"', '"/summary-old"', "no longer matches")

    def test_summary_percentage_changed(self):
        self.contract_change("api", '"night_percent": _avg(values_night)',
                             '"night_percent": _avg(values_day)', "percentage changed")

    def test_dashboard_reads_wrong_field(self):
        self.contract_change("guides", "fmt(s.day_percent,", "fmt(s.night_percent,",
                             "percentage changed")

    def test_zero_hours_included(self):
        self.contract_change("api", "_flt(r[2].engine_hours) > 0", "_flt(r[2].engine_hours) >= 0",
                             "engine hours condition changed")

    def test_user_action_changed(self):
        self.missing("guides")

    def test_ops_changed(self):
        self.missing("ops")

    def test_stale_handbook(self):
        for area in freshness.PAGES:
            target = freshness.section(area)
            stale = freshness.read(target).replace(freshness.START, freshness.START + "stale")
            original = freshness.read
            with patch.object(freshness, "read", side_effect=lambda p:
                              stale if Path(p) == target else original(p)):
                with self.assertRaisesRegex(ValueError, "implementation differs"):
                    freshness.check()


if __name__ == "__main__":
    unittest.main()
