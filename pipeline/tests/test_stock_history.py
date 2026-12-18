"""股價歷史：解析櫃買中心個股月成交表，供網頁依日期查詢開盤、收盤價。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fetch_stock_history import months, parse_month  # noqa: E402

FIELDS = ["日期", "成交仟股", "成交仟元", "開盤", "最高", "最低", "收盤", "漲跌", "筆數"]


def table(rows, fields=FIELDS):
    return {"stat": "ok", "tables": [{"fields": fields, "data": rows}]}


class ParseMonthTest(unittest.TestCase):
    def test_roc_date_and_prices(self):
        rows = parse_month(table([["115/06/10", "33", "6,196", "189.00", "189.50", "188.50", "188.50", "-0.50", "153"]]))
        self.assertEqual(rows, [{"date": "2026-06-10", "open": 189.0, "high": 189.5, "low": 188.5, "close": 188.5,
                                 "change": -0.5, "volume_lots": 33.0}])

    def test_old_volume_field_name(self):
        fields = ["日期", "成交張數"] + FIELDS[2:]
        rows = parse_month(table([["115/06/10", "1,033", "6,196", "189", "190", "188", "189", "+1.00", "1"]], fields))
        self.assertEqual(rows[0]["volume_lots"], 1033.0)
        self.assertEqual(rows[0]["change"], 1.0)

    def test_drops_impossible_rows(self):
        rows = parse_month(table([
            ["115/06/10", "1", "1", "189", "188", "187", "189", "0", "1"],   # 最高 < 收盤
            ["115/06/11", "1", "1", "--", "--", "--", "--", "0", "0"],       # 沒有成交
        ]))
        self.assertEqual(rows, [])

    def test_empty_or_changed_source(self):
        self.assertEqual(parse_month({"stat": "error"}), [])
        with self.assertRaises(RuntimeError):
            parse_month(table([], ["日期", "價格"]))

    def test_months_cross_year(self):
        self.assertEqual(list(months((2025, 11), (2026, 2))), [(2025, 11), (2025, 12), (2026, 1), (2026, 2)])


if __name__ == "__main__":
    unittest.main()
