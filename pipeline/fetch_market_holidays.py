#!/usr/bin/env python3
"""台股休市日,供網頁「依日期查詢股價」標註休市日。只用標準函式庫。

來源:
  1. 臺灣證券交易所「市場開休市日期」年度公告(國定假日、春節前後無交易日)。
  2. pipeline/config/market_closures_extra.json:年度公告沒有的臨時休市(例如颱風),
     依證交所當時公告人工補登,每筆附來源。
  python pipeline/fetch_market_holidays.py                 # 更新今年與明年
  python pipeline/fetch_market_holidays.py --years 2024 2025 2026
輸出 data/market_holidays_tw.json。
"""
import argparse, json, os, re, sys, time, urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
URL = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule"
PAGE = "https://www.twse.com.tw/zh/trading/holiday.html"
TPE = timezone(timedelta(hours=8))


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


def fetch_year(year):
    url = f"{URL}?date={year}0101&response=json"
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "bna-emi-g2-tp-pipeline (course project)"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))


def parse_year(payload):
    """年度公告 → 休市日。公告裡的「開始交易日」「最後交易日」是有交易的日子,要排除。"""
    if (payload or {}).get("stat") != "ok" or not isinstance(payload.get("data"), list):
        return []
    fields = payload.get("fields") or []
    if fields[:2] != ["日期", "名稱"]:
        raise RuntimeError("twse fields changed: " + ",".join(map(str, fields)))
    out = []
    for row in payload["data"]:
        day, name = str(row[0]).strip(), str(row[1]).strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or "交易日" in name:
            continue
        note = re.sub(r"(?:<br\s*/?>|\s)+", " ", str(row[2]) if len(row) > 2 else "").strip()
        out.append({"date": day, "name": name, "note": note, "source": "臺灣證券交易所市場開休市日期", "source_url": PAGE})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", nargs="*", type=int, help="要更新的年份;省略時為今年與明年")
    ap.add_argument("--data-dir", default=os.path.join(ROOT, "data"))
    args = ap.parse_args()

    path = os.path.join(args.data_dir, "market_holidays_tw.json")
    year = datetime.now(TPE).year
    years = args.years or [year, year + 1]
    by_date = {r["date"]: r for r in load(path, [])}
    before = dict(by_date)
    for y in years:
        rows = parse_year(fetch_year(y))
        if rows:  # 明年的公告可能還沒出來:查不到就保留原資料
            by_date = {d: r for d, r in by_date.items() if not (d.startswith(f"{y}-") and r.get("source_url") == PAGE)}
            by_date.update({r["date"]: r for r in rows})
        time.sleep(1)
    for r in load(os.path.join(ROOT, "pipeline", "config", "market_closures_extra.json"), []):
        by_date[r["date"]] = r
    if by_date == before:
        print("market_holidays: no change", len(by_date))
        return 0
    save(path, sorted(by_date.values(), key=lambda r: r["date"]))
    print("market_holidays: saved", len(by_date))
    return 0


if __name__ == "__main__":
    sys.exit(main())
