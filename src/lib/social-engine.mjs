export function getAffiliateTag(env = typeof process !== "undefined" ? process.env : {}) {
  return (
    env?.AMAZON_TAG?.trim() ||
    env?.AMAZON_AFFILIATE_TAG?.trim() ||
    env?.AMAZON_PARTNER_TAG?.trim() ||
    env?.AMAZON_ASSOCIATE_TAG?.trim() ||
    "dammaiprasad-21"
  );
}

export const AFFILIATE_TAG = getAffiliateTag();
export const FEED_URL = "https://bharatbazaro.com/data/live_deals.json";

const ACCESSORY =
  /\b(earbuds?|earphones|headphones|neckband|\bcase\b|\bcover\b|cable|charger|adapter|power\s?bank|screen\s?guard|tempered|macbook|laptop|tablet|smart\s?watch|\bwatch\b)\b/i;

const HANDSET =
  /\b(iphone|smart\s?phone|pixel\s?\d|nothing\s+phone|iqoo|\bpoco\b|infinix|tecno|redmi|realme\s+(?:narzo|note|gt|\d)|oneplus\s+(?:nord\s+ce\d*|nord\s+\d+|\d{1,2}r?)|motorola\s+g\d+|moto\s+g\d+|galaxy\s+[a-z]?\d+)\b/i;

const STAPLE =
  /\b(atta|edible oil|almond|cashew|muesli|detergent|garbage bag|disinfectant|fabric conditioner|toothpaste|sanitary|shampoo)\b/i;

const SUBTAG = {
  telegram: "bb-tg",
  x: "bb-x",
  instagram: "bb-ig",
  whatsapp: "bb-wa",
};

export const SLOT_META = {
  beauty: {
    when: "12:30 IST",
    cronUtc: "0 7 * * *",
    blurb: "Personal care. Highest Amazon India rate.",
  },
  fashion: {
    when: "7:00pm IST",
    cronUtc: "30 13 * * *",
    blurb: "Shoes, apparel, bags, analog watches.",
  },
  kitchen: {
    when: "9:30pm IST",
    cronUtc: "0 16 * * *",
    blurb: "Home and kitchen appliances.",
  },
};

export function isMobileHandset(deal) {
  const title = deal.title ?? "";
  if (ACCESSORY.test(title)) return false;
  if (HANDSET.test(title)) return true;
  const category = deal.category ?? "";
  return /^Mobiles/i.test(category) && /\b5g\b/i.test(title) && /\b\d+\s?gb\b/i.test(title);
}

export function shouldCapture(deal) {
  if (isMobileHandset(deal)) return false;
  if (/^Mobiles/i.test(deal.category ?? "")) return false;
  return true;
}

export function istParts(now) {
  const date = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Kolkata",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(now);
  const hour = Number(
    new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Kolkata",
      hour: "numeric",
      hourCycle: "h23",
    }).format(now),
  );
  const [year, month, day] = date.split("-").map(Number);
  const utc = Date.UTC(year, month - 1, day);
  const start = Date.UTC(year, 0, 1);
  return { date, hour, dayOfYear: Math.floor((utc - start) / 86400000) + 1 };
}

export function followFooter(links) {
  if (!links) return "";
  const lines = [
    links.telegram ? `Telegram ${links.telegram}` : "",
    links.whatsapp ? `WhatsApp ${links.whatsapp}` : "",
    links.x ? `X ${links.x}` : "",
    links.instagram ? `Instagram ${links.instagram}` : "",
    links.reddit ? `Reddit ${links.reddit}` : "",
    links.facebook ? `Facebook ${links.facebook}` : "",
  ].filter((line) => line.length > 0);
  return lines.length ? `\n${lines.join("\n")}` : "";
}

export function slotForHour(hour) {
  if (hour >= 16 && hour < 21) return "fashion";
  if (hour >= 21 || hour < 8) return "kitchen";
  return "beauty";
}

function inr(value) {
  return `\u20b9${Math.round(value).toLocaleString("en-IN")}`;
}

export function shortName(title) {
  const cleaned = title.replace(/^(\[.*?\]\s*|LOOT ALERT:\s*)/i, "").trim();
  const cut = cleaned.split("|")[0]?.trim() ?? cleaned;
  if (cut.length <= 78) return cut;
  return `${cut.slice(0, 75).replace(/\s+\S*$/, "")}\u2026`;
}

export function affiliateLink(asinOrDeal, channel) {
  const tag = getAffiliateTag();
  const subtag = SUBTAG[channel] ?? "bb-social";
  if (asinOrDeal && typeof asinOrDeal === "object") {
    const rawAff = String(asinOrDeal.affiliate_url ?? "").trim();
    if (rawAff && !/amazon\.|amzn\./i.test(rawAff)) {
      return rawAff;
    }
    const asin = String(asinOrDeal.asin ?? "").trim();
    if (!asin) return rawAff || "https://bharatbazaro.com/";
    const params = new URLSearchParams({ tag, linkCode: "ll1", ascsubtag: subtag });
    return `https://www.amazon.in/dp/${asin}?${params.toString()}`;
  }
  const asin = String(asinOrDeal ?? "").trim();
  const params = new URLSearchParams({ tag, linkCode: "ll1", ascsubtag: subtag });
  return `https://www.amazon.in/dp/${asin}?${params.toString()}`;
}

/** A price may be shown only while it was read on Amazon in the last 24 hours. */
export function hasFreshPrice(deal, now = Date.now()) {
  const age = now / 1000 - Number(deal.price_verified_at_epoch || 0);
  return age >= -600 && age <= 86400;
}

