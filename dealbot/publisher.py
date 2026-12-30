import urllib.parse
import html
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple, List, Dict, Any
import requests
from dealbot.models import Deal, parse_rupees
from dealbot.ai_copywriter import AICopywriter

logger = logging.getLogger(__name__)

class StateStore:
    def __init__(self, db_path: str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self):
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS posted_deals (
                    deal_id TEXT PRIMARY KEY,
                    retailer TEXT,
                    chat_id TEXT,
                    message_id INTEGER,
                    caption TEXT,
                    status TEXT DEFAULT 'active',
                    posted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_checked_at TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS agent_decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    deal_id TEXT,
                    action TEXT,
                    score INTEGER,
                    category TEXT,
                    reason TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS price_seen (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id TEXT NOT NULL,
                    price INTEGER NOT NULL,
                    seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS cycle_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    deal_id TEXT,
                    outcome TEXT,
                    detail TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS engagement (
                    deal_id TEXT PRIMARY KEY,
                    worth_taps INTEGER DEFAULT 0,
                    reaction_count INTEGER DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS bot_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS price_sightings (
                    canonical_id TEXT PRIMARY KEY,
                    min_price INTEGER NOT NULL,
                    max_price INTEGER NOT NULL,
                    avg_price REAL NOT NULL,
                    last_price INTEGER NOT NULL,
                    sighting_count INTEGER NOT NULL DEFAULT 1,
                    first_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS deal_telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    subid TEXT,
                    canonical_id TEXT,
                    merchant TEXT,
                    category TEXT,
                    price REAL,
                    expected_payout REAL,
                    profit_score REAL,
                    deal_url TEXT,
                    clicks INTEGER DEFAULT 0,
                    conversions INTEGER DEFAULT 0,
                    actual_payout REAL DEFAULT 0.0
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_subid ON deal_telemetry (subid)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS unshortened_url_cache (
                    short_url TEXT PRIMARY KEY,
                    resolved_url TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    ttl_seconds INTEGER DEFAULT 86400
                )
            """)
            # Auto-migrate older schemas if missing columns
            for col in [
                "chat_id TEXT",
                "message_id INTEGER",
                "caption TEXT",
                "status TEXT DEFAULT 'active'",
                "last_checked_at TIMESTAMP",
                "category TEXT",
                "discount INTEGER",
                "agent_score INTEGER",
                "agent_reason TEXT",
                "canonical_product_id TEXT",
                "price INTEGER",
                "consecutive_oos_count INTEGER DEFAULT 0",
                "consecutive_spike_count INTEGER DEFAULT 0",
                "last_verified_at TIMESTAMP",
                # Set only when `price` itself was read on Amazon; NULL = never confirmed.
                "price_verified_at TIMESTAMP",
                # Price at posting time. Repeat-post and price-spike checks compare with this one.
                "posted_price INTEGER",
                # MRP read on the same Amazon page as the confirmed price; NULL = that page showed none.
                "verified_mrp INTEGER",
                "rating REAL",
                "review_count INTEGER",
            ]:
                try:
                    conn.execute(f"ALTER TABLE posted_deals ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass  # Column already exists

    def checkpoint(self) -> None:
        """
        Execute a deterministic WAL checkpoint to flush all WAL frames into the main database file.
        This prevents data loss when GitHub Actions runners are cancelled or stopped.
        """
        try:
            with sqlite3.connect(self.db_path, timeout=15.0) as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                logger.debug("SQLite WAL checkpoint completed (TRUNCATE).")
        except sqlite3.OperationalError as e:
            logger.warning(f"SQLite WAL checkpoint failed: {e}")

    def checkpoint_and_close(self) -> None:
        self.checkpoint()

    def log_telemetry(
        self,
        subid: str,
        canonical_id: str,
        merchant: str,
        category: str,
        price: float,
        expected_payout: float,
        profit_score: float,
        deal_url: str,
    ) -> None:
        """Record outbound deal attribution telemetry for closed-loop EPC analysis."""
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO deal_telemetry (
                        subid, canonical_id, merchant, category, price,
                        expected_payout, profit_score, deal_url
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        subid,
                        canonical_id,
                        merchant,
                        category,
                        float(price or 0.0),
                        float(expected_payout or 0.0),
                        float(profit_score or 0.0),
                        deal_url,
                    ),
                )
        except Exception as e:
            logger.debug("Failed to record deal telemetry: %s", e)

    def is_posted(
        self,
        deal_id: str,
        canonical_product_id: Optional[str] = None,
        current_price: Optional[int] = None,
        original_price: Optional[int] = None,
        window_hours: int = 48,
        min_cooldown_hours: int = 0,
    ) -> bool:
        """
        Check if a deal or canonical product ID has been posted within window_hours.
        Allows re-triggering ONLY if:
        1. Valid current_price > 0 (strictly rejects <= 0 or None).
        2. Not an anomalous price (e.g. current_price < 50 when original_price > 2000).
        3. At least min_cooldown_hours (default 2 hours) have elapsed since the previous post.
        4. The new numeric price is >= 15% lower than the previously posted price.
        """
        with self._connect() as conn:
            # 1. Check direct match on deal_id
            cur = conn.execute(
                """
                SELECT deal_id, COALESCE(posted_price, price), posted_at, datetime('now', ?) as cutoff, datetime('now', ?) as cooldown_cutoff
                FROM posted_deals
                WHERE deal_id = ?
                ORDER BY posted_at DESC LIMIT 1
                """,
                (f"-{window_hours} hours", f"-{min_cooldown_hours} hours", deal_id),
            )
            row = cur.fetchone()

            # 2. Check canonical_product_id within deduplication window
            if not row and canonical_product_id:
                cur = conn.execute(
                    """
                    SELECT deal_id, COALESCE(posted_price, price), posted_at, datetime('now', ?) as cutoff, datetime('now', ?) as cooldown_cutoff
                    FROM posted_deals
                    WHERE canonical_product_id = ? AND posted_at >= datetime('now', ?)
                    ORDER BY posted_at DESC LIMIT 1
                    """,
                    (f"-{window_hours} hours", f"-{min_cooldown_hours} hours", canonical_product_id, f"-{window_hours} hours"),
                )
                row = cur.fetchone()

            if not row:
                return False

            prev_deal_id, prev_price, posted_at, cutoff, cooldown_cutoff = row
            # If posted older than window, allow re-posting
            if posted_at and cutoff and posted_at < cutoff:
                return False

            # Price-Drop Exception validation
            # 1. Current price must be valid positive integer
            if current_price is None or current_price <= 0:
                return True

            # 2. Reject anomalous price glitches (e.g. current_price < 50 when original/prev_price > 2000)
            if original_price and original_price > 2000 and current_price < 50:
                logger.warning(
                    f"Anomalous glitched price detected for {canonical_product_id or deal_id}: "
                    f"₹{current_price} with MRP ₹{original_price}. Disallowing price-drop re-post."
                )
                return True
            if prev_price and prev_price > 2000 and current_price < 50:
                logger.warning(
                    f"Anomalous glitched price detected for {canonical_product_id or deal_id}: "
                    f"₹{current_price} vs prev ₹{prev_price}. Disallowing price-drop re-post."
                )
                return True

            # 3. Minimum cooldown check (e.g. 2 hours): do not spam within cooldown even if price dropped further
            if min_cooldown_hours > 0 and posted_at and cooldown_cutoff and posted_at > cooldown_cutoff:
                logger.debug(
                    f"Cooldown active for {canonical_product_id or deal_id} (posted at {posted_at}). "
                    f"Suppression until {min_cooldown_hours}h elapsed."
                )
                return True

            # 4. Check if new price is at least 15% lower than previous price
            if prev_price is not None and prev_price > 0:
                if current_price <= int(prev_price * 0.85):
                    logger.info(
                        f"Price-drop exception for {canonical_product_id or deal_id}: "
                        f"new price ₹{current_price} is >=15% lower than previous ₹{prev_price}"
                    )
                    return False

            return True

    def is_price_drop(
        self,
        deal_id: str,
        canonical_product_id: Optional[str] = None,
        current_price: Optional[int] = None,
        window_hours: int = 48,
    ) -> bool:
        """Check if this deal qualifies as a genuine price drop over the previously posted price."""
        if current_price is None or current_price <= 0:
            return False
        with self._connect() as conn:
            cur = conn.execute(
                """
                SELECT COALESCE(posted_price, price) FROM posted_deals
                WHERE (deal_id = ? OR (canonical_product_id IS NOT NULL AND canonical_product_id = ?))
                  AND posted_at >= datetime('now', ?)
                ORDER BY posted_at DESC LIMIT 1
                """,
                (deal_id, canonical_product_id or "", f"-{window_hours} hours"),
            )
            row = cur.fetchone()
            if row and row[0] is not None and row[0] > 0:
                prev_price = int(row[0])
                return current_price <= int(prev_price * 0.85)
        return False

    def mark_posted(
        self,
        deal_id: str,
        retailer: str,
        chat_id: Optional[str] = None,
        message_id: Optional[int] = None,
        caption: Optional[str] = None,
        category: Optional[str] = None,
        discount: Optional[int] = None,
        agent_score: Optional[int] = None,
        agent_reason: Optional[str] = None,
        canonical_product_id: Optional[str] = None,
        price: Optional[int] = None,
        effective_price: Optional[int] = None,
        rating: Optional[float] = None,
        review_count: Optional[int] = None,
        price_verified: bool = False,
        mrp: Optional[int] = None,
    ):
        """Record a post. `price` is the price on the Amazon page; the coupon price is only kept as posted_price."""
        valid_prices = [p for p in (price, effective_price) if p is not None and p > 0]
        posted_price = min(valid_prices) if valid_prices else price
        stored_price = price if price is not None and price > 0 else posted_price

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO posted_deals (
                    deal_id, retailer, chat_id, message_id, caption, status,
                    category, discount, agent_score, agent_reason,
                    canonical_product_id, price, posted_at, consecutive_oos_count, consecutive_spike_count, last_verified_at,
                    rating, review_count, posted_price, verified_mrp, price_verified_at
                )
                VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, 0, 0, CURRENT_TIMESTAMP, ?, ?,
                        ?, ?, CASE WHEN ? THEN CURRENT_TIMESTAMP END)
                ON CONFLICT(deal_id) DO UPDATE SET
                    retailer=excluded.retailer,
                    chat_id=excluded.chat_id,
                    message_id=excluded.message_id,
                    caption=excluded.caption,
                    status='active',
                    category=excluded.category,
                    discount=excluded.discount,
                    agent_score=excluded.agent_score,
                    agent_reason=excluded.agent_reason,
                    canonical_product_id=COALESCE(excluded.canonical_product_id, posted_deals.canonical_product_id),
                    price=COALESCE(excluded.price, posted_deals.price),
                    posted_price=COALESCE(excluded.posted_price, posted_deals.posted_price),
                    price_verified_at=excluded.price_verified_at,
                    verified_mrp=excluded.verified_mrp,
                    posted_at=CURRENT_TIMESTAMP,
                    last_verified_at=CURRENT_TIMESTAMP,
                    consecutive_oos_count=0,
                    consecutive_spike_count=0,
                    rating=COALESCE(excluded.rating, posted_deals.rating),
                    review_count=COALESCE(excluded.review_count, posted_deals.review_count)
                """,
                (
                    deal_id,
                    retailer,
                    chat_id,
                    message_id,
                    caption,
                    category,
                    discount,
                    agent_score,
                    agent_reason,
                    canonical_product_id,
                    stored_price,
                    rating,
                    review_count,
                    posted_price,
                    mrp if price_verified else None,
                    bool(price_verified),
                ),
            )
            # When an item is re-posted, update the baseline price and posted_at for all records with the same canonical_product_id
            if canonical_product_id and stored_price is not None and stored_price > 0:
                conn.execute(
                    """
                    UPDATE posted_deals
                    SET price = ?, posted_price = ?, verified_mrp = ?, posted_at = CURRENT_TIMESTAMP,
                        price_verified_at = CASE WHEN ? THEN CURRENT_TIMESTAMP END
                    WHERE canonical_product_id = ?
                    """,
                    (stored_price, posted_price, mrp if price_verified else None, bool(price_verified), canonical_product_id),
                )
        self.checkpoint()

    def increment_oos_count(self, deal_id: str) -> int:
        """Increment consecutive OOS count for a deal and return the updated count."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE posted_deals
                SET consecutive_oos_count = COALESCE(consecutive_oos_count, 0) + 1,
                    last_checked_at = CURRENT_TIMESTAMP
                WHERE deal_id = ?
                """,
                (deal_id,),
            )
            cur = conn.execute("SELECT consecutive_oos_count FROM posted_deals WHERE deal_id = ?", (deal_id,))
            row = cur.fetchone()
            return int(row[0]) if row and row[0] is not None else 1

    def reset_oos_count(self, deal_id: str):
        """Reset consecutive OOS count when item is verified back in stock."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE posted_deals SET consecutive_oos_count = 0, last_checked_at = CURRENT_TIMESTAMP WHERE deal_id = ?",
                (deal_id,),
            )

    def increment_spike_count(self, deal_id: str) -> int:
        """Increment consecutive price spike count for a deal and return the updated count."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE posted_deals
                SET consecutive_spike_count = COALESCE(consecutive_spike_count, 0) + 1,
                    last_checked_at = CURRENT_TIMESTAMP
                WHERE deal_id = ?
                """,
                (deal_id,),
            )
            cur = conn.execute("SELECT consecutive_spike_count FROM posted_deals WHERE deal_id = ?", (deal_id,))
            row = cur.fetchone()
            return int(row[0]) if row and row[0] is not None else 1

    def reset_spike_count(self, deal_id: str):
        """Reset consecutive price spike count when price is normal."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE posted_deals SET consecutive_spike_count = 0, last_checked_at = CURRENT_TIMESTAMP WHERE deal_id = ?",
                (deal_id,),
            )

    def touch_checked(self, deal_id: str) -> None:
        """Update last_checked_at timestamp for a posted deal."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE posted_deals SET last_checked_at = CURRENT_TIMESTAMP WHERE deal_id = ?",
                (deal_id,),
            )

    def save_live_price(self, deal_id: str, enrichment: Dict[str, Any]) -> bool:
        """Store the price just read on Amazon with its check time. False when the page gave no price."""
        live_price = enrichment.get("live_price")
        if not live_price or live_price <= 0:
            return False
        self.update_verified_deal(
            deal_id,
            price=int(live_price),
            mrp=enrichment.get("mrp"),
            discount=enrichment.get("discount_pct"),
            rating=enrichment.get("rating"),
            review_count=enrichment.get("review_count"),
        )
        return True

    def get_recent_active_deals(self, limit: int = 6) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                """
                SELECT deal_id, retailer, chat_id, message_id, caption, COALESCE(posted_price, price) AS price
                FROM posted_deals
                WHERE status = 'active' AND message_id IS NOT NULL
                ORDER BY CASE WHEN last_checked_at IS NULL THEN 0 ELSE 1 END, last_checked_at ASC, posted_at ASC
                LIMIT ?
                """,
                (limit,)
            )
            return [dict(row) for row in cur.fetchall()]

    def get_top_live_deals_today(self, limit: int = 5, hours: int = 14) -> List[Dict[str, Any]]:
        """Top active deals of the last N hours. price/discount are None unless confirmed on Amazon within 24 hours."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                """
                SELECT deal_id, retailer, chat_id, message_id, caption, agent_score, posted_at, canonical_product_id,
                       CASE WHEN price_verified_at >= datetime('now', '-24 hours') THEN price END AS price,
                       CASE WHEN price_verified_at >= datetime('now', '-24 hours') THEN discount END AS discount
                FROM posted_deals
                WHERE status = 'active'
                  AND posted_at >= datetime('now', ?)
                ORDER BY CASE WHEN price_verified_at >= datetime('now', '-24 hours') THEN 0 ELSE 1 END,
                         COALESCE(posted_deals.discount, 0) DESC, COALESCE(agent_score, 0) DESC, posted_at DESC
                LIMIT ?
                """,
                (f"-{hours} hours", limit),
            )
            return [dict(row) for row in cur.fetchall()]

    def get_recent_context(self, limit: int = 8) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                """
                SELECT deal_id, retailer, caption, category, discount, posted_at
                FROM posted_deals
                ORDER BY posted_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            return [dict(row) for row in cur.fetchall()]

    def record_decisions(self, rows: List[Dict[str, Any]]) -> None:
        if not rows:
            return
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO agent_decisions (deal_id, action, score, category, reason)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (row["deal_id"], row["action"], row.get("score"), row.get("category"), row.get("reason"))
                    for row in rows
                ],
            )
            conn.execute(
                """
                DELETE FROM agent_decisions
                WHERE id < (
                    SELECT MIN(id) FROM (
                        SELECT id FROM agent_decisions ORDER BY id DESC LIMIT 400
                    )
                )
                """
            )

    def update_verified_deal(
        self,
        deal_id: str,
        price: Optional[int] = None,
        discount: Optional[int] = None,
        status: str = "active",
        rating: Optional[float] = None,
        review_count: Optional[int] = None,
        mrp: Optional[int] = None,
    ) -> None:
        """Update a checked deal. price_verified_at and the MRP move only together with a new price."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE posted_deals
                SET price_verified_at = CASE WHEN ? IS NULL THEN price_verified_at ELSE CURRENT_TIMESTAMP END,
                    verified_mrp = CASE WHEN ? IS NULL THEN verified_mrp ELSE ? END,
                    price = COALESCE(?, price),
                    discount = COALESCE(?, discount),
                    status = ?,
                    rating = COALESCE(?, rating),
                    review_count = COALESCE(?, review_count),
                    last_checked_at = CURRENT_TIMESTAMP,
                    last_verified_at = CURRENT_TIMESTAMP
                WHERE deal_id = ?
                """,
                (price, price, mrp, price, discount, status, rating, review_count, deal_id),
            )

    def get_deals_for_reverification(self, limit: int = 30) -> List[Dict[str, Any]]:
        """Fetch active deals ordered by least recently tried, so a blocked page cannot hold the queue."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                """
                SELECT deal_id, retailer, chat_id, message_id, caption, status, posted_at,
                       last_checked_at, last_verified_at, category, discount, agent_score,
                       canonical_product_id, price, rating, review_count
                FROM posted_deals
                WHERE status = 'active'
                ORDER BY COALESCE(last_checked_at, posted_at) ASC
                LIMIT ?
                """,
                (limit,),
            )
            return [dict(r) for r in cur.fetchall()]

    def mark_expired(self, deal_id: str):
        with self._connect() as conn:
            conn.execute("UPDATE posted_deals SET status = 'expired' WHERE deal_id = ?", (deal_id,))

    def note_price(self, product_id: str, price: int) -> Tuple[Optional[int], Optional[int]]:
        """Remember a price. Returns the previous price and the lowest price before this one."""
        with self._connect() as conn:
            latest = conn.execute(
                "SELECT price FROM price_seen WHERE product_id = ? ORDER BY id DESC LIMIT 1",
                (product_id,),
            ).fetchone()
            previous = int(latest[0]) if latest else None
            lowest_row = conn.execute(
                "SELECT MIN(price) FROM price_seen WHERE product_id = ?",
                (product_id,),
            ).fetchone()
            lowest_before = int(lowest_row[0]) if lowest_row and lowest_row[0] is not None else None
            if previous != price:
                conn.execute(
                    "INSERT INTO price_seen (product_id, price) VALUES (?, ?)",
                    (product_id, price),
                )
            stale = conn.execute(
                "SELECT id FROM price_seen WHERE product_id = ? ORDER BY id DESC",
                (product_id,),
            ).fetchall()
            for row in stale[30:]:
                conn.execute("DELETE FROM price_seen WHERE id = ?", (row[0],))
            return previous, lowest_before

    def record_price_sighting(self, canonical_id: str, price: int) -> dict:
        """
        Track running price stats (min, max, avg, last, sighting_count) for canonical product IDs.
        Returns the price context evaluated BEFORE mutating price_sightings.
        
        To prevent 30-minute polling dilution:
        - If price changed by < 1% AND less than 12 hours (43,200 seconds) have elapsed since last_seen_at:
          Only updates last_seen_at; does NOT increment sighting_count or dilute avg_price.
        - Only increments sighting_count and updates avg_price if >= 12h elapsed OR price changed by >= 1%.
        """
        default_res = {
            "status": "normal",
            "score_adj": 0,
            "min_price": None,
            "avg_price": None,
            "sighting_count": 0,
        }
        if not canonical_id or price is None or price <= 0:
            return default_res

        with self._connect() as conn:
            cur = conn.execute(
                """
                SELECT min_price, max_price, avg_price, last_price, sighting_count,
                       (strftime('%s', 'now') - strftime('%s', last_seen_at)) as elapsed_sec
                FROM price_sightings WHERE canonical_id = ?
                """,
                (canonical_id,),
            )
            row = cur.fetchone()
            if not row:
                conn.execute(
                    """
                    INSERT INTO price_sightings (canonical_id, min_price, max_price, avg_price, last_price, sighting_count, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    """,
                    (canonical_id, price, price, float(price), price),
                )
                return default_res

            min_p, max_p, avg_p, last_p, count, elapsed_sec = row

            # Evaluate context BEFORE updating min_price / avg_price
            prior_context = {
                "status": "normal",
                "score_adj": 0,
                "min_price": min_p,
                "avg_price": avg_p,
                "sighting_count": count,
            }
            if count >= 3 and price < min_p:
                prior_context["status"] = "all_time_low"
                prior_context["score_adj"] = 10
            elif count >= 2 and price <= int(avg_p * 0.82):
                prior_context["status"] = "real_drop"
                prior_context["score_adj"] = 18
            elif count >= 4 and price >= int(avg_p * 0.98):
                prior_context["status"] = "stagnant"
                prior_context["score_adj"] = -10

            # Polling dilution guard:
            price_change_pct = abs(price - last_p) / max(last_p, 1)
            is_same_price = price_change_pct < 0.01
            is_recent = elapsed_sec is not None and elapsed_sec < 43200

            if is_same_price and is_recent:
                conn.execute(
                    "UPDATE price_sightings SET last_seen_at = CURRENT_TIMESTAMP WHERE canonical_id = ?",
                    (canonical_id,),
                )
            else:
                new_count = count + 1
                new_avg = ((avg_p * count) + price) / new_count
                new_min = min(min_p, price)
                new_max = max(max_p, price)
                conn.execute(
                    """
                    UPDATE price_sightings
                    SET min_price = ?, max_price = ?, avg_price = ?, last_price = ?,
                        sighting_count = ?, last_seen_at = CURRENT_TIMESTAMP
                    WHERE canonical_id = ?
                    """,
                    (new_min, new_max, new_avg, price, new_count, canonical_id),
                )

            return prior_context

    def get_price_context(self, canonical_id: str, current_price: int) -> dict:
        """
        Evaluate current price against historical sightings for this canonical product:
        - 'real_drop' (+18): sighting_count >= 2 and current_price <= avg_price * 0.82
        - 'all_time_low' (+10): sighting_count >= 3 and current_price < min_price
        - 'stagnant' (-10): sighting_count >= 4 and current_price >= avg_price * 0.98
        - 'normal' (0): default
        """
        default_res = {
            "status": "normal",
            "score_adj": 0,
            "min_price": None,
            "avg_price": None,
            "sighting_count": 0,
        }
        if not canonical_id or current_price is None or current_price <= 0:
            return default_res
        with self._connect() as conn:
            cur = conn.execute(
                "SELECT min_price, max_price, avg_price, last_price, sighting_count FROM price_sightings WHERE canonical_id = ?",
                (canonical_id,),
            )
            row = cur.fetchone()
            if not row:
                return default_res
            min_p, max_p, avg_p, last_p, count = row
            res = {
                "status": "normal",
                "score_adj": 0,
                "min_price": min_p,
                "max_price": max_p,
                "avg_price": avg_p,
                "sighting_count": count,
            }
            if count >= 3 and current_price < min_p:
                res["status"] = "all_time_low"
                res["score_adj"] = 10
            elif count >= 2 and current_price <= int(avg_p * 0.82):
                res["status"] = "real_drop"
                res["score_adj"] = 18
            elif count >= 4 and current_price >= int(avg_p * 0.98):
                res["status"] = "stagnant"
                res["score_adj"] = -10
            return res

    def record_event(self, deal_id: str, outcome: str, detail: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO cycle_events (deal_id, outcome, detail) VALUES (?, ?, ?)",
                (deal_id, outcome, detail[:200]),
            )
            conn.execute(
                """
                DELETE FROM cycle_events
                WHERE id < (
                    SELECT MIN(id) FROM (
                        SELECT id FROM cycle_events ORDER BY id DESC LIMIT 400
                    )
                )
                """
            )

    def recent_events(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                "SELECT deal_id, outcome, detail FROM cycle_events ORDER BY id DESC LIMIT ?",
                (limit,),
            )
            return [dict(row) for row in cur.fetchall()]

    def get_meta(self, key: str) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM bot_meta WHERE key = ?", (key,)).fetchone()
            return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO bot_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def add_worth_tap(self, deal_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO engagement (deal_id, worth_taps, reaction_count) VALUES (?, 1, 0)
                ON CONFLICT(deal_id) DO UPDATE SET worth_taps = worth_taps + 1
                """,
                (deal_id,),
            )

    def set_reaction_count(self, deal_id: str, total: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO engagement (deal_id, worth_taps, reaction_count) VALUES (?, 0, ?)
                ON CONFLICT(deal_id) DO UPDATE SET reaction_count = excluded.reaction_count
                """,
                (deal_id, max(0, int(total))),
            )

    def deal_id_for_message(self, message_id: int) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT deal_id FROM posted_deals WHERE message_id = ? ORDER BY posted_at DESC LIMIT 1",
                (message_id,),
            ).fetchone()
            return row[0] if row else None

    def engagement_line(self) -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(worth_taps), 0), COALESCE(SUM(reaction_count), 0) FROM engagement"
            ).fetchone()
        taps, reactions = int(row[0] or 0), int(row[1] or 0)
        if taps == 0 and reactions == 0:
            return ""
        return f"Engagement on earlier posts: {taps} worth-it taps, {reactions} reactions."


def price_note_for(previous: Optional[int], lowest_before: Optional[int], price: Optional[int]) -> Optional[str]:
    """Only claim a drop we have actually seen. Never say lowest in 90 days."""
    if previous is None or price is None or price >= previous:
        return None
    if lowest_before is None or price <= lowest_before:
        return f"Lowest price we have seen. Last time it was ₹{previous:,}."
    return f"Lower than the last price we saw (₹{previous:,})."

def _ai_copy_keeps_price(ai_body: str, deal: Deal) -> bool:
    """Reject model copy that dropped the real deal price. Normalizes commas and .00."""
    if not deal.current_price and not getattr(deal, "effective_price", None):
        return True
    clean_body = re.sub(r"\.00\b", "", ai_body or "")
    digits_body = re.sub(r"\D", "", clean_body)
    price = parse_rupees(deal.current_price)
    if price and str(price) in digits_body:
        return True
    eff = getattr(deal, "effective_price", None)
    if eff and str(eff) in digits_body:
        return True
    return False


def offer_percent(deal: Deal) -> Optional[int]:
    """Percent to print. Trust the prices when the feed's percent is far off."""
    stated = int(deal.discount_percent or 0)
    price = parse_rupees(deal.current_price)
    mrp = parse_rupees(deal.original_price)
    implied = None
    if price and mrp and mrp > price:
        implied = int(round((mrp - price) / mrp * 100))
    if stated and implied is not None and abs(stated - implied) >= 35:
        return implied
    if stated:
        return stated
    return implied


def safe_telegram_post(endpoint: str, payload: dict, timeout: int = 20) -> requests.Response:
    """Execute a Telegram API POST with automatic HTTP 429 Too Many Requests retry."""
    import time
    resp = requests.post(endpoint, json=payload, timeout=timeout)
    if resp.status_code == 429:
        try:
            data = resp.json()
            retry_after = int(data.get("parameters", {}).get("retry_after", 3))
        except Exception:
            retry_after = 3
        wait_secs = min(max(retry_after + 1, 1), 60)
        logger.warning(f"Telegram returned 429 Too Many Requests. Sleeping for {wait_secs}s before retry...")
        time.sleep(wait_secs)
        resp = requests.post(endpoint, json=payload, timeout=timeout)
    return resp


def deal_badge(deal: Deal) -> str:
    """LOOT ALERT for loot items or steep drops, FURTHER PRICE DROP for drops. Otherwise DEAL."""
    if getattr(deal, "is_further_price_drop", False):
        return "FURTHER PRICE DROP"
    if getattr(deal, "is_loot", False):
        return "LOOT ALERT"
    percent = offer_percent(deal) or 0
    price = parse_rupees(deal.current_price)
    if percent >= 50 or (price is not None and price < 100 and percent >= 20):
        return "LOOT"
    return "DEAL"

def _coupon_code(deal: Deal) -> Optional[str]:
    raw = (deal.coupon_code or "").strip()
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{2,24}", raw):
        return raw
    return None


def _ai_tagline(ai_body: Optional[str], deal: Deal) -> Optional[str]:
    """One short line under the price. Never replaces the price block."""
    if not ai_body or not _ai_copy_keeps_price(ai_body, deal):
        return None
    text = re.sub(r"<[^>]+>", " ", ai_body)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) < 8:
        return None
    return html.escape(text[:160])


