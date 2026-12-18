// 「重新整理」按鈕：請 GitHub 馬上跑一次股價排程（daily-stock）。
// 櫃買中心擋 Cloudflare 的連線，GitHub 連得到，所以由 GitHub 抓資料、更新網站。
// 需要 Cloudflare 密鑰 GITHUB_TOKEN（只給這個 repo 的 Actions 讀寫權限），沒設定時回 not_configured。
// 防濫用：全站 10 分鐘最多觸發一次（KV 記錄），加上原本的每個 IP 每分鐘 10 次。

export const COOLDOWN_SECONDS = 600;
const KEY = "stock-refresh:last";

// 台北時間的日期、分鐘數、星期
export function taipeiClock(ms = Date.now()) {
  const t = new Date(ms + 8 * 36e5);
  return { day: t.toISOString().slice(0, 10), minutes: t.getUTCHours() * 60 + t.getUTCMinutes(), dow: t.getUTCDay() };
}

// 今天能不能拿到收盤價：休市、還沒收盤就不必觸發。回傳 null 表示可以觸發
export function marketBlock(clock, holidays) {
  if (clock.dow === 0 || clock.dow === 6) return "market_closed";
  if (Array.isArray(holidays) && holidays.some((h) => h && h.date === clock.day)) return "market_closed";
  if (clock.minutes < 13 * 60 + 30) return "before_close";
  return null;
}

export async function requestStockRefresh(env, loadData, now = Date.now()) {
  const clock = taipeiClock(now);
  const [stock, holidays] = await Promise.all([loadData(env, "auto_stock_5903.json"), loadData(env, "market_holidays_tw.json")]);
  const latest = Array.isArray(stock) ? stock.map((r) => r && r.date).filter(Boolean).sort().at(-1) : null;
  if (latest === clock.day) return { status: "up_to_date", latest };
  const blocked = marketBlock(clock, holidays);
  if (blocked) return { status: blocked, latest };

  const last = Number(await env.COUNTER.get(KEY)) || 0;
  const wait = Math.ceil((last + COOLDOWN_SECONDS * 1000 - now) / 1000);
  if (wait > 0) return { status: "cooldown", retry_after: wait, latest };
  if (!env.GITHUB_TOKEN || !env.GITHUB_REPO) return { status: "not_configured", latest };

  const res = await fetch(`https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/stock.yml/dispatches`, {
    method: "POST",
    headers: {
      "Authorization": `Bearer ${env.GITHUB_TOKEN}`,
      "Accept": "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "bna-g2-agent",
      "Content-Type": "application/json"
    },
    body: JSON.stringify({ ref: "main" })
  });
  if (res.status !== 204) {
    console.log("github dispatch failed:", res.status);
    return { status: "dispatch_failed", latest };
  }
  await env.COUNTER.put(KEY, String(now), { expirationTtl: COOLDOWN_SECONDS + 60 });
  return { status: "dispatched", latest };
}
