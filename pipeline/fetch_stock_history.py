#!/usr/bin/env python3
"""全家(5903)每日開盤、最高、最低、收盤歷史，供網頁「依日期查詢股價」使用。

來源:櫃買中心個股日成交資訊(每次回傳一整個月)。只用標準函式庫。
  python pipeline/fetch_stock_history.py               # 更新本月與上個月(每日排程用)
  python pipeline/fetch_stock_history.py --from 2025-01  # 從指定月份補齊
  python pipeline/fetch_stock_history.py --input x.json  # 讀本機月表 JSON(測試用)
輸出 data/stock_history_5903.json,依日期排序,同一天以新抓的資料為準。
"""
import argparse, json, os, sys, time, urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock"
CODE = "5903"
TPE = timezone(timedelta(hours=8))
FIELDS = {"date": "日期", "lots": ("成交仟股", "成交張數"), "open": "開盤", "high": "最高", "low": "最低", "close": "收盤", "change": "漲跌"}


def load(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)


def fetch_month(year, month):
    url = f"{URL}?code={CODE}&date={year}/{month:02d}/01&response=json"
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "bna-emi-g2-tp-pipeline (course project)"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))


def num(value):
    try:
        return float(str(value).replace(",", "").replace("+", "").strip())
    except ValueError:
        return None


def parse_month(payload):
    """月表 JSON → 通過檢查的每日紀錄。欄位名稱變了就丟出錯誤,不要默默寫錯資料。"""
    t = (payload or {}).get("tables", [None])[0]
    if payload.get("stat") != "ok" or not t or not isinstance(t.get("data"), list):
        return []
    names = [str(f).replace(" ", "") for f in t["fields"]]
    try:
        i = {k: next(names.index(n) for n in (v if isinstance(v, tuple) else (v,)) if n in names) for k, v in FIELDS.items()}
    except StopIteration:
        raise RuntimeError("tpex fields changed: " + ",".join(names))
    out = []
    for row in t["data"]:
        y, m, d = (int(x) for x in str(row[i["date"]]).split("/"))  # 民國年 115/12/17
        rec = {"date": f"{y + 1911}-{m:02d}-{d:02d}", "open": num(row[i["open"]]), "high": num(row[i["high"]]),
               "low": num(row[i["low"]]), "close": num(row[i["close"]]), "change": num(row[i["change"]]),
               "volume_lots": num(row[i["lots"]])}
        p = [rec["open"], rec["high"], rec["low"], rec["close"]]
        if all(v and v > 0 for v in p) and rec["low"] <= min(rec["open"], rec["close"]) and rec["high"] >= max(rec["open"], rec["close"]):
            out.append(rec)
    return out


def months(start, end):
    y, m = start
    while (y, m) <= end:
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start", help="起始月份 YYYY-MM;省略時更新本月與上個月")
    ap.add_argument("--input", help="改讀本機月表 JSON(測試用)")
    ap.add_argument("--data-dir", default=os.path.join(ROOT, "data"))
    args = ap.parse_args()

    path = os.path.join(args.data_dir, "stock_history_5903.json")
    now = datetime.now(TPE)
    if args.input:
        new = parse_month(load(args.input, {}))
    else:
        end = (now.year, now.month)
        start = tuple(int(x) for x in args.start.split("-")) if args.start else ((end[0] - 1, 12) if end[1] == 1 else (end[0], end[1] - 1))
        new = []
        for y, m in months(start, end):
            new += parse_month(fetch_month(y, m))
            time.sleep(1)  # 別對櫃買中心連續猛打
    today = now.strftime("%Y-%m-%d")
    by_date = {r["date"]: r for r in load(path, [])}
    before = dict(by_date)
    by_date.update({r["date"]: r for r in new if r["date"] <= today})
    if by_date == before:
        print("stock_history: no change", len(by_date))
        return 0
    save(path, sorted(by_date.values(), key=lambda r: r["date"]))
    print("stock_history: saved", len(by_date), "days, latest", max(by_date))
    return 0


if __name__ == "__main__":
    sys.exit(main())