def format_caption(deal: Deal, copywriter: Optional[AICopywriter] = None) -> str:
    retailer = html.escape(deal.retailer or "Store")
    badge = deal_badge(deal)
    if badge == "LOOT ALERT" or getattr(deal, "is_loot", False):
        mark = "🚨"
        header_badge = "LOOT ALERT / PRICE DROP"
    elif badge in ("LOOT", "FURTHER PRICE DROP"):
        mark = "🔥"
        header_badge = badge
    else:
        mark = "⚡"
        header_badge = badge

    ai_body = getattr(deal, "_cached_ai_copy", None)
    if ai_body is None and copywriter and copywriter.is_configured():
        ai_body = copywriter.craft_deal_copy(deal)
        if ai_body and not _ai_copy_keeps_price(ai_body, deal):
            logger.info("Agent critic rejected AI copy that dropped the deal price.")
            ai_body = None

    lines = [f"{mark} <b>{header_badge}</b> · {retailer}"]

    # 1. Multi-Source Viral Consensus
    if getattr(deal, "source_count", 1) >= 2:
        lines.append(f"🔥 Trending across {deal.source_count} deal communities")

    # High-Converting Value-Pack / Quantity Hook (Requirement 4)
    t_raw = deal.title or ""
    t_lower = t_raw.lower()
    value_hook = None
    if any(k in t_lower for k in ("1l", "1 l", "1 litre", "1000ml", "1000 ml", "1 liter")):
        value_hook = "🔥 1 LITRE LOOT!"
    elif any(k in t_lower for k in ("2l", "2 l", "2 litre", "2000ml", "2 liter")):
        value_hook = "🔥 2 LITRE MEGA LOOT!"
    elif any(k in t_lower for k in ("5kg", "5 kg")):
        value_hook = "🔥 5 KG MEGA VALUE PACK!"
    elif "pack of 8" in t_lower or "pack of 10" in t_lower:
        value_hook = "🔥 FAMILY PACK LOOT!"
    elif "pack of 4" in t_lower:
        value_hook = "🔥 PACK OF 4 COMBO LOOT!"
    elif "pack of 3" in t_lower:
        value_hook = "🔥 PACK OF 3 VALUE PACK!"
    elif "pack of 2" in t_lower:
        value_hook = "🔥 PACK OF 2 COMBO LOOT!"
    elif "combo pack" in t_lower:
        value_hook = "🔥 VALUE COMBO LOOT!"

    curr_p_val = getattr(deal, "effective_price", None) or parse_rupees(deal.current_price)
    disc_val = offer_percent(deal) or deal.discount_percent or 0
    if value_hook and curr_p_val and curr_p_val <= 499 and disc_val >= 35:
        brand_name = getattr(deal, "brand", None) or ""
        brand_str = f" {html.escape(brand_name)}" if brand_name else ""
        lines.append(f"{value_hook}{brand_str} @ ₹{curr_p_val:,} ({disc_val}% OFF)")

    percent = offer_percent(deal)
    from dealbot.regions import get_currency_symbol
    curr_sym = get_currency_symbol()
    price_bits = []
    if getattr(deal, "effective_price", None) and getattr(deal, "coupon_discount", None):
        price_bits.append(f"💰 <b>Effective Price: {curr_sym}{deal.effective_price:,}</b>")
        if percent:
            price_bits.append(f"<i>({percent}% OFF)</i>")
        lines.append(" ".join(price_bits))
        waterfall_parts = []
        if deal.original_price:
            waterfall_parts.append(f"MRP: <del>{html.escape(deal.original_price, quote=False)}</del>")
        if deal.current_price:
            waterfall_parts.append(f"List: {html.escape(deal.current_price)}")
        waterfall_parts.append(f"Coupon: -{curr_sym}{deal.coupon_discount:,}")
        if getattr(deal, "bank_discount_amount", None):
            waterfall_parts.append(f"Bank: -{curr_sym}{deal.bank_discount_amount:,}")
        lines.append(f"🧾 {' | '.join(waterfall_parts)}")
        lines.append(f"List Price: {html.escape(deal.current_price or '')} (Apply {curr_sym}{deal.coupon_discount:,} on-page coupon)")
    else:
        if deal.current_price:
            price_bits.append(f"<b>{html.escape(deal.current_price)}</b>")
        if percent:
            price_bits.append(f"<b>{percent}% OFF</b>")
        if price_bits:
            lines.append(" · ".join(price_bits))

    lines.append("")
    lines.append(f"<b>{html.escape(deal.title or 'Deal', quote=False)}</b>")
    if not price_bits:
        lines.append(f"👉 Check today's price on {retailer}")

    if not (getattr(deal, "effective_price", None) and getattr(deal, "coupon_discount", None)) and deal.original_price:
        lines.append(f"MRP <s>{html.escape(deal.original_price, quote=False)}</s>")
    savings = deal.savings_rupees()
    if savings and savings >= 1:
        lines.append(f"You save {curr_sym}{savings:,}")

    coupon = _coupon_code(deal)
    if coupon:
        lines.append(f"Coupon <b>{html.escape(coupon, quote=False)}</b>")

    # 1-Tap Copy Promo Code (GrabOn-Style)
    promo = getattr(deal, "promo_code", None)
    if promo and promo != coupon:
        lines.append(f"🎟️ Promo Code: <code>{html.escape(promo, quote=False)}</code> <i>(Tap to copy)</i>")
    elif promo:
        lines.append(f"🎟️ Promo Code: <code>{html.escape(promo, quote=False)}</code> <i>(Tap to copy)</i>")

    bank = (deal.bank_offer or "").strip()
    base_p = getattr(deal, "effective_price", None) or parse_rupees(deal.current_price)
    if bank and bank.lower() not in {"0", "none", "no", "na", "n/a"}:
        try:
            from dealbot.sales_engine.bank_offers import calculate_bank_offer
            bank_res = calculate_bank_offer(base_p, bank) if base_p else None
            if bank_res:
                lines.append(f"<b>{html.escape(bank_res.callout_text, quote=False)}</b>")
        except Exception:
            pass
        lines.append(f"Bank offer: {html.escape(bank[:90], quote=False)}")

    # Coupon Trick Checklist (Tick "Apply ₹... coupon" on Amazon page)
    c_text = getattr(deal, "coupon_text", None) or (f"Apply {curr_sym}{deal.coupon_discount:,} coupon" if getattr(deal, "coupon_discount", None) else None)
    if c_text:
        lines.append(f'☑️ <b>Coupon Trick:</b> Tick <i>"{html.escape(c_text, quote=False)}"</i> on Amazon page!')

    # Bonus Offers (UPI cashback, S&S, Combo)
    extra_offers = getattr(deal, "extra_offers", []) or []
    for off in extra_offers[:2]:
        lines.append(f"🎁 <b>Bonus Offer:</b> {html.escape(str(off), quote=False)}")
    if getattr(deal, "rating", None) is not None:
        reviews_part = f" ({deal.review_count:,} reviews)" if getattr(deal, "review_count", None) else ""
        lines.append(f"⭐ <b>{deal.rating}★</b>{reviews_part}")

    # BuyHatke-Style Buy-Now Confidence Meter
    if getattr(deal, "buy_confidence", None) is not None:
        from dealbot.agent import format_buy_confidence_meter
        lines.append(format_buy_confidence_meter(deal.buy_confidence))

    # Price Trajectory Trend
    if getattr(deal, "price_trend_text", None):
        lines.append(deal.price_trend_text)

    if deal.price_note:
        lines.append(html.escape(deal.price_note))
    if deal.checked:
        lines.append("Checked just now")

    tagline = _ai_tagline(ai_body, deal)
    if tagline:
        lines.append("")
        lines.append(f"<i>{tagline}</i>")

    lines.append("")
    buy_url = _build_amazon_affiliate_url(
        deal.url or "#",
        deal_id=deal.id,
        canonical_product_id=getattr(deal, "canonical_product_id", None),
        category=getattr(deal, "category", None),
    )
    lines.append(f'🛒 <a href="{html.escape(buy_url)}"><b>Buy Now on {retailer}</b></a>')
    lines.append("🔁 Forward this if it is still live")
    lines.append("")
    tg_link = os.getenv("TELEGRAM_CHANNEL_LINK", "https://t.me/Flash_Deals_Flipkart_Amazon")
    wa_link = os.getenv("WHATSAPP_CHANNEL_LINK", "https://chat.whatsapp.com/GspHsCGTRm29orUszbuvh3?s=cl&p=a&mlu=4&ilr=4&iam=2")
    x_link = os.getenv("X_ACCOUNT_LINK", "https://x.com/PrasadDammai")
    rd_link = os.getenv("REDDIT_COMMUNITY_LINK", "https://www.reddit.com/r/Indiashopping/")
    lines.append(
        f'👉 <b>Follow DealDash AI:</b> '
        f'<a href="{html.escape(tg_link, quote=True)}">Telegram</a> · '
        f'<a href="{html.escape(wa_link, quote=True)}">WhatsApp</a> · '
        f'<a href="{html.escape(x_link, quote=True)}">X</a> · '
        f'<a href="{html.escape(rd_link, quote=True)}">Reddit</a>'
    )
    lines.append("")
    if "amazon" in (deal.retailer or "").lower() and not price_bits:
        lines.append(
            "<i>#ad Affiliate link. As an Amazon Associate I earn from qualifying purchases. "
            "See the current price and stock on Amazon.</i>"
        )
    elif "amazon" in (deal.retailer or "").lower():
        ist_ts = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d %b, %I:%M %p IST")
        lines.append(
            f"<i>#ad Affiliate link. As an Amazon Associate I earn from qualifying purchases. "
            f"Product prices and availability are accurate as of {ist_ts} and are subject to change.</i>"
        )
    else:
        lines.append("<i>#ad Affiliate link - prices & stock may change quickly.</i>")

    return "\n".join(lines)


