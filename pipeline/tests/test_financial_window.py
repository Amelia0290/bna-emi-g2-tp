"""財報公告期間：只在法定公告期間（加緩衝）每天檢查。"""
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fetch_financials import GRACE_DAYS, next_window, reporting_window  # noqa: E402


class WindowTest(unittest.TestCase):
    def test_inside_each_window(self):
        self.assertEqual(reporting_window(date(2027, 1, 1))[0], "前一年度全年")
        self.assertEqual(reporting_window(date(2027, 3, 31))[0], "前一年度全年")
        self.assertEqual(reporting_window(date(2027, 5, 15))[0], "第一季")
        self.assertEqual(reporting_window(date(2027, 8, 14))[0], "第二季")
        self.assertEqual(reporting_window(date(2026, 10, 1))[0], "第三季")

    def test_grace_days_after_deadline(self):
        self.assertEqual(GRACE_DAYS, 7)
        self.assertEqual(reporting_window(date(2027, 5, 22))[0], "第一季")
        self.assertIsNone(reporting_window(date(2027, 5, 23)))
        self.assertEqual(reporting_window(date(2026, 11, 21))[0], "第三季")
        self.assertIsNone(reporting_window(date(2026, 11, 22)))

    def test_outside_and_next(self):
        self.assertIsNone(reporting_window(date(2026, 12, 18)))
        self.assertIsNone(reporting_window(date(2027, 6, 10)))
        self.assertEqual(next_window(date(2026, 12, 18)), ("前一年度全年", date(2027, 1, 1)))
        self.assertEqual(next_window(date(2027, 6, 10)), ("第二季", date(2027, 7, 1)))


if __name__ == "__main__":
    unittest.main()
