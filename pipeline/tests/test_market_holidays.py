"""台股休市日：解析證交所「市場開休市日期」年度公告。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fetch_market_holidays import parse_year  # noqa: E402


def payload(rows, fields=("日期", "名稱", "說明")):
    return {"stat": "ok", "fields": list(fields), "data": rows}


class ParseYearTest(unittest.TestCase):
    def test_keeps_holidays_and_drops_trading_days(self):
        rows = parse_year(payload([
            ["2026-01-01", "中華民國開國紀念日", "依規定放假1日。"],
            ["2026-01-02", "國曆新年開始交易日", "國曆新年開始交易。"],
            ["2026-02-11", "農曆春節前最後交易日", ""],
            ["2026-02-12", "市場無交易，僅辦理結算交割作業", ""],
        ]))
        self.assertEqual([r["date"] for r in rows], ["2026-01-01", "2026-02-12"])
        self.assertEqual(rows[0]["name"], "中華民國開國紀念日")

    def test_cleans_html_breaks_in_note(self):
        rows = parse_year(payload([["2024-02-13", "農曆春節", "補假2日。<br><br>說明<br>"]]))
        self.assertEqual(rows[0]["note"], "補假2日。 說明")

    def test_not_published_or_changed(self):
        self.assertEqual(parse_year({"stat": "查詢日期大於可查詢最大日期"}), [])
        with self.assertRaises(RuntimeError):
            parse_year(payload([], ("Date", "Name")))


if __name__ == "__main__":
    unittest.main()