def _build_amazon_affiliate_url(
    raw_url: str,
    deal_id: Optional[str] = None,
    canonical_product_id: Optional[str] = None,
    category: Optional[str] = None,
) -> str:
    """Build or preserve a clean Amazon India affiliate URL without clobbering env tags, SubIDs, or variant params."""
    url = (raw_url or "#").strip()
    asin = None
    asin_m = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", url, re.IGNORECASE)
    if asin_m:
        asin = asin_m.group(1).upper()
    elif deal_id and str(deal_id).startswith("amz-"):
        cand = str(deal_id).replace("amz-", "").strip().upper()
        if len(cand) == 10 and cand.isalnum():
            asin = cand
    elif canonical_product_id and str(canonical_product_id).startswith("amazon:"):
        cand = str(canonical_product_id).replace("amazon:", "").strip().upper()
        if len(cand) == 10 and cand.isalnum():
            asin = cand

    if not asin:
        return url

    from dealbot.monetizer import get_amazon_tag
    default_tag = get_amazon_tag()

    parsed = urllib.parse.urlparse(url) if url.startswith("http") else None
    existing_qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False) if parsed else {}

    # Always enforce our configured Amazon Associates tag (never keep a foreign/competitor tag=)
    tag = default_tag
    existing_subtag = (existing_qs.get("ascsubtag", [None])[0] or "").strip()
    if existing_subtag:
        ascsubtag = existing_subtag[:50]
    else:
        safe_cat = re.sub(r"[^a-z0-9_-]+", "", (category or "").lower())[:16]
        ascsubtag = f"tg-deal-{safe_cat}" if safe_cat else "tg-deal"

    params = [
        ("tag", tag),
        ("linkCode", existing_qs.get("linkCode", ["ll1"])[0] or "ll1"),
        ("ascsubtag", ascsubtag),
    ]
    # Preserve Amazon variant selectors (color/size) so users land on the exact discounted SKU
    for key in ("th", "psc"):
        if key in existing_qs and existing_qs[key]:
            params.append((key, existing_qs[key][0]))

    domain = "www.amazon.in"
    if parsed and parsed.netloc and "amazon." in parsed.netloc.lower():
        domain = parsed.netloc.lower()
        if not domain.startswith("www."):
            domain = f"www.{domain}"

    return f"https://{domain}/dp/{asin}?{urllib.parse.urlencode(params)}"


