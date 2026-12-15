"""Tests for the retro's lost.py on synthetic reports and state: python3 -m unittest discover -s tests"""
import datetime as dt
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import lost  # noqa: E402

REPORT = """# T40: fix the parser

## Summary
- the parser accepts empty input

## For HQ
- open a follow-up to rotate the staging webhook secret after the release
- decide whether the nightly export keeps the legacy column
  - an indented detail that belongs to the item above
| item | state |
|---|---|
| ask the platform team about the flaky integration runner | open |

## Notes on \u00abnot done\u00bb items
- this is not a section

```
NEXT: inside a code block, ignored
```
NEXT: ship task (web): move the banner copy into the translation files
NEXT: none \u2014 nothing follows
**Gap:** the retry budget for the importer is still unmeasured
"""


class LostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.reports = self.tmp / "reports"
        self.reports.mkdir()
        (self.reports / "T40.md").write_text(REPORT)
        now = int(time.time() * 1000)
        self.state = {"tasks": {"T40": {"id": "T40", "created_ms": now - 3_600_000, "title": "fix the parser"}},
                      "decisions": {}, "followups": {}}
        self.now = now
        self.cut = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)

    def rows(self, everything=False):
        return lost.scan(self.cut, str(self.reports), self.state, everything)

    def test_sections_next_lines_and_gaps_are_taken_and_the_rest_is_not(self):
        kinds = [(k, l) for k, l in lost.obligation_lines(REPORT)]
        self.assertEqual([k for k, _ in kinds], ["for-hq", "for-hq", "for-hq", "next", "gap"])
        text = " ".join(l for _, l in kinds)
        self.assertNotIn("indented detail", text)  # sub-items belong to their parent
        self.assertNotIn("this is not a section", text)  # a quoted heading is not a section
        self.assertNotIn("inside a code block", text)
        self.assertNotIn("nothing follows", text)  # NEXT: none
        self.assertNotIn("| item | state |", text)  # a table header is not an item

    def test_unrouted_lines_are_lost_and_a_matching_followup_takes_its_line(self):
        self.assertEqual({r["verdict"] for r in self.rows()}, {"lost?"})
        self.assertEqual(len(self.rows()), 5)
        self.state["followups"] = {"1": {"id": 1, "status": "open", "created_ms": self.now,
                                         "text": "rotate the staging webhook secret after the release"}}
        rows = self.rows(everything=True)
        hit = next(r for r in rows if "webhook" in r["line"])
        self.assertEqual((hit["verdict"], hit["best"]["type"]), ("matched", "followup"))
        self.assertEqual(len(self.rows()), 4)

    def test_a_routed_report_is_linked_never_lost(self):
        self.state["decisions"] = {"7": {"id": 7, "status": "open", "opened_ms": self.now,
                                         "summary": "T40 follow-ups: pick one"}}
        self.assertEqual(self.rows(), [])
        self.assertEqual({r["verdict"] for r in self.rows(everything=True)}, {"linked"})
        self.state["decisions"] = {}
        self.state["tasks"]["T40"]["next"] = "none:nothing follows"
        self.assertEqual(self.rows(), [])

    def test_an_old_report_is_out_of_the_period_and_the_cli_prints_json_lines(self):
        old = time.time() - 10 * 86400
        os.utime(self.reports / "T40.md", (old, old))
        self.assertEqual(self.rows(), [])
        os.utime(self.reports / "T40.md", None)
        sf = self.tmp / "state.json"
        sf.write_text(json.dumps(self.state))
        out = io.StringIO()
        with redirect_stdout(out):
            lost.main(["--since", "2d", "--reports", str(self.reports), "--state", str(sf)])
        rows = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0]["report"], "T40.md")

    def test_words_count_for_the_match(self):
        self.assertEqual(lost.words("Verify these"), {"verify", "these"})


if __name__ == "__main__":
    unittest.main()
