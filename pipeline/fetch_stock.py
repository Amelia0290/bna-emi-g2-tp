#!/usr/bin/env python3
"""抓全家(5903)當日收盤行情。規格:PRD E.7.1、E.7.7(S1 到 S6)。只用標準函式庫。"""
import argparse, json, os, sys, time, urllib.request
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
CODE, MAX_JUMP = "5903", 0.10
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


def fetch():
    for attempt in range(3):
        try:
            req = urllib.request.Request(URL, headers={"User-Agent": "bna-emi-g2-tp-pipeline (course project)"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


def num(value):
    try:
        return float(str(value).replace(",", "").replace("+", "").strip())
    except ValueError:
        return None


def parse(row, m):
    d = str(row[m["date"]])  # 民國年 1151216
    rec = {"date": date(int(d[:-4]) + 1911, int(d[-4:-2]), int(d[-2:])).isoformat()}
    for key in ("open", "high", "low", "close", "change", "volume_shares", "turnover_twd",
                "next_reference_price"):
        rec[key] = num(row.get(m[key]))
    return rec


def previous_weekday(day):
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def check(rec, last):
    """回傳 (各項結果, 隔離原因)。"""
    day = date.fromisoformat(rec["date"])
    o, h, l, c = (rec[k] for k in ("open", "high", "low", "close"))
    checks, reasons = {"S1": "pass"}, []

    def mark(key, ok, reason):
        checks[key] = None if ok is None else ("pass" if ok else "fail")
        if ok is False:
            reasons.append(reason)

    mark("S2", day.weekday() < 5 and (not last or rec["date"] > last["date"]), "date_invalid")
    mark("S3", all(v is not None and v > 0 for v in (o, h, l, c)) and l <= min(o, c) and h >= max(o, c), "ohlc_invalid")
    # S4、S5 只和「前一個平日」的紀錄比較;中間有缺日就記 null,避免之後每天都被誤擋
    prev = last if last and last["date"] == previous_weekday(day).isoformat() else None
    base = (prev.get("next_reference_price") or prev["close"]) if prev else None  # 除權息日用次日參考價
    mark("S4", None if not prev or c is None else abs(c / base - 1) <= MAX_JUMP + 1e-9, "price_jump")
    mark("S5", None if not prev or c is None or rec["change"] is None
         else abs((c - base) - rec["change"]) <= 0.01, "change_mismatch")
    mark("S6", all(v is not None and v >= 0 for v in (rec["volume_shares"], rec["turnover_twd"])), "volume_invalid")
    return checks, reasons


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", help="改讀本機 JSON 檔(測試用)")
    ap.add_argument("--data-dir", default=os.path.join(ROOT, "data"))
    args = ap.parse_args()

    m = load(os.path.join(ROOT, "pipeline", "config", "stock_field_map.json"), None)
    rows = load(args.input, []) if args.input else fetch()
    row = next((r for r in rows if r.get(m["code"]) == CODE), None)
    if row is None:
        print("stock_status: not_found")
        return 0

    path = os.path.join(args.data_dir, "auto_stock_5903.json")
    history = sorted(load(path, []), key=lambda r: r["date"])
    rec = parse(row, m)
    if any(r["date"] == rec["date"] for r in history):
        print("stock_status: no_new_trading_day", rec["date"])
        return 0

    checks, reasons = check(rec, history[-1] if history else None)
    rec.update(source="櫃買中心開放資料", source_url=URL, grade="A",
               verification={"status": "quarantined" if reasons else "verified", "checks": checks},
               fetched_at=datetime.now(TPE).isoformat(timespec="seconds"))
    if reasons:
        qpath = os.path.join(args.data_dir, "auto_stock_quarantine.json")
        bad = [r for r in load(qpath, []) if r["date"] != rec["date"]]
        rec["quarantine_reason"] = reasons
        save(qpath, bad + [rec])
        print("stock_status: quarantined", rec["date"], reasons)
        return 0
    save(path, history + [rec])
    print("stock_status: verified", rec["date"], rec["close"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