# Alias for backwards compatibility and test suite
render_message = format_caption

def send_admin_note(text: str, dry_run: bool = True) -> bool:
    """Private briefing for the channel admin. Never posted to the public channel."""
    if dry_run or not text:
        logger.info("[agent briefing]\n%s", text)
        return False
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    admin_id = os.getenv("ADMIN_CHAT_ID", "").strip()
    if not token or token == "replace_me" or not admin_id:
        logger.info("[agent briefing]\n%s", text)
        return False
    try:
        resp = safe_telegram_post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            payload={"chat_id": admin_id, "text": text[:3500], "disable_web_page_preview": True},
            timeout=15,
        )
        if resp.status_code != 200:
            logger.warning("Admin briefing failed (%s): %s", resp.status_code, resp.text[:200])
            return False
        return True
    except requests.RequestException as exc:
        logger.warning("Admin briefing request failed: %s", exc)
        return False


def send_telegram_deal(deal: Deal, dry_run: bool = True, copywriter: Optional[AICopywriter] = None) -> Tuple[bool, Optional[int], str]:
    # [GROK-RANKING-GATE] Unified website ranking rule: block low-discount items (e.g. 12% phones)
    _pct = offer_percent(deal) or int(getattr(deal, "discount_percent", 0) or 0)
    _price = parse_rupees(getattr(deal, "current_price", None)) or 9999
    _has_disc = bool(getattr(deal, "original_price", None) or getattr(deal, "discount_percent", None))
    if _has_disc and _pct < 25 and _price > 199 and not getattr(deal, "is_loot", False):
        logger.info(f"[Ranking Gate] Blocked low-discount deal ({_pct}% OFF, Rs {_price}): {deal.title}")
        return False, None, ""
    if not deal.price_verified:
        deal, copywriter = deal.without_price(), None
    caption = format_caption(deal, copywriter=copywriter)
    if dry_run:
        img_info = f" [Image: {deal.image_url}]" if deal.image_url else ""
        logger.info(f"[DRY RUN] Would post deal '{deal.id}'{img_info}:\n{caption}\n" + "-" * 40)
        return True, 999999, caption

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or token == "replace_me" or not chat_id:
        logger.error("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID in .env")
        return False, None, caption

    # Upgraded High-CTR inline keyboard (cookie-safe: keeps users in our own ecosystem by default)
    from dealbot.regions import (
        get_currency_symbol,
        get_keepa_url,
        get_price_history_url,
        get_market_region,
    )
    asin = None
    if deal.id and deal.id.startswith("amz-"):
        asin = deal.id.replace("amz-", "").strip().upper()
    elif getattr(deal, "canonical_product_id", None) and deal.canonical_product_id.startswith("amazon:"):
        asin = deal.canonical_product_id.replace("amazon:", "").strip().upper()
    elif deal.url:
        _am = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", deal.url, re.IGNORECASE)
        if _am:
            asin = _am.group(1).upper()

    curr_sym = get_currency_symbol()
    eff_p = getattr(deal, "effective_price", None)
    disp_price = f"{curr_sym}{eff_p:,}" if eff_p else deal.current_price
    disc_part = f" ({deal.discount_percent}% OFF)" if deal.discount_percent else ""
    buy_text = f"🛒 Grab Deal @ {disp_price}{disc_part}" if disp_price else f"🛒 Check price on {deal.retailer or 'Store'}"
    tg_url = deal.url or "#"
    if asin and len(asin) == 10:
        tg_url = _build_amazon_affiliate_url(
            tg_url,
            deal_id=deal.id,
            canonical_product_id=getattr(deal, "canonical_product_id", None),
            category=getattr(deal, "category", None),
        )
    primary_row = [{"text": buy_text, "url": tg_url}]

    include_external_trackers = os.getenv("INCLUDE_EXTERNAL_PRICE_TRACKERS", "false").strip().lower() == "true"
    row2 = []
    row3 = []
    if asin and len(asin) == 10:
        if include_external_trackers:
            row2.append({"text": "📈 Keepa Chart", "url": get_keepa_url(asin)})
            row2.append({"text": "🌐 BharatBazaro.com", "url": f"https://bharatbazaro.com/deal/{asin}.html"})
            ph_url = get_price_history_url(asin)
            if ph_url:
                provider_label = "Price History Check" if get_market_region() == "IN" else "CamelCamelCamel"
                row3.append({"text": f"🔍 {provider_label}", "url": ph_url})
        else:
            # Zero competitor cookie hijack: both buttons stay inside BharatBazaro with our own tag
            row2.append({"text": "📊 Price History & Deal", "url": f"https://bharatbazaro.com/deal/{asin}.html"})
            row2.append({"text": "🔥 Today's Loot Deals", "url": "https://bharatbazaro.com/collections/loot-of-the-day.html"})

    _bharat_u = f"https://bharatbazaro.com/deal/{asin}.html?utm_source=telegram" if (asin and len(asin) == 10) else "https://bharatbazaro.com/?utm_source=telegram"
    _wa_txt = (
        f"🔥 LOOT DEAL: {deal.title or 'Deal'}\n💰 Grab @ {disp_price}{disc_part}\n📊 Price History & Link: {_bharat_u}"
        if disp_price
        else f"🛒 {deal.title or 'Deal'}\nCheck today's price: {_bharat_u}"
    )
    
    # Telegram Native Viral Share URL (avoid broken t.me/-100... for private numeric chat IDs)
    _raw_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    _fallback_link = os.getenv("TELEGRAM_CHANNEL_LINK", "https://t.me/Flash_Deals_Flipkart_Amazon").strip()
    if _raw_chat.startswith("@") and len(_raw_chat) > 1:
        _deal_tg_url = f"https://t.me/{_raw_chat.lstrip('@')}"
    elif _raw_chat and not _raw_chat.lstrip("-").isdigit():
        _deal_tg_url = f"https://t.me/{_raw_chat}"
    else:
        _deal_tg_url = _fallback_link
    _share_msg = (
        f"🚨 LOOT DEAL ALERT! {deal.title[:80]} at {disp_price}{disc_part}! Check live deal:"
        if disp_price
        else f"{deal.title[:80]} - check today's price:"
    )
    _tg_share = f"https://t.me/share/url?url={urllib.parse.quote(_deal_tg_url)}&text={urllib.parse.quote(_share_msg)}"

    row_worth = [
        {"text": "👍 Worth it", "callback_data": f"worth:{(deal.id or '')[:40]}"},
        {"text": "📲 Share on WhatsApp", "url": f"https://api.whatsapp.com/send?text={urllib.parse.quote(_wa_txt)}"},
    ]
    badge = deal_badge(deal)
    if getattr(deal, "is_loot", False) or badge in ("LOOT ALERT", "LOOT", "FURTHER PRICE DROP") or (offer_percent(deal) or 0) >= 35:
        row_worth.append({"text": "📤 Share Loot with Friends", "url": _tg_share})

    inline_rows = [primary_row]
    if row2:
        inline_rows.append(row2)
    if row3:
        inline_rows.append(row3)
    inline_rows.append(row_worth)
    reply_markup = {"inline_keyboard": inline_rows}

    # Guard against Telegram length limits (4096 char limit) while keeping valid HTML & disclosure intact
    def _safe_truncate_tg_html(text: str, limit: int = 3950) -> str:
        if len(text) <= limit:
            return text
        blocks = text.split("\n\n")
        if len(blocks) >= 2 and ("#ad" in blocks[-1] or "Amazon Associate" in blocks[-1]):
            tail = "\n\n" + blocks[-1]
            head_budget = max(100, limit - len(tail) - 4)
            head = "\n\n".join(blocks[:-1])[:head_budget]
            head = re.sub(r"<[^>]*$", "", head)
            for tag_name in ("b", "i", "s", "del", "code", "a"):
                opens = len(re.findall(rf"<{tag_name}(?:\s[^>]*)?>", head))
                closes = len(re.findall(rf"</{tag_name}>", head))
                if opens > closes:
                    head += f"</{tag_name}>" * (opens - closes)
            return head.rstrip() + "..." + tail
        cut = re.sub(r"<[^>]*$", "", text[:limit])
        for tag_name in ("b", "i", "s", "del", "code", "a"):
            opens = len(re.findall(rf"<{tag_name}(?:\s[^>]*)?>", cut))
            closes = len(re.findall(rf"</{tag_name}>", cut))
            if opens > closes:
                cut += f"</{tag_name}>" * (opens - closes)
        return cut + "\n..."

    if len(caption) > 4000:
        caption = _safe_truncate_tg_html(caption, 3950)

    try:
        # If image is present and caption fits in Telegram's 1024 char limit for photos, try sendPhoto
        if deal.image_url and len(caption) <= 1024:
            endpoint = f"https://api.telegram.org/bot{token}/sendPhoto"
            payload = {
                "chat_id": chat_id,
                "photo": deal.image_url,
                "caption": caption,
                "parse_mode": "HTML",
                "reply_markup": reply_markup,
            }
            try:
                resp = safe_telegram_post(endpoint, payload=payload, timeout=20)
                if resp.status_code == 200:
                    data = resp.json()
                    msg_id = data.get("result", {}).get("message_id")
                    logger.info(f"Successfully posted deal with photo: {deal.id} (message_id={msg_id})")
                    return True, msg_id, caption
                else:
                    logger.warning(f"sendPhoto failed ({resp.status_code}: {resp.text}). Falling back to text message...")
            except requests.RequestException as photo_err:
                logger.warning(f"sendPhoto request error: {photo_err}. Falling back to text message...")

        # Fallback or text-only sendMessage
        endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": caption,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": reply_markup,
        }
        resp = safe_telegram_post(endpoint, payload=payload, timeout=20)
        if resp.status_code == 200:
            data = resp.json()
            msg_id = data.get("result", {}).get("message_id")
            logger.info(f"Successfully posted deal: {deal.id} (message_id={msg_id})")
            return True, msg_id, caption
        else:
            logger.error(f"Telegram API error ({resp.status_code}): {resp.text}")
            return False, None, caption
    except requests.RequestException as e:
        logger.error(f"Telegram request failed: {e}")
        return False, None, caption


