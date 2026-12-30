from pathlib import Path
from typing import Optional
import aiosqlite
import asyncpg

from config import config, ALL_TARIFFS, PRO_DAILY_LIMIT

SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    tg_id INTEGER PRIMARY KEY,
    username TEXT,
    email TEXT,
    referrer_id INTEGER REFERENCES users(tg_id) ON DELETE SET NULL,
    invited_count INTEGER NOT NULL DEFAULT 0,
    free_unlocks INTEGER NOT NULL DEFAULT 0,
    has_scanned INTEGER NOT NULL DEFAULT 0,
    terms_accepted INTEGER NOT NULL DEFAULT 0,
    terms_accepted_at TEXT,
    credits INTEGER NOT NULL DEFAULT 0,
    subscription_until TEXT,
    pro_scans_today INTEGER NOT NULL DEFAULT 0,
    pro_scans_reset_date TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id INTEGER NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    score REAL NOT NULL,
    potential REAL NOT NULL,
    archetype TEXT NOT NULL,
    strength TEXT NOT NULL,
    teaser TEXT NOT NULL,
    full_report TEXT NOT NULL,
    is_unlocked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id INTEGER NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    analysis_id INTEGER NOT NULL REFERENCES analyses(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    amount INTEGER NOT NULL,
    external_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    paid_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_external_unique
    ON orders(provider, external_id)
    WHERE external_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS support_tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id INTEGER NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    message_text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('platega', 'rollypay', 'stars')),
    external_id TEXT NOT NULL,
    tariff_code TEXT NOT NULL CHECK (tariff_code IN ('single', 'pack_5', 'pro_30d')),
    amount INTEGER NOT NULL,
    currency TEXT NOT NULL CHECK (currency IN ('RUB', 'XTR')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'paid')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    paid_at TEXT,
    UNIQUE(provider, external_id)
);
CREATE INDEX IF NOT EXISTS idx_payments_user_created ON payments(user_id, created_at DESC);
"""


def _norm_row(row) -> Optional[dict]:
    if row is None:
        return None
    d = dict(row)
    for field in ("has_scanned", "is_unlocked"):
        if field in d:
            d[field] = bool(d[field])
    return d


class Database:
    def __init__(self):
        self.is_pg = config.is_postgres
        self._pool: Optional[asyncpg.Pool] = None
        self._sqlite: Optional[aiosqlite.Connection] = None

    async def init(self):
        if self.is_pg:
            # statement_cache_size=0 обязателен для Supabase Transaction Pooler (PgBouncer)
            self._pool = await asyncpg.create_pool(
                config.database_url,
                min_size=1,
                max_size=5,
                statement_cache_size=0,
            )
            schema_path = Path(__file__).parent / "schema.sql"
            if schema_path.exists():
                async with self._pool.acquire() as conn:
                    await conn.execute(schema_path.read_text(encoding="utf-8"))
                    await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS terms_accepted BOOLEAN NOT NULL DEFAULT FALSE")
                    await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS terms_accepted_at TIMESTAMPTZ")
                    await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS credits INTEGER NOT NULL DEFAULT 0")
                    await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_until TIMESTAMPTZ")
                    await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_scans_today INTEGER NOT NULL DEFAULT 0")
                    await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_scans_reset_date DATE")
        else:
            self._sqlite = await aiosqlite.connect(config.sqlite_path)
            self._sqlite.row_factory = aiosqlite.Row
            await self._sqlite.execute("PRAGMA foreign_keys = ON;")
            await self._sqlite.executescript(SQLITE_SCHEMA)
            async with self._sqlite.execute("PRAGMA table_info(users)") as cur:
                columns = {row[1] for row in await cur.fetchall()}
            if "terms_accepted" not in columns:
                await self._sqlite.execute("ALTER TABLE users ADD COLUMN terms_accepted INTEGER NOT NULL DEFAULT 0")
            if "terms_accepted_at" not in columns:
                await self._sqlite.execute("ALTER TABLE users ADD COLUMN terms_accepted_at TEXT")
            for name, definition in (
                ("credits", "INTEGER NOT NULL DEFAULT 0"),
                ("subscription_until", "TEXT"),
                ("pro_scans_today", "INTEGER NOT NULL DEFAULT 0"),
                ("pro_scans_reset_date", "TEXT"),
                ("email", "TEXT"),
            ):
                if name not in columns:
                    await self._sqlite.execute(f"ALTER TABLE users ADD COLUMN {name} {definition}")
            await self._sqlite.commit()
            async with self._sqlite.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='payments'") as cur:
                payment_ddl_row = await cur.fetchone()
            payment_ddl = (payment_ddl_row[0] or "") if payment_ddl_row else ""
            if "platega" not in payment_ddl.lower():
                await self._sqlite.execute("BEGIN IMMEDIATE")
                try:
                    await self._sqlite.execute("""CREATE TABLE payments_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
                        provider TEXT NOT NULL CHECK (provider IN ('platega','rollypay','stars')),
                        external_id TEXT NOT NULL,
                        tariff_code TEXT NOT NULL CHECK (tariff_code IN ('single','pack_5','pro_30d')),
                        amount INTEGER NOT NULL,
                        currency TEXT NOT NULL CHECK (currency IN ('RUB','XTR')),
                        status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','paid')),
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        paid_at TEXT,
                        UNIQUE(provider,external_id)
                    )""")
                    await self._sqlite.execute("INSERT INTO payments_new SELECT * FROM payments")
                    await self._sqlite.execute("DROP TABLE payments")
                    await self._sqlite.execute("ALTER TABLE payments_new RENAME TO payments")
                    await self._sqlite.execute("CREATE INDEX IF NOT EXISTS idx_payments_user_created ON payments(user_id, created_at DESC)")
                    await self._sqlite.commit()
                except Exception:
                    await self._sqlite.rollback()
                    raise

    async def accept_terms(self, tg_id: int):
        if self.is_pg:
            async with self._pool.acquire() as conn:
                await conn.execute("UPDATE users SET terms_accepted = TRUE, terms_accepted_at = COALESCE(terms_accepted_at, NOW()) WHERE tg_id = $1", tg_id)
        else:
            await self._sqlite.execute("UPDATE users SET terms_accepted = 1, terms_accepted_at = COALESCE(terms_accepted_at, CURRENT_TIMESTAMP) WHERE tg_id = ?", (tg_id,))
            await self._sqlite.commit()

    async def save_user_email(self, tg_id: int, email: str):
        if self.is_pg:
            async with self._pool.acquire() as conn:
                await conn.execute("UPDATE users SET email=$2 WHERE tg_id=$1", tg_id, email)
        else:
            await self._sqlite.execute("UPDATE users SET email=? WHERE tg_id=?", (email,tg_id))
            await self._sqlite.commit()

    async def accepted_terms(self, tg_id: int) -> bool:
        user = await self.get_user(tg_id)
        return bool(user and user.get("terms_accepted"))

    async def admin_stats(self) -> dict:
        queries = {
            "users": "SELECT COUNT(*) FROM users", "accepted": "SELECT COUNT(*) FROM users WHERE terms_accepted = TRUE",
            "new24": "SELECT COUNT(*) FROM users WHERE created_at >= CURRENT_TIMESTAMP - INTERVAL '1 day'",
            "new7": "SELECT COUNT(*) FROM users WHERE created_at >= CURRENT_TIMESTAMP - INTERVAL '7 days'",
            "scans": "SELECT COUNT(*) FROM analyses", "unlocked": "SELECT COUNT(*) FROM analyses WHERE is_unlocked = TRUE",
            "payers": "SELECT COUNT(DISTINCT user_id) FROM (SELECT tg_id AS user_id FROM orders WHERE status='paid' UNION SELECT user_id FROM payments WHERE status='paid') AS paid_users",
            "stars_count": "SELECT (SELECT COUNT(*) FROM orders WHERE status='paid' AND provider='stars') + (SELECT COUNT(*) FROM payments WHERE status='paid' AND provider='stars')",
            "stars_sum": "SELECT (SELECT COALESCE(SUM(amount),0) FROM orders WHERE status='paid' AND provider='stars') + (SELECT COALESCE(SUM(amount),0) FROM payments WHERE status='paid' AND provider='stars')",
            "sbp_count": "SELECT (SELECT COUNT(*) FROM orders WHERE status='paid' AND provider='rollypay_sbp') + (SELECT COUNT(*) FROM payments WHERE status='paid' AND provider IN ('rollypay','platega'))",
            "sbp_sum": "SELECT (SELECT COALESCE(SUM(amount),0) FROM orders WHERE status='paid' AND provider='rollypay_sbp') + (SELECT COALESCE(SUM(amount),0) FROM payments WHERE status='paid' AND provider IN ('rollypay','platega'))",
            "free": "SELECT COUNT(*) FROM analyses WHERE is_unlocked = TRUE AND NOT EXISTS (SELECT 1 FROM orders WHERE orders.analysis_id = analyses.id AND status = 'paid')",
        }
        out = {}
        for k, q in queries.items():
            if not self.is_pg:
                q = q.replace("CURRENT_TIMESTAMP - INTERVAL '1 day'", "datetime('now','-1 day')").replace("CURRENT_TIMESTAMP - INTERVAL '7 days'", "datetime('now','-7 days')").replace("= TRUE", "= 1")
            if self.is_pg:
                async with self._pool.acquire() as conn: out[k] = await conn.fetchval(q)
            else:
                async with self._sqlite.execute(q) as cur: out[k] = (await cur.fetchone())[0]
        return out

    async def admin_orders(self, provider: str = "all", offset: int = 0, limit: int = 10) -> list[dict]:
        provider_filter = "" if provider == "all" else (" WHERE status='pending'" if provider == "pending" else " WHERE provider='stars'" if provider == "stars" else " WHERE provider IN ('platega','rollypay','rollypay_sbp')")
        base = "SELECT o.id,o.tg_id,o.provider,o.amount,o.external_id,o.status,o.created_at,o.paid_at,u.username FROM orders o JOIN users u ON u.tg_id=o.tg_id UNION ALL SELECT p.id,p.user_id AS tg_id,p.provider,p.amount,p.external_id,p.status,p.created_at,p.paid_at,u.username FROM payments p JOIN users u ON u.tg_id=p.user_id"
        q = "SELECT * FROM (" + base + ") AS payment_rows" + provider_filter + " ORDER BY id DESC LIMIT " + ("$1 OFFSET $2" if self.is_pg else "? OFFSET ?")
        if self.is_pg:
            async with self._pool.acquire() as conn: return [_norm_row(r) for r in await conn.fetch(q, limit, offset)]
        async with self._sqlite.execute(q, (limit, offset)) as cur: return [_norm_row(r) for r in await cur.fetchall()]

    async def find_user(self, key: str) -> Optional[dict]:
        if key.startswith("@"): q, arg = "SELECT * FROM users WHERE LOWER(username)=LOWER($1)", key[1:]
        elif key.isdigit(): q, arg = "SELECT * FROM users WHERE tg_id=$1", int(key)
        else: return None
        if self.is_pg:
            async with self._pool.acquire() as conn: return _norm_row(await conn.fetchrow(q, arg))
        q = q.replace("$1", "?")
        async with self._sqlite.execute(q, (arg,)) as cur: return _norm_row(await cur.fetchone())

    async def add_free_unlock(self, tg_id: int):
        q = "UPDATE users SET free_unlocks=free_unlocks+1 WHERE tg_id=$1" if self.is_pg else "UPDATE users SET free_unlocks=free_unlocks+1 WHERE tg_id=?"
        if self.is_pg:
            async with self._pool.acquire() as conn: await conn.execute(q, tg_id)
        else: await self._sqlite.execute(q, (tg_id,)); await self._sqlite.commit()

    async def admin_tickets(self, offset: int = 0, limit: int = 10) -> list[dict]:
        q = "SELECT t.*,u.username FROM support_tickets t JOIN users u ON u.tg_id=t.tg_id WHERE t.status='open' ORDER BY t.id DESC LIMIT " + ("$1 OFFSET $2" if self.is_pg else "? OFFSET ?")
        if self.is_pg:
            async with self._pool.acquire() as conn: return [_norm_row(r) for r in await conn.fetch(q, limit, offset)]
        async with self._sqlite.execute(q, (limit, offset)) as cur: return [_norm_row(r) for r in await cur.fetchall()]

    async def admin_user_counts(self, tg_id: int) -> dict:
        qs = {"scans":"SELECT COUNT(*) FROM analyses WHERE tg_id = ?", "payments":"(SELECT COUNT(*) FROM orders WHERE tg_id = ? AND status='paid') + (SELECT COUNT(*) FROM payments WHERE user_id = ? AND status='paid')", "invited":"SELECT COUNT(*) FROM users WHERE referrer_id = ?"}
        if self.is_pg:
            out = {}
            async with self._pool.acquire() as conn:
                for k,q in qs.items():
                    if k == "payments": out[k] = await conn.fetchval(q.replace("?", "$1", 1).replace("?", "$2", 1), tg_id, tg_id)
                    else: out[k] = await conn.fetchval(q.replace("?", "$1"), tg_id)
            return out
        out={}
        for k,q in qs.items():
            params=(tg_id,tg_id) if k == "payments" else (tg_id,)
            async with self._sqlite.execute(q,params) as cur: out[k]=(await cur.fetchone())[0]
        return out

    async def broadcast_targets(self, unpaid_only: bool = False) -> list[int]:
        q = "SELECT tg_id FROM users" + (" WHERE NOT EXISTS (SELECT 1 FROM orders WHERE orders.tg_id=users.tg_id AND status='paid')" if unpaid_only else "")
        if self.is_pg:
            async with self._pool.acquire() as conn: return [r["tg_id"] for r in await conn.fetch(q)]
        async with self._sqlite.execute(q) as cur: return [r[0] for r in await cur.fetchall()]

    async def close(self):
        if self._pool:
            await self._pool.close()
        if self._sqlite:
            await self._sqlite.close()

    async def get_or_create_user(self, tg_id: int, username: Optional[str], referrer_id: Optional[int] = None):
        ref = referrer_id if (referrer_id and referrer_id != tg_id) else None
        if self.is_pg:
            async with self._pool.acquire() as conn:
                exists = await conn.fetchval("SELECT 1 FROM users WHERE tg_id = $1", tg_id)
                if exists:
                    if username:
                        await conn.execute("UPDATE users SET username = $2 WHERE tg_id = $1", tg_id, username)
                    return
                if ref and not await conn.fetchval("SELECT 1 FROM users WHERE tg_id = $1", ref):
                    ref = None
                await conn.execute(
                    "INSERT INTO users (tg_id, username, referrer_id) VALUES ($1, $2, $3) ON CONFLICT (tg_id) DO NOTHING",
                    tg_id, username, ref,
                )
        else:
            async with self._sqlite.execute("SELECT 1 FROM users WHERE tg_id = ?", (tg_id,)) as cur:
                if await cur.fetchone():
                    if username:
                        await self._sqlite.execute("UPDATE users SET username = ? WHERE tg_id = ?", (username, tg_id))
                        await self._sqlite.commit()
                    return
            if ref:
                async with self._sqlite.execute("SELECT 1 FROM users WHERE tg_id = ?", (ref,)) as cur:
                    if not await cur.fetchone():
                        ref = None
            await self._sqlite.execute(
                "INSERT OR IGNORE INTO users (tg_id, username, referrer_id) VALUES (?, ?, ?)",
                (tg_id, username, ref),
            )
            await self._sqlite.commit()

    async def get_user(self, tg_id: int) -> Optional[dict]:
        if self.is_pg:
            async with self._pool.acquire() as conn:
                return _norm_row(await conn.fetchrow("SELECT * FROM users WHERE tg_id = $1", tg_id))
        async with self._sqlite.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,)) as cur:
            return _norm_row(await cur.fetchone())

    async def mark_scanned_and_reward_referrer(self, tg_id: int) -> Optional[dict]:
        """Атомарно засчитывает реферала строго после первого валидного фото."""
        if self.is_pg:
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    row = await conn.fetchrow(
                        "UPDATE users SET has_scanned = TRUE WHERE tg_id = $1 AND has_scanned = FALSE RETURNING referrer_id",
                        tg_id,
                    )
                    if not row or not row["referrer_id"]:
                        return None
                    ref_id = row["referrer_id"]
                    ref_row = await conn.fetchrow(
                        """
                        UPDATE users
                        SET invited_count = invited_count + 1,
                            free_unlocks = free_unlocks + CASE WHEN (invited_count + 1) % 2 = 0 THEN 1 ELSE 0 END
                        WHERE tg_id = $1
                        RETURNING invited_count
                        """,
                        ref_id,
                    )
                    return {
                        "ref_id": ref_id,
                        "invited_count": ref_row["invited_count"],
                        "got_reward": ref_row["invited_count"] % 2 == 0,
                    }
        else:
            await self._sqlite.execute("BEGIN IMMEDIATE")
            try:
                cur = await self._sqlite.execute(
                    "UPDATE users SET has_scanned = 1 WHERE tg_id = ? AND has_scanned = 0",
                    (tg_id,),
                )
                if cur.rowcount == 0:
                    await self._sqlite.commit()
                    return None
                async with self._sqlite.execute("SELECT referrer_id FROM users WHERE tg_id = ?", (tg_id,)) as c2:
                    r = await c2.fetchone()
                ref_id = r["referrer_id"] if r else None
                if not ref_id:
                    await self._sqlite.commit()
                    return None
                await self._sqlite.execute(
                    "UPDATE users SET invited_count = invited_count + 1 WHERE tg_id = ?",
                    (ref_id,),
                )
                async with self._sqlite.execute("SELECT invited_count FROM users WHERE tg_id = ?", (ref_id,)) as c3:
                    inv = (await c3.fetchone())["invited_count"]
                got_reward = (inv % 2 == 0)
                if got_reward:
                    await self._sqlite.execute(
                        "UPDATE users SET free_unlocks = free_unlocks + 1 WHERE tg_id = ?",
                        (ref_id,),
                    )
                await self._sqlite.commit()
                return {"ref_id": ref_id, "invited_count": inv, "got_reward": got_reward}
            except Exception:
                await self._sqlite.rollback()
                raise

    async def save_analysis(self, tg_id: int, data: dict) -> int:
        params = (
            tg_id,
            float(data["score"]),
            float(data["potential"]),
            data["archetype"],
            data["strength"],
            data["teaser"],
            data["full_report"],
        )
        if self.is_pg:
            async with self._pool.acquire() as conn:
                return await conn.fetchval(
                    """
                    INSERT INTO analyses (tg_id, score, potential, archetype, strength, teaser, full_report)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    RETURNING id
                    """,
                    *params,
                )
        cur = await self._sqlite.execute(
            """
            INSERT INTO analyses (tg_id, score, potential, archetype, strength, teaser, full_report)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            params,
        )
        await self._sqlite.commit()
        return cur.lastrowid

    async def get_analysis(self, analysis_id: int) -> Optional[dict]:
        if self.is_pg:
            async with self._pool.acquire() as conn:
                return _norm_row(await conn.fetchrow("SELECT * FROM analyses WHERE id = $1", analysis_id))
        async with self._sqlite.execute("SELECT * FROM analyses WHERE id = ?", (analysis_id,)) as cur:
            return _norm_row(await cur.fetchone())

    async def get_user_history(self, tg_id: int, limit: int = 5) -> list[dict]:
        if self.is_pg:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT id, score, archetype, is_unlocked FROM analyses WHERE tg_id = $1 ORDER BY id DESC LIMIT $2",
                    tg_id, limit,
                )
                return [_norm_row(r) for r in rows]
        async with self._sqlite.execute(
            "SELECT id, score, archetype, is_unlocked FROM analyses WHERE tg_id = ? ORDER BY id DESC LIMIT ?",
            (tg_id, limit),
        ) as cur:
            return [_norm_row(r) for r in await cur.fetchall()]

    async def unlock_analysis(self, analysis_id: int):
        if self.is_pg:
            async with self._pool.acquire() as conn:
                await conn.execute("UPDATE analyses SET is_unlocked = TRUE WHERE id = $1", analysis_id)
        else:
            await self._sqlite.execute("UPDATE analyses SET is_unlocked = 1 WHERE id = ?", (analysis_id,))
            await self._sqlite.commit()

    async def use_free_unlock(self, tg_id: int, analysis_id: int) -> str:
        """Возвращает: 'ok' | 'already_unlocked' | 'not_found' | 'no_balance'."""
        if self.is_pg:
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    an = await conn.fetchrow(
                        "SELECT tg_id, is_unlocked FROM analyses WHERE id = $1 FOR UPDATE",
                        analysis_id,
                    )
                    if not an or an["tg_id"] != tg_id:
                        return "not_found"
                    if an["is_unlocked"]:
                        return "already_unlocked"
                    deducted = await conn.fetchrow(
                        "UPDATE users SET free_unlocks = free_unlocks - 1 WHERE tg_id = $1 AND free_unlocks > 0 RETURNING tg_id",
                        tg_id,
                    )
                    if not deducted:
                        return "no_balance"
                    await conn.execute("UPDATE analyses SET is_unlocked = TRUE WHERE id = $1", analysis_id)
                    return "ok"
        else:
            await self._sqlite.execute("BEGIN IMMEDIATE")
            try:
                async with self._sqlite.execute(
                    "SELECT tg_id, is_unlocked FROM analyses WHERE id = ?", (analysis_id,)
                ) as c1:
                    an = await c1.fetchone()
                if not an or an["tg_id"] != tg_id:
                    await self._sqlite.commit()
                    return "not_found"
                if bool(an["is_unlocked"]):
                    await self._sqlite.commit()
                    return "already_unlocked"
                cur = await self._sqlite.execute(
                    "UPDATE users SET free_unlocks = free_unlocks - 1 WHERE tg_id = ? AND free_unlocks > 0",
                    (tg_id,),
                )
                if cur.rowcount == 0:
                    await self._sqlite.commit()
                    return "no_balance"
                await self._sqlite.execute("UPDATE analyses SET is_unlocked = 1 WHERE id = ?", (analysis_id,))
                await self._sqlite.commit()
                return "ok"
            except Exception:
                await self._sqlite.rollback()
                raise

    async def create_order(self, tg_id: int, analysis_id: int, provider: str, amount: int) -> int:
        if self.is_pg:
            async with self._pool.acquire() as conn:
                return await conn.fetchval(
                    "INSERT INTO orders (tg_id, analysis_id, provider, amount) VALUES ($1, $2, $3, $4) RETURNING id",
                    tg_id, analysis_id, provider, amount,
                )
        cur = await self._sqlite.execute(
            "INSERT INTO orders (tg_id, analysis_id, provider, amount) VALUES (?, ?, ?, ?)",
            (tg_id, analysis_id, provider, amount),
        )
        await self._sqlite.commit()
        return cur.lastrowid

    async def set_order_external_id(self, order_id: int, external_id: str):
        if self.is_pg:
            async with self._pool.acquire() as conn:
                await conn.execute("UPDATE orders SET external_id = $2 WHERE id = $1", order_id, external_id)
        else:
            await self._sqlite.execute("UPDATE orders SET external_id = ? WHERE id = ?", (external_id, order_id))
            await self._sqlite.commit()

    async def get_order(self, order_id: int) -> Optional[dict]:
        if self.is_pg:
            async with self._pool.acquire() as conn:
                return _norm_row(await conn.fetchrow("SELECT * FROM orders WHERE id = $1", order_id))
        async with self._sqlite.execute("SELECT * FROM orders WHERE id = ?", (order_id,)) as cur:
            return _norm_row(await cur.fetchone())

    async def mark_order_paid(self, order_id: int, external_id: Optional[str] = None) -> Optional[dict]:
        """Атомарный переход pending -> paid. Возвращает заказ только если оплачен впервые."""
        if self.is_pg:
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    order = await conn.fetchrow(
                        """
                        UPDATE orders
                        SET status = 'paid', external_id = COALESCE($2, external_id), paid_at = NOW()
                        WHERE id = $1 AND status = 'pending'
                        RETURNING *
                        """,
                        order_id, external_id,
                    )
                    if not order:
                        return None
                    await conn.execute("UPDATE analyses SET is_unlocked = TRUE WHERE id = $1", order["analysis_id"])
                    return _norm_row(order)
        else:
            await self._sqlite.execute("BEGIN IMMEDIATE")
            try:
                cur = await self._sqlite.execute(
                    """
                    UPDATE orders
                    SET status = 'paid', external_id = COALESCE(?, external_id), paid_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status = 'pending'
                    """,
                    (external_id, order_id),
                )
                if cur.rowcount == 0:
                    await self._sqlite.commit()
                    return None
                async with self._sqlite.execute("SELECT * FROM orders WHERE id = ?", (order_id,)) as c2:
                    order = _norm_row(await c2.fetchone())
                await self._sqlite.execute("UPDATE analyses SET is_unlocked = 1 WHERE id = ?", (order["analysis_id"],))
                await self._sqlite.commit()
                return order
            except Exception:
                await self._sqlite.rollback()
                raise

    async def record_stars_payment(self, tg_id: int, analysis_id: int, amount: int, charge_id: str) -> bool:
        """Идемпотентная фиксация оплаты Telegram Stars по уникальному charge_id."""
        if self.is_pg:
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    inserted = await conn.fetchval(
                        """
                        INSERT INTO orders (tg_id, analysis_id, provider, amount, external_id, status, paid_at)
                        VALUES ($1, $2, 'stars', $3, $4, 'paid', NOW())
                        ON CONFLICT (provider, external_id) WHERE external_id IS NOT NULL DO NOTHING
                        RETURNING id
                        """,
                        tg_id, analysis_id, amount, charge_id,
                    )
                    if not inserted:
                        return False
                    await conn.execute("UPDATE analyses SET is_unlocked = TRUE WHERE id = $1", analysis_id)
                    return True
        else:
            await self._sqlite.execute("BEGIN IMMEDIATE")
            try:
                cur = await self._sqlite.execute(
                    """
                    INSERT OR IGNORE INTO orders (tg_id, analysis_id, provider, amount, external_id, status, paid_at)
                    VALUES (?, ?, 'stars', ?, ?, 'paid', CURRENT_TIMESTAMP)
                    """,
                    (tg_id, analysis_id, amount, charge_id),
                )
                if cur.rowcount == 0:
                    await self._sqlite.commit()
                    return False
                await self._sqlite.execute("UPDATE analyses SET is_unlocked = 1 WHERE id = ?", (analysis_id,))
                await self._sqlite.commit()
                return True
            except Exception:
                await self._sqlite.rollback()
                raise

    async def save_support_ticket(self, tg_id: int, message_text: str) -> int:
        if self.is_pg:
            async with self._pool.acquire() as conn:
                return await conn.fetchval(
                    "INSERT INTO support_tickets (tg_id, message_text) VALUES ($1, $2) RETURNING id",
                    tg_id, message_text,
                )
        cur = await self._sqlite.execute(
            "INSERT INTO support_tickets (tg_id, message_text) VALUES (?, ?)",
            (tg_id, message_text),
        )
        await self._sqlite.commit()
        return cur.lastrowid

    async def get_ticket(self, ticket_id: int) -> Optional[dict]:
        if self.is_pg:
            async with self._pool.acquire() as conn:
                return _norm_row(await conn.fetchrow("SELECT * FROM support_tickets WHERE id = $1", ticket_id))
        async with self._sqlite.execute("SELECT * FROM support_tickets WHERE id = ?", (ticket_id,)) as cur:
            return _norm_row(await cur.fetchone())

    async def close_ticket(self, ticket_id: int):
        if self.is_pg:
            async with self._pool.acquire() as conn:
                await conn.execute("UPDATE support_tickets SET status = 'closed' WHERE id = $1", ticket_id)
        else:
            await self._sqlite.execute("UPDATE support_tickets SET status = 'closed' WHERE id = ?", (ticket_id,))
            await self._sqlite.commit()

    async def can_use_full_scan(self, user_id: int) -> str:
        """Return 'pro', 'credit', 'limit', or 'paywall' without consuming access."""
        if self.is_pg:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT credits, subscription_until > NOW() AS pro_active, "
                    "(pro_scans_reset_date IS NULL OR pro_scans_reset_date < CURRENT_DATE) AS reset_due, "
                    "pro_scans_today FROM users WHERE tg_id=$1", user_id)
        else:
            async with self._sqlite.execute(
                "SELECT credits, (subscription_until > CURRENT_TIMESTAMP) AS pro_active, "
                "(pro_scans_reset_date IS NULL OR pro_scans_reset_date < date('now')) AS reset_due, "
                "pro_scans_today FROM users WHERE tg_id=?", (user_id,)) as cur:
                row = await cur.fetchone()
        if not row:
            return "paywall"
        if bool(row["pro_active"]):
            return "limit" if not bool(row["reset_due"]) and int(row["pro_scans_today"]) >= PRO_DAILY_LIMIT else "pro"
        return "credit" if int(row["credits"]) > 0 else "paywall"

    async def consume_full_scan(self, user_id: int, analysis_id: Optional[int] = None) -> str:
        """Atomically consume one PRO allowance or one paid credit and unlock a scan."""
        if self.is_pg:
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    if analysis_id is not None:
                        an = await conn.fetchrow("SELECT tg_id,is_unlocked FROM analyses WHERE id=$1 FOR UPDATE", analysis_id)
                        if not an or int(an["tg_id"]) != int(user_id): return "not_found"
                        if an["is_unlocked"]: return "already_unlocked"
                    pro = await conn.fetchrow(
                        "UPDATE users SET pro_scans_today=CASE WHEN pro_scans_reset_date IS NULL OR pro_scans_reset_date<CURRENT_DATE THEN 1 ELSE pro_scans_today+1 END, "
                        "pro_scans_reset_date=CURRENT_DATE WHERE tg_id=$1 AND subscription_until>NOW() AND "
                        "(pro_scans_reset_date IS NULL OR pro_scans_reset_date<CURRENT_DATE OR pro_scans_today<$2) RETURNING tg_id",
                        user_id, PRO_DAILY_LIMIT)
                    source = "pro" if pro else None
                    if not source:
                        active = await conn.fetchval("SELECT subscription_until>NOW() FROM users WHERE tg_id=$1", user_id)
                        if active: return "limit"
                        credit = await conn.fetchrow("UPDATE users SET credits=credits-1 WHERE tg_id=$1 AND credits>0 RETURNING tg_id", user_id)
                        if not credit: return "paywall"
                        source = "credit"
                    if analysis_id is not None:
                        await conn.execute("UPDATE analyses SET is_unlocked=TRUE WHERE id=$1", analysis_id)
                    return source
        await self._sqlite.execute("BEGIN IMMEDIATE")
        try:
            if analysis_id is not None:
                async with self._sqlite.execute("SELECT tg_id,is_unlocked FROM analyses WHERE id=?", (analysis_id,)) as cur:
                    an = await cur.fetchone()
                if not an or int(an["tg_id"]) != int(user_id):
                    await self._sqlite.commit(); return "not_found"
                if bool(an["is_unlocked"]):
                    await self._sqlite.commit(); return "already_unlocked"
            await self._sqlite.execute(
                "UPDATE users SET pro_scans_today=CASE WHEN pro_scans_reset_date IS NULL OR pro_scans_reset_date<date('now') THEN 1 ELSE pro_scans_today+1 END, "
                "pro_scans_reset_date=date('now') WHERE tg_id=? AND subscription_until>CURRENT_TIMESTAMP AND "
                "(pro_scans_reset_date IS NULL OR pro_scans_reset_date<date('now') OR pro_scans_today<?)",
                (user_id, PRO_DAILY_LIMIT))
            async with self._sqlite.execute("SELECT changes()") as cur: used_pro = (await cur.fetchone())[0] > 0
            if used_pro:
                source = "pro"
            else:
                async with self._sqlite.execute("SELECT subscription_until>CURRENT_TIMESTAMP FROM users WHERE tg_id=?", (user_id,)) as cur:
                    row = await cur.fetchone()
                if row and bool(row[0]):
                    await self._sqlite.commit(); return "limit"
                cur = await self._sqlite.execute("UPDATE users SET credits=credits-1 WHERE tg_id=? AND credits>0", (user_id,))
                if not cur.rowcount:
                    await self._sqlite.commit(); return "paywall"
                source = "credit"
            if analysis_id is not None:
                await self._sqlite.execute("UPDATE analyses SET is_unlocked=1 WHERE id=?", (analysis_id,))
            await self._sqlite.commit()
            return source
        except Exception:
            await self._sqlite.rollback()
            raise

    async def create_pending_payment(self, user_id: int, provider: str, external_id: str, tariff_code: str, amount: int, currency: str) -> int:
        if self.is_pg:
            async with self._pool.acquire() as conn:
                return await conn.fetchval("INSERT INTO payments(user_id,provider,external_id,tariff_code,amount,currency,status) VALUES($1,$2,$3,$4,$5,$6,'pending') RETURNING id", user_id,provider,external_id,tariff_code,amount,currency)
        cur = await self._sqlite.execute("INSERT INTO payments(user_id,provider,external_id,tariff_code,amount,currency,status) VALUES(?,?,?,?,?,?,'pending')", (user_id,provider,external_id,tariff_code,amount,currency))
        await self._sqlite.commit(); return cur.lastrowid

    async def set_payment_external_id(self, payment_id: int, external_id: str):
        if self.is_pg:
            async with self._pool.acquire() as conn: await conn.execute("UPDATE payments SET external_id=$2 WHERE id=$1 AND status='pending'", payment_id, external_id)
        else:
            await self._sqlite.execute("UPDATE payments SET external_id=? WHERE id=? AND status='pending'", (external_id,payment_id)); await self._sqlite.commit()

    async def get_payment(self, provider: str, external_id: str) -> Optional[dict]:
        if self.is_pg:
            async with self._pool.acquire() as conn: return _norm_row(await conn.fetchrow("SELECT * FROM payments WHERE provider=$1 AND external_id=$2", provider, external_id))
        async with self._sqlite.execute("SELECT * FROM payments WHERE provider=? AND external_id=?", (provider,external_id)) as cur: return _norm_row(await cur.fetchone())

    async def get_payment_by_id(self, payment_id: int) -> Optional[dict]:
        if self.is_pg:
            async with self._pool.acquire() as conn: return _norm_row(await conn.fetchrow("SELECT * FROM payments WHERE id=$1", payment_id))
        async with self._sqlite.execute("SELECT * FROM payments WHERE id=?", (payment_id,)) as cur: return _norm_row(await cur.fetchone())

    async def latest_paid_tariff(self, user_id: int) -> Optional[str]:
        if self.is_pg:
            async with self._pool.acquire() as conn: return await conn.fetchval("SELECT tariff_code FROM payments WHERE user_id=$1 AND status='paid' ORDER BY paid_at DESC LIMIT 1", user_id)
        async with self._sqlite.execute("SELECT tariff_code FROM payments WHERE user_id=? AND status='paid' ORDER BY paid_at DESC LIMIT 1", (user_id,)) as cur:
            row = await cur.fetchone(); return row[0] if row else None

    async def grant_tariff(self, user_id: int, tariff_code: str, provider: str, external_id: str, amount: int, currency: str) -> bool:
        tariff = ALL_TARIFFS.get(tariff_code)
        expected_currency = "XTR" if provider == "stars" else "RUB"
        expected_amount = tariff["stars"] if tariff and provider == "stars" else tariff["rub"] if tariff else None
        if not tariff or provider not in ("stars", "platega", "rollypay") or currency != expected_currency or amount != expected_amount or not external_id:
            return False
        if self.is_pg:
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    existing = await conn.fetchrow("SELECT id,user_id,tariff_code,amount,currency,status FROM payments WHERE provider=$1 AND external_id=$2 FOR UPDATE", provider, external_id)
                    if existing:
                        if int(existing["user_id"]) != int(user_id) or existing["tariff_code"] != tariff_code or int(existing["amount"]) != amount or existing["currency"] != currency: return False
                        if existing["status"] == "paid": return False
                        await conn.execute("UPDATE payments SET status='paid',paid_at=NOW() WHERE id=$1", existing["id"])
                    else:
                        inserted = await conn.fetchval("INSERT INTO payments(user_id,provider,external_id,tariff_code,amount,currency,status,paid_at) VALUES($1,$2,$3,$4,$5,$6,'paid',NOW()) ON CONFLICT(provider,external_id) DO NOTHING RETURNING id", user_id,provider,external_id,tariff_code,amount,currency)
                        if not inserted: return False
                    if tariff_code == "pro_30d":
                        await conn.execute("UPDATE users SET subscription_until=GREATEST(COALESCE(subscription_until,NOW()),NOW())+($2 * INTERVAL '1 day') WHERE tg_id=$1", user_id, int(tariff["subscription_days"]))
                    else:
                        await conn.execute("UPDATE users SET credits=credits+$2 WHERE tg_id=$1", user_id, tariff["credits"])
                    return True
        await self._sqlite.execute("BEGIN IMMEDIATE")
        try:
            async with self._sqlite.execute("SELECT id,user_id,tariff_code,amount,currency,status FROM payments WHERE provider=? AND external_id=?", (provider,external_id)) as cur: existing = await cur.fetchone()
            if existing:
                if int(existing["user_id"]) != int(user_id) or existing["tariff_code"] != tariff_code or int(existing["amount"]) != amount or existing["currency"] != currency or existing["status"] == "paid":
                    await self._sqlite.commit(); return False
                await self._sqlite.execute("UPDATE payments SET status='paid',paid_at=CURRENT_TIMESTAMP WHERE id=?", (existing["id"],))
            else:
                cur = await self._sqlite.execute("INSERT OR IGNORE INTO payments(user_id,provider,external_id,tariff_code,amount,currency,status,paid_at) VALUES(?,?,?,?,?,?,'paid',CURRENT_TIMESTAMP)", (user_id,provider,external_id,tariff_code,amount,currency))
                if not cur.rowcount: await self._sqlite.commit(); return False
            if tariff_code == "pro_30d":
                modifier=f"+{int(tariff['subscription_days'])} days"
                await self._sqlite.execute("UPDATE users SET subscription_until=CASE WHEN subscription_until IS NULL OR subscription_until<CURRENT_TIMESTAMP THEN datetime('now',?) ELSE datetime(subscription_until,?) END WHERE tg_id=?", (modifier,modifier,user_id))
            else:
                await self._sqlite.execute("UPDATE users SET credits=credits+? WHERE tg_id=?", (tariff["credits"],user_id))
            await self._sqlite.commit(); return True
        except Exception:
            await self._sqlite.rollback(); raise

    async def tariff_revenue(self) -> dict:
        q = "SELECT tariff_code,currency,COUNT(*) AS count,COALESCE(SUM(amount),0) AS total FROM payments WHERE status='paid' GROUP BY tariff_code,currency"
        if self.is_pg:
            async with self._pool.acquire() as conn: rows = await conn.fetch(q)
        else:
            async with self._sqlite.execute(q) as cur: rows = await cur.fetchall()
        return {(r["tariff_code"],r["currency"]): {"count":r["count"],"total":r["total"]} for r in rows}

    async def admin_add_credits(self, user_id: int, amount: int):
        if self.is_pg:
            async with self._pool.acquire() as conn: await conn.execute("UPDATE users SET credits=credits+$2 WHERE tg_id=$1", user_id, amount)
        else:
            await self._sqlite.execute("UPDATE users SET credits=credits+? WHERE tg_id=?", (amount,user_id)); await self._sqlite.commit()

    async def admin_add_pro_days(self, user_id: int, days: int):
        if self.is_pg:
            async with self._pool.acquire() as conn: await conn.execute("UPDATE users SET subscription_until=GREATEST(COALESCE(subscription_until,NOW()),NOW())+($2 * INTERVAL '1 day') WHERE tg_id=$1", user_id, days)
        else:
            await self._sqlite.execute("UPDATE users SET subscription_until=CASE WHEN subscription_until IS NULL OR subscription_until<CURRENT_TIMESTAMP THEN datetime('now',?) ELSE datetime(subscription_until,?) END WHERE tg_id=?", (f"+{days} days",f"+{days} days",user_id)); await self._sqlite.commit()

    async def admin_reset_balance(self, user_id: int):
        if self.is_pg:
            async with self._pool.acquire() as conn: await conn.execute("UPDATE users SET credits=0,subscription_until=NULL,pro_scans_today=0,pro_scans_reset_date=NULL WHERE tg_id=$1", user_id)
        else:
            await self._sqlite.execute("UPDATE users SET credits=0,subscription_until=NULL,pro_scans_today=0,pro_scans_reset_date=NULL WHERE tg_id=?", (user_id,)); await self._sqlite.commit()

    async def get_stats(self) -> dict:
        queries = {
            "users": "SELECT COUNT(*) FROM users",
            "scans": "SELECT COUNT(*) FROM analyses",
            "paid": "SELECT COUNT(*) FROM orders WHERE status = 'paid'",
            "stars_sum": "SELECT COALESCE(SUM(amount), 0) FROM orders WHERE status = 'paid' AND provider = 'stars'",
            "sbp_sum": "SELECT COALESCE(SUM(amount), 0) FROM orders WHERE status = 'paid' AND provider = 'rollypay_sbp'",
            "open_tickets": "SELECT COUNT(*) FROM support_tickets WHERE status = 'open'",
        }
        result = {}
        if self.is_pg:
            async with self._pool.acquire() as conn:
                for k, q in queries.items():
                    result[k] = await conn.fetchval(q)
        else:
            for k, q in queries.items():
                async with self._sqlite.execute(q) as cur:
                    result[k] = (await cur.fetchone())[0]
        return result


db = Database()
