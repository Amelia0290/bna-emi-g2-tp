"""新聞管線共用函式（PRD 附錄 E.7.2、E.7.3、E.7.7、F）。

只把網頁內文暫存在記憶體中做查核與擷取，不寫入任何檔案（PRD 8.2、T57）。
"""
import hashlib
import json
import os
import re
import time
import urllib.robotparser
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "pipeline" / "config"
DATA = ROOT / "data"
REPORTS = ROOT / "reports"
TAIPEI = timezone(timedelta(hours=8))
FM = "全家便利商店"
GRADE_ORDER = {"A": 0, "B": 1, "C": 2}
VERSIONS = {
    "search_version": "1.0", "source_grading_version": "1.0", "media_whitelist_version": "1.0",
    "cross_validation_version": "1.0", "extraction_version": "1.0", "topics_version": "2.0",
    "event_merge_version": "1.2", "source_verification_version": "1.1", "fact_check_version": "1.1",
    "exclusion_version": "1.0", "model_config_version": "1.0", "prompt_version": "1.0",
    "framework_version": "1.0", "trend_version": "1.1", "schema_version": "1.0",
    "pipeline_version": "1.0", "palette_version": "1.1", "competitor_schedule_version": "1.0",
    "pending_version": "1.0", "relevance_version": "1.0",
}
CAUSAL_WORDS = ["因為", "導致", "造成", "使得", "促使", "所以", "歸因於"]


# ---------- 時間與檔案 ----------
def now_tw():
    return datetime.now(TAIPEI)


def iso(dt):
    return dt.astimezone(TAIPEI).isoformat(timespec="seconds")


def parse_dt(text):
    """解析 ISO 或 RSS 日期，回傳台灣時區 datetime；失敗回 None。"""
    if not text:
        return None
    if isinstance(text, datetime):
        return text.astimezone(TAIPEI) if text.tzinfo else text.replace(tzinfo=TAIPEI)
    s = str(text).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(TAIPEI) if dt.tzinfo else dt.replace(tzinfo=TAIPEI)
    except ValueError:
        pass
    from email.utils import parsedate_to_datetime
    try:
        dt = parsedate_to_datetime(s)
        return dt.astimezone(TAIPEI) if dt.tzinfo else dt.replace(tzinfo=TAIPEI)
    except (TypeError, ValueError):
        return None


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