def send_top_live_deals_digest(
    store: StateStore,
    chat_id: str,
    token: str,
    dry_run: bool = False,
    limit: int = 5,
) -> bool:
    """Post and pin a curated digest of today's top still-live deals."""
    logger = logging.getLogger("dealbot.publisher")
    deals = store.get_top_live_deals_today(limit=limit)
    if len(deals) < 3:
        logger.info(f"Only {len(deals)} live deal(s) found for today (min 3 required for digest). Skipping.")
        return False

    from dealbot.regions import get_region_config, get_currency_symbol
    from dealbot.monetizer import get_amazon_tag
    cfg = get_region_config()
    curr_sym = get_currency_symbol()
    partner_tag = get_amazon_tag()

    lines = [
        f"🏆 <b>TODAY'S TOP {len(deals)} DEALS</b> 🔥",
        "",
    ]
    for idx, d in enumerate(deals, start=1):
        deal_id = d["deal_id"]
        price = d.get("price")
        discount = d.get("discount")
        caption = d.get("caption") or ""

        # Extract title from caption (the bold product title)
        title = ""
        for line in caption.split("\n"):
            m = re.match(r"^<b>([^<]+)</b>$", line.strip())
            if m and "deal" not in m.group(1).lower() and "loot" not in m.group(1).lower():
                title = m.group(1).strip()
                break
        if not title:
            m = re.search(r"<b>([^<]{5,80})</b>", caption)
            title = m.group(1).strip() if m else deal_id

        # Build affiliate URL with digest attribution sub-ID
        asin = None
        if deal_id.startswith("amz-"):
            asin = deal_id.replace("amz-", "")
        elif d.get("canonical_product_id") and d["canonical_product_id"].startswith("amazon:"):
            asin = d["canonical_product_id"].replace("amazon:", "")

        if asin:
            aff_url = f"https://www.{cfg.get('domain', 'amazon.in')}/dp/{asin}?tag={partner_tag}&linkCode=ll1&ascsubtag=tg-digest"
        else:
            href_m = re.search(r'href="([^"]+)"', caption)
            aff_url = href_m.group(1) if href_m else "#"

        price_str = f"<b>{curr_sym}{price:,}</b>" if price else "Check price on Amazon"
        disc_str = f"({discount}% OFF)" if price and discount else ""
        lines.append(f"{idx}. <b>{html.escape(title[:65], quote=False)}</b> — {price_str} {disc_str} — <a href=\"{html.escape(aff_url, quote=True)}\"><b>Grab Here</b></a>")

    lines.append("")
    tg_link = os.getenv("TELEGRAM_CHANNEL_LINK", "https://t.me/Flash_Deals_Flipkart_Amazon")
    wa_link = os.getenv("WHATSAPP_CHANNEL_LINK", "https://chat.whatsapp.com/GspHsCGTRm29orUszbuvh3?s=cl&p=a&mlu=4&ilr=4&iam=2")
    x_link = os.getenv("X_ACCOUNT_LINK", "https://x.com/PrasadDammai")
    rd_link = os.getenv("REDDIT_COMMUNITY_LINK", "https://www.reddit.com/r/Indiashopping/")
    lines.append("👉 <b>Follow DealDash AI Everywhere:</b>")
    lines.append(f'📲 <a href="{html.escape(tg_link, quote=True)}">Telegram Channel</a> | 💬 <a href="{html.escape(wa_link, quote=True)}">WhatsApp Group</a>')
    lines.append(f'🐦 <a href="{html.escape(x_link, quote=True)}">X (Twitter) Profile</a> | 🌐 <a href="{html.escape(rd_link, quote=True)}">Reddit Community</a> | ⚡ <a href="https://bharatbazaro.com">Live 24x7 Radar</a>')
    lines.append("")
    lines.append(
        f"<i>#ad Affiliate link. As an Amazon Associate I earn from qualifying purchases. "
        f"Prices shown were checked in the last 24 hours and can change. The price on Amazon at checkout applies.</i>"
    )
    lines.append("")
    lines.append(html.escape(format_hinglish_whatsapp_top5(deals), quote=False))
    digest_html = "\n".join(lines)
    try:
        if token and not token.startswith("fake"):
            send_and_pin_daily_promo_pack(store=store, chat_id=chat_id, token=token, dry_run=dry_run)
    except Exception:
        pass

    if dry_run:
        logger.info(f"[DRY RUN] Would send and pin Top Live Deals Digest:\n{digest_html}")
        return True

    if not token or not chat_id:
        logger.error("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID for digest")
        return False

    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": digest_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    resp = safe_telegram_post(endpoint, payload=payload, timeout=20)
    if resp.status_code == 200:
        msg_id = resp.json().get("result", {}).get("message_id")
        logger.info(f"Published Top Live Deals Digest (message_id={msg_id})")
        if msg_id:
            pin_endpoint = f"https://api.telegram.org/bot{token}/pinChatMessage"
            pin_payload = {
                "chat_id": chat_id,
                "message_id": msg_id,
                "disable_notification": True,
            }
            try:
                safe_telegram_post(pin_endpoint, payload=pin_payload, timeout=10)
            except Exception as e:
                logger.debug(f"pinChatMessage silent fallback: {e}")
        return True
    else:
        logger.warning(f"Failed to post Top Live Deals Digest: {resp.status_code} {resp.text}")
        return False


