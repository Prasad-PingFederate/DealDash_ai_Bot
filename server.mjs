import http from "node:http";
import { readFileSync, existsSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { buildPlan, getAffiliateTag, hasFreshPrice, shouldCapture } from "./src/lib/social-engine.mjs";

const HOST = "0.0.0.0";
const PORT = Number(process.env.PORT) || 3000;
const MODULE_DIR = dirname(fileURLToPath(import.meta.url));
const ROOT = existsSync(resolve(process.cwd(), "data")) ? process.cwd() : MODULE_DIR;

function readJson(relPath, fallback) {
  const full = resolve(ROOT, relPath);
  if (!existsSync(full)) return fallback;
  try {
    return JSON.parse(readFileSync(full, "utf8"));
  } catch {
    return fallback;
  }
}

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatInr(amount) {
  const num = Number(amount);
  if (!Number.isFinite(num) || num <= 0) return "—";
  return `₹${Math.round(num).toLocaleString("en-IN")}`;
}

function estimateCommissionRate(deal) {
  const cat = String(deal?.category || "").toLowerCase();
  const title = String(deal?.title || "").toLowerCase();
  const blob = `${cat} ${title}`;
  // Aligned with dealbot/commission_config.json (exclusions -> 0, audio/electronics -> 1.5%, default -> 3%)
  if (/(gift card|gift voucher|e-gift|gold coin|silver coin|bullion|recharge|bill payment)/.test(blob)) {
    return 0;
  }
  if (/(beauty|fashion|apparel|clothing|shoe|shoes|footwear|sneaker|watch|luggage|handbag|serum|shampoo|lipstick|kurta|jeans|shirt|grooming)/.test(blob)) {
    return 0.08;
  }
  if (/(home|kitchen|cookware|mixer|grinder|fan|kettle|iron|cooker|appliance|toy|baby|kids|furniture|bedsheet)/.test(blob)) {
    return 0.06;
  }
  if (/(grocery|gourmet|pantry|coffee|tea|oil|detergent|personal care|soap|fmcg|almond|ghee|book)/.test(blob)) {
    return 0.05;
  }
  if (/(fitness|sport)/.test(blob)) {
    return 0.04;
  }
  if (/(electronics|audio|headphone|earbud|speaker|soundbar|smartwatch|camera|laptop|computer|mobile|smartphone)/.test(blob)) {
    return 0.015;
  }
  return 0.03;
}

function estimateCommissionInr(deal) {
  const price = Number(deal?.effective_price || deal?.current_price || 0);
  if (!Number.isFinite(price) || price <= 0) return 0;
  const rate = estimateCommissionRate(deal);
  if (rate <= 0) return 0;
  return Math.round(Math.min(price * rate, 1500) * 100) / 100;
}

function buildShareCopy(deal) {
  const title = String(deal?.title || "Amazon Deal").slice(0, 90);
  const disc = deal?.effective_discount_pct || deal?.discount_pct || 0;
  const priceLine = deal && hasFreshPrice(deal)
    ? `💰 Deal Price: ${formatInr(deal.effective_price)}${disc ? ` (${disc}% OFF)` : ""}`
    : "👉 Check today's price on Amazon";
  const asin = String(deal?.asin || "").trim().toUpperCase();
  const rawAff = String(deal?.affiliate_url || "").trim();
  const isNonAmazon = Boolean(rawAff) && !/amazon\.|amzn\./i.test(rawAff);
  const tag = getAffiliateTag();
  const link = isNonAmazon
    ? rawAff
    : asin && asin.length === 10
      ? `https://www.amazon.in/dp/${asin}?tag=${encodeURIComponent(tag)}&linkCode=ll1&ascsubtag=bb-manual`
      : "https://bharatbazaro.com/deals.html";
  const page = !isNonAmazon && asin && asin.length === 10
    ? `https://bharatbazaro.com/deal/${asin}.html`
    : "https://bharatbazaro.com/";
  const discLine = isNonAmazon
    ? "#ad Affiliate link - prices & stock may change quickly."
    : "#ad As an Amazon Associate I earn from qualifying purchases.";
  return `🔥 ${title}\n${priceLine}\n🛒 Grab Deal: ${link}\n📊 Price History: ${page}\n${discLine}`;
}

function buildRevenueSummary(deals, payableDeals, plan) {
  const tiers = {
    "8% Beauty & Fashion": 0,
    "6% Home, Kitchen & Kids": 0,
    "5% Grocery & Daily": 0,
    "2%-4% Electronics & Audio": 0,
  };

  let totalComm = 0;
  let topComm = 0;
  let highCommCount = 0;

  for (const d of payableDeals) {
    const rate = estimateCommissionRate(d);
    const comm = estimateCommissionInr(d);
    totalComm += comm;
    if (comm > topComm) topComm = comm;

    if (rate >= 0.075) {
      tiers["8% Beauty & Fashion"] += 1;
      highCommCount += 1;
    } else if (rate >= 0.055) {
      tiers["6% Home, Kitchen & Kids"] += 1;
      highCommCount += 1;
    } else if (rate >= 0.045) {
      tiers["5% Grocery & Daily"] += 1;
      highCommCount += 1;
    } else {
      tiers["2%-4% Electronics & Audio"] += 1;
    }
  }

  const count = payableDeals.length;
  return {
    total_deals: deals.length,
    payable_deals: count,
    skipped_mobiles: plan.skippedMobiles,
    high_commission_count: highCommCount,
    high_commission_pct: count ? Math.round((highCommCount / count) * 1000) / 10 : 0,
    avg_est_commission_inr: count ? Math.round((totalComm / count) * 100) / 100 : 0,
    top_est_commission_inr: Math.round(topComm * 100) / 100,
    tier_breakdown: tiers,
  };
}

function loadSnapshot() {
  const rawDeals = readJson("data/live_deals.json", []);
  const deals = Array.isArray(rawDeals) ? rawDeals : [];
  const stats = readJson("data/stats.json", {});
  const payableDeals = deals.filter((d) => !d.expired && !d.price_spiked && shouldCapture(d));
  const plan = buildPlan(deals, new Date());
  const revenue = buildRevenueSummary(deals, payableDeals, plan);
  return { deals, payableDeals, stats, plan, revenue };
}

function renderDashboard() {
  const { deals, payableDeals, stats, plan, revenue } = loadSnapshot();
  const topDeals = [...payableDeals]
    .sort((a, b) => estimateCommissionInr(b) - estimateCommissionInr(a) || (Number(b.score) || 0) - (Number(a.score) || 0))
    .slice(0, 24);

  const tierBars = Object.entries(revenue.tier_breakdown)
    .map(([label, count]) => {
      const pct = revenue.payable_deals ? Math.round((count / revenue.payable_deals) * 100) : 0;
      return `
        <div class="tier-row">
          <div class="tier-head"><span>${escapeHtml(label)}</span><strong>${count} (${pct}%)</strong></div>
          <div class="bar"><div class="bar-fill" style="width:${pct}%"></div></div>
        </div>`;
    })
    .join("");

  const slotCards = plan.slots
    .map((slot) => {
      const d = slot.deal;
      const title = d ? escapeHtml(d.title) : "No eligible deal in queue";
      const fresh = Boolean(d) && hasFreshPrice(d);
      const price = fresh ? formatInr(d.effective_price) : d ? "Not checked" : "—";
      const disc = fresh ? d.effective_discount_pct || d.discount_pct || 0 : 0;
      const asin = d?.asin ? escapeHtml(d.asin) : "—";
      const estComm = d ? estimateCommissionInr(d) : 0;
      const ratePct = d ? Math.round(estimateCommissionRate(d) * 100) : 0;
      const shareText = d ? escapeHtml(buildShareCopy(d)) : "";
      return `
        <article class="card">
          <div class="slot-head">
            <span class="slot-name">${escapeHtml(slot.id.toUpperCase())}</span>
            <span class="slot-time">${escapeHtml(slot.when)}</span>
          </div>
          <h3>${title}</h3>
          <p class="meta">${escapeHtml(slot.blurb)}</p>
          <div class="price-row">
            <strong>${price}</strong>
            ${disc ? `<span class="disc">${escapeHtml(disc)}% OFF</span>` : ""}
            ${estComm > 0 ? `<span class="comm">Est. ₹${estComm.toFixed(0)} (${ratePct}%)</span>` : ""}
            <span class="asin">ASIN: ${asin}</span>
          </div>
          ${d ? `<button type="button" class="copy-btn" data-copy="${shareText}">Copy Share Post</button>` : ""}
        </article>`;
    })
    .join("");

  const dealRows = topDeals
    .map((d) => {
      const fresh = hasFreshPrice(d);
      const disc = d.effective_discount_pct || d.discount_pct || 0;
      const estComm = estimateCommissionInr(d);
      const ratePct = Math.round(estimateCommissionRate(d) * 100);
      const shareText = escapeHtml(buildShareCopy(d));
      return `
        <tr>
          <td>
            <div class="deal-title">${escapeHtml(d.title || "Untitled Deal")}</div>
            <div class="deal-sub">${escapeHtml(d.brand || "Amazon")} · ${escapeHtml(d.category || "General")} · ${escapeHtml(d.asin || "")}</div>
          </td>
          <td class="num"><strong>${fresh ? formatInr(d.effective_price) : "Not checked"}</strong></td>
          <td class="num muted">${fresh ? formatInr(d.mrp) : "—"}</td>
          <td class="num">${fresh ? `<span class="disc">${escapeHtml(disc)}%</span>` : "—"}</td>
          <td class="num"><span class="comm">₹${estComm.toFixed(0)}</span> <span class="deal-sub">(${ratePct}%)</span></td>
          <td class="num"><button type="button" class="copy-btn compact" data-copy="${shareText}">Copy</button></td>
        </tr>`;
    })
    .join("");

  return `<!doctype html>
<html lang="en-IN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="robots" content="noindex, nofollow, noarchive" />
  <meta name="description" content="Internal DealDash affiliate revenue, queue, and feed monitoring dashboard." />
  <title>DealDash Affiliate Bot — Revenue &amp; Feed Dashboard</title>
  <style>
    :root { color-scheme: dark; }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: #0b1120;
      color: #e2e8f0;
      line-height: 1.5;
    }
    .wrap { max-width: 1140px; margin: 0 auto; padding: 28px 20px 56px; }
    header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 12px; border-bottom: 1px solid #1e293b; padding-bottom: 16px; margin-bottom: 24px; }
    h1 { margin: 0; font-size: 1.5rem; letter-spacing: -0.02em; }
    .sub { color: #94a3b8; font-size: 0.9rem; margin: 4px 0 0; }
    .tag { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.82rem; color: #34d399; background: #064e3b66; border: 1px solid #065f46; padding: 4px 10px; border-radius: 6px; }
    .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 14px; margin-bottom: 24px; }
    .kpi { background: #111827; border: 1px solid #1e293b; border-radius: 10px; padding: 14px 16px; }
    .kpi label { display: block; font-size: 0.76rem; color: #94a3b8; text-transform: uppercase; letter-spacing: 0.04em; }
    .kpi strong { display: block; font-size: 1.45rem; margin-top: 4px; color: #f8fafc; }
    .kpi strong.green { color: #34d399; }
    h2 { font-size: 1.08rem; margin: 28px 0 12px; color: #f8fafc; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 14px; }
    .card { background: #111827; border: 1px solid #1e293b; border-radius: 10px; padding: 16px; display: flex; flex-direction: column; }
    .slot-head { display: flex; justify-content: space-between; font-size: 0.78rem; color: #38bdf8; font-weight: 600; margin-bottom: 8px; }
    .card h3 { margin: 0 0 6px; font-size: 0.98rem; color: #f8fafc; }
    .meta { margin: 0 0 12px; font-size: 0.84rem; color: #94a3b8; }
    .price-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-top: auto; }
    .disc { color: #34d399; font-weight: 600; font-size: 0.85rem; }
    .comm { color: #fbbf24; font-weight: 600; font-size: 0.84rem; }
    .asin { color: #94a3b8; font-size: 0.78rem; font-family: ui-monospace, monospace; margin-left: auto; }
    .copy-btn { margin-top: 12px; background: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 6px; padding: 7px 12px; font-size: 0.8rem; font-weight: 600; cursor: pointer; align-self: flex-start; }
    .copy-btn:hover { background: #334155; color: #ffffff; }
    .copy-btn.compact { margin-top: 0; padding: 5px 10px; font-size: 0.76rem; }
    .guards { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 10px; margin-top: 8px; }
    .guard { background: #0f172a; border: 1px solid #1e293b; border-radius: 8px; padding: 10px 12px; font-size: 0.85rem; }
    .guard b { color: #34d399; }
    .tiers { background: #111827; border: 1px solid #1e293b; border-radius: 10px; padding: 16px; display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 14px; }
    .tier-head { display: flex; justify-content: space-between; font-size: 0.84rem; margin-bottom: 6px; }
    .bar { height: 7px; background: #1e293b; border-radius: 4px; overflow: hidden; }
    .bar-fill { height: 100%; background: linear-gradient(90deg, #10b981, #38bdf8); border-radius: 4px; }
    table { width: 100%; border-collapse: collapse; background: #111827; border: 1px solid #1e293b; border-radius: 10px; overflow: hidden; }
    th, td { text-align: left; padding: 10px 12px; border-bottom: 1px solid #1e293b; font-size: 0.88rem; }
    th { background: #0f172a; color: #94a3b8; font-weight: 600; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.04em; }
    td.num, th.num { text-align: right; white-space: nowrap; }
    .muted { color: #64748b; text-decoration: line-through; }
    .deal-title { font-weight: 500; color: #f8fafc; }
    .deal-sub { font-size: 0.78rem; color: #94a3b8; margin-top: 2px; }
    footer { margin-top: 24px; color: #64748b; font-size: 0.82rem; display: flex; flex-wrap: wrap; gap: 16px; }
    footer a { color: #38bdf8; text-decoration: none; }
  </style>
</head>
<body>
  <main class="wrap">
    <header>
      <div>
        <h1>DealDash Affiliate Bot</h1>
        <p class="sub">Autonomous Revenue Engine · Last updated: ${escapeHtml(stats.last_updated_ist || "Local data")}</p>
      </div>
      <span class="tag">Amazon Tag: ${escapeHtml(getAffiliateTag())}</span>
    </header>

    <section class="kpis">
      <div class="kpi"><label>Payable Live Deals</label><strong>${escapeHtml(revenue.payable_deals)}</strong></div>
      <div class="kpi"><label>5%–8% High-Comm Share</label><strong class="green">${escapeHtml(revenue.high_commission_pct)}%</strong></div>
      <div class="kpi"><label>Avg Est. Comm / Order</label><strong class="green">₹${escapeHtml(revenue.avg_est_commission_inr)}</strong></div>
      <div class="kpi"><label>Skipped 0% Mobiles</label><strong>${escapeHtml(revenue.skipped_mobiles)}</strong></div>
      <div class="kpi"><label>Max Discount</label><strong>${escapeHtml(stats.max_discount_pct || 0)}%</strong></div>
    </section>

    <section>
      <h2>Active Revenue &amp; Account Protections</h2>
      <div class="guards">
        <div class="guard"><b>Zero Self-Clicks:</b> Affiliate tags stripped before all stock/price checks.</div>
        <div class="guard"><b>No Cookie Hijack:</b> External Keepa links removed by default — traffic stays in your ecosystem.</div>
        <div class="guard"><b>Associates Compliant:</b> Mandatory IST price/availability timestamps added to every Amazon post.</div>
        <div class="guard"><b>0%-Commission Filter:</b> Smartphones, gift cards, and bullion blocked across Telegram &amp; Reels feeds.</div>
        <div class="guard"><b>Cookie-Activator Bundle:</b> Daily 09:00 IST ₹199 impulse bundle plants 24h Amazon cart cookies.</div>
        <div class="guard"><b>Cuelinks Keyless Guard:</b> cid=343988 restricted to verified stores; pending channel 341273 gated.</div>
      </div>
    </section>

    <section>
      <h2>Commission Tier Mix (${escapeHtml(revenue.payable_deals)} Payable Deals)</h2>
      <div class="tiers">${tierBars}</div>
    </section>

    <section>
      <h2>Today's High-Commission Social Queue (${escapeHtml(plan.date)} IST)</h2>
      <div class="grid">${slotCards}</div>
    </section>

    <section>
      <h2>Top Revenue-Ranked Deals (By Est. Commission / Order)</h2>
      <table>
        <thead>
          <tr>
            <th>Product</th>
            <th class="num">Deal Price</th>
            <th class="num">MRP</th>
            <th class="num">Discount</th>
            <th class="num">Est. Comm.</th>
            <th class="num">Share</th>
          </tr>
        </thead>
        <tbody>${dealRows || '<tr><td colspan="6">No live deals found in data/live_deals.json</td></tr>'}</tbody>
      </table>
    </section>

    <footer>
      <span>JSON endpoints:</span>
      <a href="/healthz">/healthz</a>
      <a href="/api/stats">/api/stats</a>
      <a href="/api/revenue-summary">/api/revenue-summary</a>
      <a href="/api/daily-plan">/api/daily-plan</a>
      <a href="/api/deals">/api/deals</a>
    </footer>
  </main>
  <script>
    document.addEventListener("click", async (event) => {
      const btn = event.target.closest(".copy-btn");
      if (!btn) return;
      const text = btn.getAttribute("data-copy") || "";
      try {
        await navigator.clipboard.writeText(text);
        const orig = btn.textContent;
        btn.textContent = "Copied!";
        setTimeout(() => { btn.textContent = orig; }, 1600);
      } catch {
        btn.textContent = "Copy failed";
      }
    });
  </script>
</body>
</html>`;
}

const SECURITY_HEADERS = {
  "x-robots-tag": "noindex, nofollow, noarchive",
  "strict-transport-security": "max-age=63072000; includeSubDomains; preload",
  "x-content-type-options": "nosniff",
  "x-frame-options": "DENY",
  "referrer-policy": "strict-origin-when-cross-origin",
  "permissions-policy": "camera=(), microphone=(), geolocation=()",
  "content-security-policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'",
};

function sendResponse(res, status, contentType, body, cacheControl = "public, s-maxage=60, stale-while-revalidate=300") {
  res.writeHead(status, {
    "content-type": contentType,
    "cache-control": cacheControl,
    ...SECURITY_HEADERS,
  });
  res.end(body);
}

export function handleRequest(req, res) {
  const url = new URL(req.url || "/", `http://${req.headers.host || "localhost"}`);

  if (url.pathname === "/healthz" || url.pathname === "/api/health") {
    const { deals, payableDeals, stats } = loadSnapshot();
    sendResponse(
      res,
      200,
      "application/json; charset=utf-8",
      JSON.stringify({
        status: "healthy",
        service: "dealdash-ai-bot",
        total_deals: deals.length,
        payable_deals: payableDeals.length,
        last_updated_ist: stats.last_updated_ist || null,
      }),
      "no-store",
    );
    return;
  }

  if (url.pathname === "/api/stats") {
    const { stats, payableDeals, plan } = loadSnapshot();
    sendResponse(
      res,
      200,
      "application/json; charset=utf-8",
      JSON.stringify({
        ...stats,
        payable_deals: payableDeals.length,
        skipped_mobiles: plan.skippedMobiles,
      }),
    );
    return;
  }

  if (url.pathname === "/api/revenue-summary") {
    const { revenue } = loadSnapshot();
    sendResponse(res, 200, "application/json; charset=utf-8", JSON.stringify(revenue));
    return;
  }

  if (url.pathname === "/api/daily-plan") {
    const { plan } = loadSnapshot();
    sendResponse(res, 200, "application/json; charset=utf-8", JSON.stringify(plan));
    return;
  }

  if (url.pathname === "/api/deals") {
    const { payableDeals } = loadSnapshot();
    const limit = Math.min(200, Math.max(1, Number(url.searchParams.get("limit")) || 50));
    const category = (url.searchParams.get("category") || "").trim().toLowerCase();
    const filtered = category
      ? payableDeals.filter((d) => String(d.category || "").toLowerCase().includes(category))
      : payableDeals;
    sendResponse(res, 200, "application/json; charset=utf-8", JSON.stringify(filtered.slice(0, limit)));
    return;
  }

  if (url.pathname === "/" || url.pathname === "/index.html") {
    sendResponse(res, 200, "text/html; charset=utf-8", renderDashboard());
    return;
  }

  sendResponse(res, 404, "application/json; charset=utf-8", JSON.stringify({ error: "Not found" }), "no-store");
}

export default handleRequest;

const isDirectRun = Boolean(process.argv[1]) && resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isDirectRun) {
  const server = http.createServer(handleRequest);
  server.listen(PORT, HOST, () => {
    console.log(`DealDash dashboard listening on http://${HOST}:${PORT}`);
  });
}
