"""No live API calls; verify the second-stage evidence and notification boundary."""
import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock
from trendradar.ai.urgent_review import review_groups, _publisher, _recent
from trendradar.__main__ import NewsAnalyzer

NOW = datetime(2026, 12, 6, 8, tzinfo=timezone.utc)
DATE = "2026-12-06"
URL = "https://www.sec.gov/Archives/filing-test"
QUOTE = "On December 6, 2026, the company filed a notice of a material financial reporting delay."
BODY = QUOTE + " The filing describes a significant internal control issue and material impact on reporting."
GROUP = [{"word": "financial", "count": 1, "titles": [{"title": "Material filing delay", "source_name": "test"}]}]

def fake():
    client = Mock()
    client.chat.side_effect = [json.dumps([{"id":1,"query":"company filing delay"}]),
        json.dumps({"level":"P0","event_date":DATE,"evidence":[{"id":1,"quote":QUOTE}]})]
    provider = Mock()
    provider.search.return_value = [SimpleNamespace(url=URL,published_at=DATE,title="Filing")]
    provider.fetch.return_value = SimpleNamespace(url=URL,title="Filing",content=BODY)
    return client, provider

class UrgentReviewTests(unittest.TestCase):
    def test_valid_official_evidence(self):
        c,p = fake()
        a,b = review_groups({},GROUP,[],client=c,provider=p,now=NOW)
        self.assertEqual(a[0]["count"],1)
        self.assertEqual(a[0]["titles"][0]["url"],URL)
        self.assertFalse(b)

    def test_no_evidence(self):
        c,p = fake()
        p.search.return_value = []
        self.assertEqual(review_groups({},GROUP,[],client=c,provider=p,now=NOW),([],[]))

    def test_old_evidence(self):
        c,p = fake()
        p.search.return_value[0].published_at = "2026-12-04"
        self.assertEqual(review_groups({},GROUP,[],client=c,provider=p,now=NOW),([],[]))
        p.fetch.assert_not_called()

    def test_forged_quote(self):
        c,p = fake()
        p.fetch.return_value.content = "unrelated content " * 20
        self.assertEqual(review_groups({},GROUP,[],client=c,provider=p,now=NOW),([],[]))

    def test_untrusted_domains(self):
        self.assertIsNone(_publisher("https://sec.gov.example.com/a"))
        self.assertIsNone(_publisher("https://sec.gov@example.com/a"))
        self.assertIsNone(_publisher("http://sec.gov/a"))

    def test_one_media_not_enough(self):
        c,p = fake()
        url = "https://www.reuters.com/test"
        p.search.return_value[0].url = url
        p.fetch.return_value.url = url
        self.assertEqual(review_groups({},GROUP,[],client=c,provider=p,now=NOW),([],[]))

    def test_old_event_new_article(self):
        c,p = fake()
        c.chat.side_effect = [json.dumps([{"id":1,"query":"test"}]),
            json.dumps({"level":"P0","event_date":"2026-12-04","evidence":[{"id":1,"quote":QUOTE}]})]
        self.assertEqual(review_groups({},GROUP,[],client=c,provider=p,now=NOW),([],[]))

    def test_malformed_preselection(self):
        c,p = fake()
        c.chat.side_effect = ["not JSON"]
        with self.assertRaises(ValueError):
            review_groups({},GROUP,[],client=c,provider=p,now=NOW)

    def test_real_alerts_without_evidence_all_silent(self):
        path = Path(__file__).resolve().parents[1] / "benchmarks" / "urgent_real_alerts.json"
        cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
        self.assertEqual(len(cases), 15)
        group = [{"word": "replay", "count": len(cases), "titles": [
            {"title": x["title"], "source_name": "reported feed"} for x in cases]}]
        c,p = fake()
        c.chat.side_effect = [json.dumps([{"id": x["id"], "query": "test query"}
            for x in cases if x["expected_precheck"] == "verify"])]
        p.search.return_value = []
        self.assertEqual(review_groups({},group,[],client=c,provider=p,now=NOW),([],[]))
        p.fetch.assert_not_called()

    def test_second_gate_blocks_notification(self):
        a=NewsAnalyzer.__new__(NewsAnalyzer)
        a.filter_method="ai"; a.interests_file="urgent.txt"
        a._urgent_filter_ok=True; a._urgent_review_ok=False
        a._has_notification_configured=Mock(side_effect=AssertionError("must not notify"))
        self.assertFalse(a._send_notification_if_needed(GROUP,"test","incremental"))
        a._has_notification_configured.assert_not_called()

if __name__ == "__main__":
    unittest.main()