def format_hinglish_whatsapp_top5(deals: list) -> str:
    from dealbot.regions import get_currency_symbol
    curr = get_currency_symbol()
    lines = [
        "🇮🇳 *Aaj Ke Top 5 Amazon Deals* 🔥",
        "Kharidne se pehle Amazon par aaj ka price zaroor check karein:",
        "",
    ]
    for idx, d in enumerate(deals[:5], start=1):
        title = (d.get("title") or d.get("caption", "").split("\n")[0] or d.get("deal_id") or "Amazon Deal")
        title = re.sub(r"<[^>]+>", "", str(title)).strip()[:55]
        price = d.get("price") or d.get("effective_price") or ""
        disc = d.get("discount") or d.get("discount_percent") or ""
        p_txt = f"{curr}{int(price):,}" if str(price).isdigit() else str(price)
        d_txt = f" ({disc}% off)" if disc else ""
        lines.append(f"{idx}️⃣ *{title}* — " + (f"*{p_txt}*{d_txt}" if p_txt else "price Amazon par dekhein"))
    lines.append("")
    lines.append("👉 *Live Price History & Direct Links:* https://bharatbazaro.com/?utm_source=whatsapp_hinglish")
    lines.append("📲 *Apne Family & Friends WhatsApp Group mein forward karein!*")
    lines.append("_#ad Affiliate link. As an Amazon Associate I earn from qualifying purchases. Prices can change; the price on Amazon applies._")
    return "\n".join(lines)