def write_json(path, value):
    """先寫暫存檔再改名，避免寫到一半中斷（E.6）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(value, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def config(name):
    return load_json(CONFIG / name, None)


def new_report_path(as_of):
    """reports/YYYY-MM-DD_NN.json，同一天流水號加一，不覆蓋（E.7.6、T48）。"""
    REPORTS.mkdir(parents=True, exist_ok=True)
    for n in range(1, 100):
        p = REPORTS / f"{as_of}_{n:02d}.json"
        if not p.exists():
            return p
    raise RuntimeError("too many runs today")


def write_report(path, report):
    """寫入本次報告，並重建 reports/index.json 供網頁列出歷次報告。舊報告不改動。"""
    write_json(path, report)
    rebuild_report_index()


def rebuild_report_index():
    runs, last_by_job = [], {}
    files = []
    for p in REPORTS.glob("????-??-??_??.json"):
        r = load_json(p, None)
        if isinstance(r, dict):
            files.append((r.get("generated_at") or "", p.stem, r))
    for gen, run_id, r in sorted(files):
        job = r.get("job")
        covered = r.get("covered") or r.get("period")
        derived = False
        # 早期報告的 covered.from 誤記成本次時間：網頁改以同一工作上一次報告的時間推算，不改動原報告檔
        if covered and covered.get("from") and covered.get("from") == covered.get("to"):
            covered, derived = {"from": last_by_job.get(job), "to": covered["to"]}, True
        if job and gen:
            last_by_job[job] = gen
        new_ids = r.get("new_ids")
        if new_ids is None:
            new_ids = [i for j in (r.get("jobs") or {}).values() for i in (j.get("new_ids") or [])]
        q = r.get("quality") or {}
        warnings = r.get("warnings") or []
        runs.append({"run_id": run_id, "job": job, "generated_at": gen or None, "as_of": r.get("as_of") or gen[:10] or None,
                     "covered": covered, "covered_derived": derived, "new_count": len(new_ids),
                     "status": q.get("job_status") or ("stopped" if any(str(w).startswith("stopped") for w in warnings)
                                                       else "ok"),
                     "warnings": len(warnings)})
    runs.sort(key=lambda x: (x["generated_at"] or "", x["run_id"]), reverse=True)
    write_json(REPORTS / "index.json", {"schema_version": "1.0", "runs": runs})


# ---------- 文字比對 ----------
_MEDIA_TAIL = re.compile(r"\s*[|｜\-－—–]\s*[^|｜\-－—–]{1,20}$")


def norm_title(title):
    t = _MEDIA_TAIL.sub("", str(title or ""))
    t = re.sub(r"[\s\W_]+", "", t, flags=re.UNICODE)
    return t.lower()


def bigrams(text):
    t = norm_title(text)
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) > 1 else {t}


def similarity(a, b):
    x, y = bigrams(a), bigrams(b)
    if not x or not y:
        return 0.0
    return len(x & y) / len(x | y)


def fingerprint(title):
    return hashlib.sha256(norm_title(title).encode("utf-8")).hexdigest()[:16]


# ---------- 媒體分級（V2、T43） ----------
def host_of(url):
    return (urlparse(url or "").hostname or "").lower()


def grade_for_host(host, grades):
    """取最長相符網域。回傳 (grade, 媒體名稱)；不在白名單回 ('unlisted', None)。"""
    best = None
    for grade in ("A", "B", "C", "D"):
        for entry in grades.get(grade, []):
            if entry.get("pending_domain_verification"):
                continue
            for d in entry.get("domains", []):
                if host == d or host.endswith("." + d):
                    if best is None or len(d) > len(best[2]):
                        best = (grade, entry["name"], d)
    if best is None:
        return "unlisted", None
    return best[0], best[1]


# ---------- 抓取（遵守 robots.txt、每網域間隔、重試） ----------
class Fetcher:
    def __init__(self, settings, session=None):
        import requests
        self.requests = requests
        self.session = session or requests.Session()
        self.ua = settings["http"]["user_agent"]
        self.timeout = settings["verification"]["http_timeout_seconds"]
        self.retries = settings["http"]["retries"]
        self.gap = settings["verification"]["domain_rate_limit_seconds"]
        self.last_hit = {}
        self.robots = {}

    def _wait(self, host):
        t = self.last_hit.get(host)
        if t is not None:
            delay = self.gap - (time.monotonic() - t)
            if delay > 0:
                time.sleep(delay)
        self.last_hit[host] = time.monotonic()

    def allowed(self, url):
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self.robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = self.get(base + "/robots.txt", check_robots=False)
                rp.parse(r.text.splitlines() if r is not None and r.status_code == 200 else [])
            except Exception:
                rp.parse([])
            self.robots[base] = rp
        return self.robots[base].can_fetch(self.ua, url)

    def get(self, url, check_robots=True):
        """回傳 requests.Response；逾時或連線錯誤重試 2 次（共 3 次），仍失敗丟出 TimeoutError/ConnectionError。"""
        if check_robots and not self.allowed(url):
            raise PermissionError("robots_disallow")
        last = None
        for attempt in range(self.retries + 1):
            self._wait(host_of(url))
            try:
                return self.session.get(url, headers={"User-Agent": self.ua}, timeout=self.timeout, allow_redirects=True)
            except self.requests.Timeout as e:
                last = TimeoutError(str(e))
            except self.requests.RequestException as e:
                last = ConnectionError(str(e))
            time.sleep(2 * (attempt + 1))
        raise last


# ---------- 頁面解析 ----------
class _PageParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "nav", "footer", "header", "aside", "form"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.title = ""
        self._in_title = False
        self._skip = 0
        self._in_p = 0
        self.paragraphs = []
        self._buf = []
        self.password_inputs = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            if key and a.get("content"):
                self.meta.setdefault(key, a["content"])
        elif tag == "title":
            self._in_title = True
        elif tag in self.SKIP:
            self._skip += 1
        elif tag == "p":
            self._in_p += 1
            self._buf = []
        elif tag == "input" and (a.get("type") or "").lower() == "password":
            self.password_inputs += 1
        elif tag == "time" and a.get("datetime"):
            self.meta.setdefault("time:datetime", a["datetime"])

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag == "p" and self._in_p:
            self._in_p -= 1
            text = "".join(self._buf).strip()
            if text and not self._skip:
                self.paragraphs.append(text)
            self._buf = []

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._in_p and not self._skip:
            self._buf.append(data)


PAYWALL_HINTS = ["訂閱後閱讀", "付費會員", "請先登入", "登入後閱讀", "成為會員即可閱讀", "本文為付費"]
ERROR_HINTS = ["找不到頁面", "頁面不存在", "404 not found", "page not found", "網頁已移除", "文章已下架"]
MIN_BODY_CHARS = 120


def parse_page(html):
    p = _PageParser()
    p.feed(html)
    body = "\n".join(x for x in p.paragraphs if len(x) >= 8)
    title = p.meta.get("og:title") or p.title.strip()
    published = (p.meta.get("article:published_time") or p.meta.get("og:article:published_time")
                 or p.meta.get("pubdate") or p.meta.get("publishdate") or p.meta.get("date")
                 or p.meta.get("datepublished") or p.meta.get("time:datetime"))
    return {"title": title, "published": published, "body": body, "password_inputs": p.password_inputs}


# ---------- 企業關聯（V5、T42） ----------
def target_terms(settings, company):
    if company == FM:
        rel = settings["news"]["relevance"]
        return rel["strong_terms"], rel["weak_terms"], rel["noise_hint_terms"]
    terms = [q.split()[0] for q in settings["competitor"]["queries"][company]]
    return terms, [], []


CONTEXT_TERMS = ["超商", "便利商店", "門市", "店舖", "鮮食", "FamilyMart", "集點", "會員", "5903", "零售"]


def _strip_noise(text, noise):
    for n in noise:
        text = text.replace(n, "")
    return text


def title_noise(title, settings, company):
    """標題初篩：只有去掉雜訊提示詞後不再提到目標企業時，才判定為明確雜訊。"""
    strong, weak, noise = target_terms(settings, company)
    t = _strip_noise(str(title), noise).lower()
    return not any(term.lower() in t for term in strong + weak)


def relevant(text, settings, company):
    """V5：依可讀內文判斷。強關聯詞直接成立；弱關聯詞須搭配零售語境。"""
    strong, weak, noise = target_terms(settings, company)
    t = _strip_noise(text, noise)
    low = t.lower()
    if any(s.lower() in low for s in strong):
        return True
    if any(w.lower() in low for w in weak):
        return any(c.lower() in low for c in CONTEXT_TERMS)
    return False


# ---------- 來源查核 V1～V5 ----------
def check_source(item, fetcher, grades, settings, company):
    """回傳 dict：outcome = pass | noise | exclude，含 checks、reason、body（只在記憶體）。"""
    checks = {"V1": None, "V2": None, "V3": None, "V4": None, "V5": None}
    out = {"checks": checks, "access": None, "body": None, "page_title": None, "reason": None}

    def exclude(reason, check=None):
        if check:
            checks[check] = "fail"
        out.update(outcome="exclude", reason=reason)
        return out

    url = item.get("url") or ""
    if not url.startswith(("http://", "https://")):
        return exclude("unresolved_url", "V1")
    try:
        res = fetcher.get(url)
    except PermissionError:
        out["access"] = "unreadable"
        return exclude("content_unavailable", "V1")
    except TimeoutError:
        return exclude("timeout", "V1")
    except Exception:
        return exclude("unresolved_url", "V1")

    final = res.url or url
    if res.status_code != 200:
        return exclude("not_public", "V1")
    res.encoding = res.apparent_encoding if not res.encoding or res.encoding.lower() == "iso-8859-1" else res.encoding
    page = parse_page(res.text)
    low = (page["title"] + "\n" + page["body"][:400]).lower()
    if page["password_inputs"] or any(h.lower() in res.text.lower() for h in PAYWALL_HINTS):
        out["access"] = "partial"
        return exclude("content_unavailable", "V1")
    if any(h in low for h in ERROR_HINTS) or len(page["body"]) < MIN_BODY_CHARS:
        out["access"] = "unreadable"
        return exclude("content_unavailable", "V1")
    checks["V1"] = "pass"
    out["access"] = "open"

    grade, media = grade_for_host(host_of(final), grades)
    if grade not in ("A", "B", "C") or media != item.get("media"):
        return exclude("domain_mismatch", "V2")
    checks["V2"] = "pass"

    if similarity(page["title"], item.get("title")) < settings["verification"]["title_similarity_min"]:
        return exclude("title_mismatch", "V3")
    checks["V3"] = "pass"

    page_dt, rss_dt = parse_dt(page["published"]), parse_dt(item.get("published_at"))
    if page_dt and rss_dt:
        if abs((page_dt - rss_dt).total_seconds()) > settings["verification"]["date_tolerance_days"] * 86400:
            return exclude("date_mismatch", "V4")
        checks["V4"] = "pass"

    if not relevant(page["title"] + "\n" + page["body"], settings, company):
        checks["V5"] = "fail"
        out.update(outcome="noise")
        return out
    checks["V5"] = "pass"
    out.update(outcome="pass", body=page["body"], page_title=page["title"], final_url=final, grade=grade,
               wire_origin=wire_origin(page["body"], item.get("media")), sketch=body_sketch(page["body"]))
    return out


# ---------- 證據核對（不存內文：只留雜湊草圖與轉載標記） ----------
WIRE = re.compile(r"[（(]\s*(中央社)[^）)]{0,30}[）)]")
CAUSAL_WORDS_EXTRA = ["推升", "帶動"]
CAUSAL_EN = re.compile(r"\b(because|due to|caused?|causing|led to|leads to|drove|driven by|resulted in|thanks to)\b", re.I)


def number_in_text(value, text):
    """AI 給的數字必須出現在原文（123456、123,456、小數去尾零）；找不到就不採用（AI 不是證據）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    cands = {str(value), f"{value:,}"}
    if isinstance(value, float):
        if value.is_integer():
            cands |= {str(int(value)), f"{int(value):,}"}
        cands.add(("%f" % value).rstrip("0").rstrip("."))
    plain = (text or "").replace("，", ",")
    return any(c in plain for c in cands)


