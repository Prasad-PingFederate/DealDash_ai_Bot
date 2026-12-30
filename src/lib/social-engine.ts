export {
  AFFILIATE_TAG,
  FEED_URL,
  SLOT_META,
  isMobileHandset,
  shouldCapture,
  istParts,
  followFooter,
  slotForHour,
  shortName,
  affiliateLink,
  captionFor,
  pickDeal,
  recentAsins,
  buildPlan,
} from "./social-engine.mjs";

export type SlotId = "beauty" | "fashion" | "kitchen";
export type ChannelId = "telegram" | "x" | "instagram" | "whatsapp";

export type Deal = {
  asin?: string;
  title?: string;
  brand?: string;
  category?: string;
  image_url?: string;
  mrp?: number;
  effective_price?: number;
  discount_pct?: number;
  effective_discount_pct?: number;
  coupon_text?: string | null;
  buy_confidence?: number | null;
  is_loot?: boolean;
  expired?: boolean;
  price_spiked?: boolean;
  price_verified_at_epoch?: number;
};

export type History = {
  posts: Array<{ key: string; asin: string; at: string; slot: SlotId }>;
};

export type FollowLinks = {
  telegram?: string;
  whatsapp?: string;
  x?: string;
  instagram?: string;
  reddit?: string;
  facebook?: string;
};

export type PlannedPost = { channel: ChannelId; delivery: "auto" | "copy"; text: string };

export type PlannedSlot = {
  id: SlotId;
  when: string;
  blurb: string;
  deal: {
    asin: string;
    title: string;
    price: number;
    mrp: number;
    discount: number;
    image: string;
    category: string;
    coupon: string;
  } | null;
  posts: PlannedPost[];
  alreadyPosted: boolean;
};

export type DailyPlan = {
  date: string;
  timezone: "Asia/Kolkata";
  skippedMobiles: number;
  considered: number;
  slots: PlannedSlot[];
};
