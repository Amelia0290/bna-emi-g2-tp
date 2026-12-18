"""季度財報每日檢查（PRD E.7.8）。只用 Python 標準函式庫，不需要金鑰。"""
import json
import os
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENDPOINT = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ci"
COMPANY = "5903"
KEYS = ("revenue", "cost", "gross_profit", "operating_income")
STORE = ROOT / "data" / "auto_financials_5903.json"
QUARANTINE = ROOT / "data" / "auto_financials_quarantine.json"
TAIPEI = timezone(timedelta(hours=8))

# 台灣上市櫃公司財報公告期間（證券交易法第 36 條）：季末隔天起，到法定最晚公告日。
# 年度財報 3/31；第一季 5/15；第二季 8/14；第三季 11/14。
# 期限後多查 GRACE_DAYS 天：櫃買中心開放資料可能比公開資訊觀測站晚出現（延遲天數未實測）。
WINDOWS = (
    ((1, 1), (3, 31), "前一年度全年"),
    ((4, 1), (5, 15), "第一季"),
    ((7, 1), (8, 14), "第二季"),
    ((10, 1), (11, 14), "第三季"),
)
GRACE_DAYS = 7


def reporting_window(day):
    """day 在公告期間內時回傳 (名稱, 開始日, 最後檢查日)，否則回傳 None。"""
    for (sm, sd), (em, ed), label in WINDOWS:
        start, end = date(day.year, sm, sd), date(day.year, em, ed) + timedelta(days=GRACE_DAYS)
        if start <= day <= end:
            return label, start, end
    return None


def next_window(day):
    """下一個公告期間的 (名稱, 開始日)。"""
    for year in (day.year, day.year + 1):
        for (sm, sd), _, label in WINDOWS:
            if date(year, sm, sd) > day:
                return label, date(year, sm, sd)


def fetch():
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(ENDPOINT, headers={"User-Agent": "bna-data-bot", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as res:
                return json.loads(res.read().decode("utf-8-sig"))
        except Exception as error:  # 網路或格式錯誤都重試
            last = error
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"fetch failed: {last}")


def amount(text):
    return int(round(float(str(text).replace(",", ""))))


def process(response, store, fields, now):
    """回傳 (status, 新的 store, 隔離紀錄或 None)。status 值依 PRD financial_status。"""
    matches = [r for r in response if str(r.get(fields["code"], "")).strip() == COMPANY]
    if not matches:
        return "not_found", store, None
    row = matches[0]
    checks = {"F1": "pass", "F2": "pass", "F3": "pass", "F4": "pass"}

    def reject(check, reason):
        checks[check] = "fail"
        return "quarantined", store, {"reason": reason, "checks": checks, "raw": row, "fetched_at": now}

    try:
        year = int(row[fields["year"]]) + 1911
        season = int(row[fields["season"]])
        ytd = {k: amount(row[fields[k]]) for k in KEYS}
    except (KeyError, ValueError, TypeError) as error:
        return reject("F2", f"欄位缺漏或無法解析: {error}")
    if season not in (1, 2, 3, 4) or ytd["revenue"] <= 0:
        return reject("F2", "季別或營業收入不合理")
    if abs(ytd["revenue"] - ytd["cost"] - ytd["gross_profit"]) > 1:
        return reject("F3", "營業收入 - 營業成本 != 營業毛利")

    period = f"{year}Q{season}"
    existing = next((r for r in store if r["period"] == period), None)
    if existing and existing["ytd"] == ytd:
        return "no_new_quarter", store, None

    if season == 1:
        single = dict(ytd)
    else:
        prev = next((r for r in store if r["period"] == f"{year}Q{season - 1}"), None)
        single = {k: ytd[k] - prev["ytd"][k] for k in KEYS} if prev else {k: None for k in KEYS}

    history = list(existing.get("history", [])) if existing else []
    if existing:  # F4：同一期數值不同，舊值保留
        history.append({"ytd": existing["ytd"], "single": existing["single"],
                        "note": f"{now[:10]} 櫃買中心數值與原紀錄不同"})
    record = {
        "period": period, "year": year, "season": season, "unit": fields["amount_unit"], "basis": "合併,IFRS",
        "ytd": ytd, "single": single,
        "single_data_type": "直接引用" if season == 1 else "公式計算",
        "restated": bool(existing), "history": history,
        "source_name": "櫃買中心開放資料", "source_url": ENDPOINT, "grade": "A",
        "verification": {"status": "verified", "checks": checks},
        "fetched_at": now,
    }
    rest = [r for r in store if r["period"] != period]
    return "verified", sorted(rest + [record], key=lambda r: (r["year"], r["season"])), None


def write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main(argv=None):
    force = "--force" in (sys.argv[1:] if argv is None else argv)
    today = datetime.now(TAIPEI).date()
    window = reporting_window(today)
    if not window and not force:
        label, start = next_window(today)
        print(f"financial_status: skipped (不在財報公告期間；下一次從 {start} 開始，{label}財報)")
        return 0
    if window:
        print(f"財報公告期間：{window[0]}財報，{window[1]} 至 {window[2]}（含 {GRACE_DAYS} 天緩衝）")
    fields = json.loads((ROOT / "pipeline" / "config" / "financial_field_map.json").read_text(encoding="utf-8"))
    store = json.loads(STORE.read_text(encoding="utf-8"))
    now = datetime.now(TAIPEI).isoformat(timespec="seconds")
    try:
        response = fetch()
    except RuntimeError as error:
        print(f"financial_status: error ({error})")
        return 1
    status, updated, rejected = process(response, store, fields, now)
    print(f"financial_status: {status}")
    if status == "verified":
        write(STORE, updated)
    if rejected:
        old = json.loads(QUARANTINE.read_text(encoding="utf-8")) if QUARANTINE.exists() else []
        write(QUARANTINE, old + [rejected])
        print(rejected["reason"])
    return 0 if status in ("verified", "no_new_quarter") else 1


if __name__ == "__main__":
    sys.exit(main())