def wire_origin(body, media):
    """內文開頭寫著「（中央社記者…電）」且媒體不是中央社 → 轉載中央社稿件，不算獨立來源（V9）。"""
    m = WIRE.search((body or "")[:400])
    return m.group(1) if m and m.group(1) != media else None


def body_sketch(text, k=5, n=48):
    """內文 5 字元片段的 minhash 草圖，只用來判斷是否為同一篇稿件的轉載；無法還原內文。"""
    t = re.sub(r"\s+", "", text or "")
    grams = {t[i:i + k] for i in range(max(len(t) - k + 1, 1))}
    return [min(int(hashlib.md5(f"{s}:{g}".encode()).hexdigest()[:8], 16) for g in grams) for s in range(n)]


# 草圖相似度門檻：2026-12-17 實測同一篇稿件刊在聯合新聞網與經濟日報為 0.54（頁面其他文字不同），
# 各自採訪的報導很少超過一半；根據同一新聞稿改寫者本來也不算獨立來源。
SAME_COPY_MIN = 0.5


def sketch_similarity(a, b):
    return sum(x == y for x, y in zip(a, b)) / len(a) if a and b and len(a) == len(b) else 0.0


def has_causal_word(text):
    t = str(text)
    return any(w in t for w in CAUSAL_WORDS + CAUSAL_WORDS_EXTRA) or bool(CAUSAL_EN.search(t))