def send_and_pin_daily_promo_pack(store=None, chat_id: str = None, token: str = None, dry_run: bool = False) -> bool:
    import pathlib
    from datetime import datetime, timezone, timedelta
    ist_today = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
    if store is not None and hasattr(store, "get_meta") and hasattr(store, "set_meta"):
        if store.get_meta("last_promo_pack_pinned_date") == ist_today:
            return False
    promo_file = pathlib.Path("reports/daily_promo_pack.md")
    if not promo_file.exists():
        return False
    top_deals = store.get_top_live_deals_today(limit=5) if (store and hasattr(store, "get_top_live_deals_today")) else []
    hinglish_block = format_hinglish_whatsapp_top5(top_deals) if top_deals else ""
    msg_text = (
        f"📋 <b>DAILY DEAL RADAR &amp; HINGLISH WHATSAPP PACK ({ist_today})</b>\n\n"
        f"{html.escape(hinglish_block, quote=False)}\n\n"
        f"🌐 <a href=\"https://bharatbazaro.com/deals/{ist_today}.html\"><b>Open Amazon Deals Today ({ist_today})</b></a>\n\n"
        f"<i>#ad Affiliate link. As an Amazon Associate I earn from qualifying purchases. Prices and availability are subject to change.</i>"
    )
    if dry_run:
        return True
    token = (token or os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (chat_id or os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id or token == "replace_me":
        return False
    wa_url = f"https://api.whatsapp.com/send?text={urllib.parse.quote(hinglish_block or msg_text)}"
    payload = {
        "chat_id": chat_id,
        "text": msg_text[:3900],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {
            "inline_keyboard": [
                [{"text": "📲 Forward Top-5 in Hinglish on WhatsApp", "url": wa_url}],
                [{"text": "🌐 Today's Amazon Deals Page", "url": f"https://bharatbazaro.com/deals/{ist_today}.html"}],
            ]
        },
    }
    try:
        resp = safe_telegram_post(f"https://api.telegram.org/bot{token}/sendMessage", payload=payload, timeout=20)
        if resp.status_code == 200:
            msg_id = resp.json().get("result", {}).get("message_id")
            if msg_id:
                safe_telegram_post(
                    f"https://api.telegram.org/bot{token}/pinChatMessage",
                    payload={"chat_id": chat_id, "message_id": msg_id, "disable_notification": True},
                    timeout=10,
                )
            if store is not None and hasattr(store, "set_meta"):
                store.set_meta("last_promo_pack_pinned_date", ist_today)
            return True
    except Exception as e:
        logger.warning(f"Daily promo pack pin failed: {e}")
    return False


# === CLEAN NO-PHONE WRAPPER (reuses canonical helper from dealbot.agent) ===
from dealbot.agent import is_zero_commission_phone  # noqa: E402

_orig_send_telegram_deal = send_telegram_deal

def send_telegram_deal(deal, dry_run: bool = True, copywriter=None):
    if is_zero_commission_phone(getattr(deal, "title", ""), getattr(deal, "category", "")):
        logger.info(f"[No-Phone Gate] Skipped 0%-commission smartphone: {getattr(deal, 'title', '')}")
        return False, None, ""
    return _orig_send_telegram_deal(deal, dry_run=dry_run, copywriter=copywriter)