export function captionFor(deal, channel, links) {
  const link = affiliateLink(deal, channel);
  const isAmazon = /amazon\.|amzn\./i.test(link);
  const fresh = hasFreshPrice(deal);
  const off = Math.round(deal.effective_discount_pct ?? deal.discount_pct ?? 0);
  const wasPrice = deal.mrp > deal.effective_price && off > 0 ? ` (MRP ${inr(deal.mrp)}, ${off}% off)` : "";
  const offer = fresh ? `is ${inr(deal.effective_price ?? 0)}${wasPrice}.` : "- check today's price on Amazon.";
  const name = shortName(deal.title ?? "Deal");
  const coupon = fresh && deal.coupon_text ? ` ${deal.coupon_text} on the Amazon page.` : "";
  const footer = followFooter(links);
  if (channel === "x") {
    const discLine = isAmazon ? "As an Amazon Associate I earn from qualifying purchases." : "Affiliate link.";
    const full = `#ad ${name} ${offer}${coupon} ${discLine}\n${link}${footer}`;
    if (full.length <= 280) return full;
    const short = `#ad ${name} ${offer} Affiliate.\n${link}`;
    return short.length + footer.length <= 280 ? `${short}${footer}` : short;
  }
  const disclosure = isAmazon
    ? "As an Amazon Associate I earn from qualifying purchases."
    : "Affiliate link - prices & stock may change quickly.";
  return `#ad ${name} ${offer}${coupon}\n${disclosure}\n${link}${footer}`;
}

function eligible(deal) {
  if (!deal.asin || !deal.title) return false;
  if (!shouldCapture(deal)) return false;
  if (deal.expired || deal.price_spiked) return false;
  if (deal.is_fresh === false) return false;
  if (typeof deal.age_hours === "number" && deal.age_hours > 48) return false;
  if (/^\[HDFC/i.test(deal.title)) return false;
  if ((deal.effective_price ?? 0) <= 0) return false;
  return true;
}

function matchesSlot(deal, slot) {
  const category = deal.category ?? "";
  const title = deal.title ?? "";
  if (slot === "beauty") return category === "Personal Care & Grocery" && !STAPLE.test(title);
  if (slot === "fashion") return category === "Fashion & Footwear";
  return category === "Home & Kitchen" && !STAPLE.test(title) && !/\b(shampoo|body wash|lotion|face wash)\b/i.test(title);
}

function score(deal, slot) {
  const fresh = hasFreshPrice(deal);
  const discount = fresh ? deal.effective_discount_pct ?? deal.discount_pct ?? 0 : 0;
  // Deals with a confirmed price always come first.
  let value = (fresh ? 1000 : 0) + (deal.buy_confidence ?? 0) + discount * 0.25 + (fresh && deal.is_loot ? 6 : 0);
  const title = deal.title ?? "";
  if (slot === "fashion" && /\bsmart\s?watch\b/i.test(title)) value -= 18;
  if (slot === "kitchen" && /\b(kettle|induction|mixer|cooktop|scale|fan|underblanket|fryer)\b/i.test(title)) value += 8;
  if (slot === "beauty" && /\b(cetaphil|nivea|dove|plum|lakme|vaseline|serum|face wash|lotion)\b/i.test(title)) value += 8;
  return value;
}

export function pickDeal(deals, slot, now, exclude = new Set()) {
  const pool = deals.filter((deal) => eligible(deal) && matchesSlot(deal, slot));
  const fresh = pool.filter((deal) => !exclude.has(deal.asin ?? ""));
  const list = (fresh.length > 0 ? fresh : pool).slice();
  if (list.length === 0) return null;
  list.sort((a, b) => score(b, slot) - score(a, slot) || (a.asin ?? "").localeCompare(b.asin ?? ""));
  const top = list.slice(0, 8);
  const { dayOfYear } = istParts(now);
  return top[dayOfYear % top.length] ?? null;
}

const CHANNELS = ["telegram", "x", "instagram", "whatsapp"];

export function recentAsins(history, now) {
  const cutoff = now.getTime() - 14 * 86400000;
  const set = new Set();
  for (const post of history?.posts ?? []) {
    const at = Date.parse(post.at);
    if (!Number.isNaN(at) && at >= cutoff) set.add(post.asin);
  }
  return set;
}

export function buildPlan(deals, now, history) {
  const { date } = istParts(now);
  const exclude = recentAsins(history, now);
  const postedKeys = new Set((history?.posts ?? []).map((post) => post.key));
  const slots = Object.keys(SLOT_META).map((id) => {
    const meta = SLOT_META[id];
    const deal = pickDeal(deals, id, now, exclude);
    const posts = deal
      ? CHANNELS.map((channel) => ({
          channel,
          delivery: channel === "whatsapp" ? "copy" : "auto",
          text: captionFor(deal, channel),
        }))
      : [];
    return {
      id,
      when: meta.when,
      blurb: meta.blurb,
      alreadyPosted: postedKeys.has(`${date}|${id}`),
      deal: deal
        ? {
            asin: deal.asin ?? "",
            title: shortName(deal.title ?? ""),
            price: hasFreshPrice(deal) ? deal.effective_price ?? 0 : 0,
            mrp: hasFreshPrice(deal) ? deal.mrp ?? 0 : 0,
            discount: hasFreshPrice(deal) ? Math.round(deal.effective_discount_pct ?? deal.discount_pct ?? 0) : 0,
            image: deal.image_url ?? "",
            category: deal.category ?? "",
            coupon: hasFreshPrice(deal) ? deal.coupon_text ?? "" : "",
          }
        : null,
      posts,
    };
  });
  return {
    date,
    timezone: "Asia/Kolkata",
    skippedMobiles: deals.filter((deal) => !shouldCapture(deal)).length,
    considered: deals.filter((deal) => eligible(deal)).length,
    slots,
  };
}
