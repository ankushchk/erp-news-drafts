import datetime as dt
import unittest
from unittest.mock import patch
import erp_drafts as e


class Coverage(unittest.TestCase):
    def setUp(self):
        self.cfg = e.load_config()
        self.day = dt.date(2026, 12, 29)

    @patch("erp_drafts.get_candidates", return_value=[])
    @patch("erp_drafts.search_category", return_value=([], "empty"))
    def test_search_matrix(self, search, feeds):
        _, checks = e.discover_articles(self.cfg)
        self.assertEqual(len(checks), 45)
        self.assertEqual(len({(a.args[0]["name"], a.args[1]) for a in search.call_args_list}), 90)

    def test_rotation(self):
        articles = [dict(title=n, source="ERP Today") for n in
                    ("SAP", "SAP S/4HANA", "QAD", "Infor M3", "Sage Intacct")]
        state = {"items": {"a": dict(status="drafted", primary_category="SAP",
                                     updated="2026-12-28T08:00:00+00:00")}}
        queue = e.balanced_queue(articles, self.cfg, state, self.day, set())
        self.assertEqual({a["title"] for a in queue[:3]}, {"QAD", "Infor M3", "Sage Intacct"})
        self.assertCountEqual(articles, queue)
