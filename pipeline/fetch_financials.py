"""季度財報每日檢查（PRD E.7.8）。只用 Python 標準函式庫，不需要金鑰。"""
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENDPOINT = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ci"
COMPANY = "5903"
KEYS = ("revenue", "cost", "gross_profit", "operating_income")
STORE = ROOT / "data" / "auto_financials_5903.json"
QUARANTINE = ROOT / "data" / "auto_financials_quarantine.json"
TAIPEI = timezone(timedelta(hours=8))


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


def main():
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
