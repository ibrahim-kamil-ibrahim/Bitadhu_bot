"""
Telegram Shop backend: FastAPI + aiogram 3 webhook + PostgreSQL (psycopg).
Run:  uvicorn main:app --host 0.0.0.0 --port $PORT
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import io
import json
import logging
import os
import random
import re
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timezone
from urllib.parse import parse_qsl

import psycopg
from psycopg.rows import dict_row
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    WebAppInfo,
)
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

# Config (all from environment variables, never hard-code secrets)
BOT_TOKEN = os.environ.get("BOT_TOKEN", "000000000:REPLACE_ME_WITH_REAL_BOT_TOKEN")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
WEBAPP_URL = os.environ.get("WEBAPP_URL", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET") or hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:48]
USE_POLLING = os.getenv("USE_POLLING", "0") == "1"
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
SHOP_NAME = os.getenv("SHOP_NAME", "Dukaana Koo")
CURRENCY = os.getenv("CURRENCY", "ETB")
CACHE_TTL = int(os.getenv("PRODUCT_CACHE_SECONDS", "60"))
ORDER_RATE_LIMIT = int(os.getenv("ORDER_RATE_LIMIT", "5"))
ORDER_RATE_WINDOW = int(os.getenv("ORDER_RATE_WINDOW", "60"))
TELEBIRR_ACCOUNT = os.environ.get("TELEBIRR_ACCOUNT", "")
CBE_BIRR_ACCOUNT = os.environ.get("CBE_BIRR_ACCOUNT", "")
MAX_BODY_BYTES = 65536

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("shop")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
router = Router()
dp.include_router(router)

# --------------------------------------------------------------------------
# PostgreSQL layer (blocking psycopg calls -> always run in a thread)
# --------------------------------------------------------------------------
PRODUCT_FIELDS = ["id", "name", "category", "price", "image", "description", "stock", "active"]
ORDER_FIELDS = ["order_id", "created_at", "user_id", "username", "name", "phone",
                "address", "note", "items", "total", "status", "payment_status", "payment_photo",
                "delivery_pin", "driver_id", "delivery_city", "delivery_fee"]
USER_FIELDS = ["user_id", "username", "first_name", "joined"]

_product_cache = {"at": 0.0, "data": None}


def _db_conn():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not set")
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def init_db_sync() -> None:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS products (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT '',
                    price DOUBLE PRECISION NOT NULL DEFAULT 0,
                    image TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    stock INTEGER,
                    active BOOLEAN NOT NULL DEFAULT TRUE
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    username TEXT NOT NULL DEFAULT '',
                    name TEXT NOT NULL DEFAULT '',
                    phone TEXT NOT NULL DEFAULT '',
                    address TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    items TEXT NOT NULL DEFAULT '',
                    total DOUBLE PRECISION NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'new',
                    payment_status TEXT NOT NULL DEFAULT 'pending',
                    payment_photo TEXT NOT NULL DEFAULT ''
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
                    first_name TEXT NOT NULL DEFAULT '',
                    joined TEXT NOT NULL DEFAULT ''
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS drivers (
                    driver_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    phone TEXT NOT NULL DEFAULT '',
                    active BOOLEAN NOT NULL DEFAULT TRUE,
                    added_at TEXT NOT NULL DEFAULT ''
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS delivery_cities (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    fee DOUBLE PRECISION NOT NULL DEFAULT 0,
                    active BOOLEAN NOT NULL DEFAULT TRUE
                )
            """)
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_pin TEXT NOT NULL DEFAULT ''")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS driver_id TEXT NOT NULL DEFAULT ''")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_city TEXT NOT NULL DEFAULT ''")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_fee DOUBLE PRECISION NOT NULL DEFAULT 0")
        conn.commit()


def _truthy(v) -> bool:
    return str(v).strip().lower() in {"true", "1", "yes", "eeyyee", "x", "\u2713"}


def _format_image_urls(raw: str) -> str:
    parts = []
    base = PUBLIC_URL.rstrip("/")
    for item in (raw or "").split(","):
        u = item.strip()
        if not u:
            continue
        if u.startswith(("http://", "https://", "/")):
            parts.append(u)
        else:
            parts.append(f"{base}/api/image/{u}" if base else f"/api/image/{u}")
    return ", ".join(parts)


def _row_to_product(r: dict) -> dict:
    stock = r.get("stock")
    return {
        "id": str(r.get("id", "")).strip(),
        "name": str(r.get("name", "") or "").strip(),
        "category": str(r.get("category", "") or "").strip() or "Kan biraa",
        "price": float(r.get("price", 0) or 0),
        "image": _format_image_urls(str(r.get("image", "") or "").strip()),
        "description": str(r.get("description", "") or "").strip(),
        "stock": int(stock) if stock is not None and str(stock).strip() != "" else None,
        "active": bool(r.get("active", True)),
    }


def _load_products_sync() -> list[dict]:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id,name,category,price,image,description,stock,active FROM products WHERE active = TRUE ORDER BY id")
            rows = cur.fetchall()
    out = []
    for r in rows:
        p = _row_to_product(r)
        if not p["id"] or p["price"] < 0:
            continue
        out.append(p)
    return out


def _load_products_sync_all() -> list[dict]:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id,name,category,price,image,description,stock,active FROM products ORDER BY id")
            return [dict(r) for r in cur.fetchall()]


async def get_products(force: bool = False) -> list[dict]:
    if not force and _product_cache["data"] is not None and time.time() - _product_cache["at"] < CACHE_TTL:
        return _product_cache["data"]
    try:
        data = await asyncio.to_thread(_load_products_sync)
    except Exception:
        log.exception("db read failed; using cached products")
        if _product_cache["data"] is not None:
            return _product_cache["data"]
        raise
    _product_cache["at"] = time.time()
    _product_cache["data"] = data
    return data


def invalidate_product_cache() -> None:
    _product_cache["at"] = 0.0
    _product_cache["data"] = None


# --------------------------------------------------------------------------
# Telegram initData validation (prevents fake orders)
# --------------------------------------------------------------------------
def validate_init_data(init_data: str, max_age: int = 86400) -> dict:
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received = pairs.pop("hash")
        check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received):
            raise ValueError("bad hash")
        if time.time() - int(pairs.get("auth_date", 0)) > max_age:
            raise ValueError("expired")
        user = json.loads(pairs["user"])
        if not isinstance(user, dict) or "id" not in user:
            raise ValueError("bad user")
        return user
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
        raise HTTPException(status_code=401, detail=f"Invalid Telegram session: {e}")


# --------------------------------------------------------------------------
# API models
# --------------------------------------------------------------------------
class Item(BaseModel):
    id: str
    qty: int = Field(ge=1, le=50)


class Customer(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    phone: str = Field(min_length=7, max_length=20)
    address: str = Field(default="", max_length=200)
    note: str = Field(default="", max_length=300)
    delivery_method: str = Field(default="delivery", max_length=30)
    city_id: str = Field(default="", max_length=60)


class OrderIn(BaseModel):
    initData: str
    customer: Customer
    items: list[Item] = Field(min_length=1, max_length=30)


# --------------------------------------------------------------------------
# Order / stock helpers (blocking DB calls run in a thread)
# --------------------------------------------------------------------------
def money(v: float) -> str:
    v = float(v)
    if v.is_integer():
        return f"{v:,.0f} {CURRENCY}"
    return f"{v:,.2f} {CURRENCY}"


def new_order_id() -> str:
    return datetime.now().strftime("%y%m%d") + "-" + str(random.randint(1000, 9999))


_order_lock = asyncio.Lock()


def _append_order_sync(row: dict) -> None:
    cols = ORDER_FIELDS
    vals = [row.get(c, "") for c in cols]
    placeholders = ", ".join(["%s"] * len(cols))
    sql = f"INSERT INTO orders ({', '.join(cols)}) VALUES ({placeholders})"
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, vals)
        conn.commit()


def _delete_order_sync(order_id: str) -> None:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM orders WHERE order_id = %s", (order_id,))
        conn.commit()


def _find_order_sync(order_id: str):
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM orders WHERE order_id = %s", (order_id,))
            row = cur.fetchone()
            return dict(row) if row else None


def _set_order_status_sync(order_id: str, status: str):
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE orders SET status=%s WHERE order_id=%s RETURNING *", (status, order_id))
            row = cur.fetchone()
        conn.commit()
    return dict(row) if row else None


def _set_payment_status_sync(order_id: str, status: str):
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE orders SET payment_status=%s WHERE order_id=%s RETURNING *", (status, order_id))
            row = cur.fetchone()
        conn.commit()
    return dict(row) if row else None


def _set_order_photo_sync(order_id: str, file_id: str):
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE orders SET payment_photo=%s WHERE order_id=%s RETURNING *", (file_id, order_id))
            row = cur.fetchone()
        conn.commit()
    return dict(row) if row else None


def _recent_orders_sync(n: int | None = 20) -> list[dict]:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            if n is None:
                cur.execute("SELECT * FROM orders ORDER BY created_at DESC")
            else:
                cur.execute("SELECT * FROM orders ORDER BY created_at DESC LIMIT %s", (n,))
            rows = cur.fetchall()
    # return oldest->newest to preserve existing behavior
    return [dict(r) for r in reversed(rows)]


def _orders_for_user_sync(user_id: str, n: int = 5) -> list[dict]:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM orders WHERE user_id = %s ORDER BY created_at DESC LIMIT %s",
                (str(user_id), n),
            )
            rows = cur.fetchall()
    return [dict(r) for r in reversed(rows)]


def _decrement_stock_sync(deltas: dict[str, int]) -> None:
    """Atomically decrement stock. Raises ValueError if insufficient."""
    with _db_conn() as conn:
        with conn.cursor() as cur:
            for pid, delta in deltas.items():
                cur.execute("SELECT stock FROM products WHERE id=%s FOR UPDATE", (pid,))
                row = cur.fetchone()
                if row is None:
                    raise ValueError(f"unknown product {pid}")
                stock = row.get("stock")
                if stock is None or str(stock).strip() == "":
                    continue  # unlimited
                current = int(stock)
                if current < delta:
                    raise ValueError(f"insufficient stock for {pid}")
                cur.execute("UPDATE products SET stock=%s WHERE id=%s", (current - delta, pid))
        conn.commit()


def _add_user_sync(u) -> None:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (user_id, username, first_name, joined)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (user_id) DO NOTHING
                """,
                (str(u.id), getattr(u, "username", "") or "", getattr(u, "first_name", "") or "",
                 datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
        conn.commit()


def _all_user_ids_sync() -> list[int]:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM users")
            rows = cur.fetchall()
    out = []
    for r in rows:
        v = str(r.get("user_id", "")).strip()
        if v.lstrip("-").isdigit():
            out.append(int(v))
    return out


def _add_product_sync(pid, name, category, price, image, description, stock, active=True):
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO products (id,name,category,price,image,description,stock,active)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (id) DO UPDATE SET
                  name=EXCLUDED.name, category=EXCLUDED.category, price=EXCLUDED.price,
                  image=EXCLUDED.image, description=EXCLUDED.description,
                  stock=EXCLUDED.stock, active=EXCLUDED.active
                """,
                (str(pid), name, category, float(price), image or "", description or "", stock, bool(active)),
            )
        conn.commit()


def _set_product_stock_sync(pid, stock: int):
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE products SET stock=%s WHERE id=%s", (int(stock), str(pid)))
            if cur.rowcount == 0:
                raise ValueError(f"unknown product {pid}")
        conn.commit()


def _toggle_product_sync(pid: str) -> bool:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active FROM products WHERE id=%s", (str(pid),))
            row = cur.fetchone()
            if row is None:
                raise ValueError(f"unknown product {pid}")
            new_active = not bool(row.get("active"))
            cur.execute("UPDATE products SET active=%s WHERE id=%s", (new_active, str(pid)))
        conn.commit()
    return new_active


def _delete_product_sync(pid: str):
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM products WHERE id=%s", (str(pid),))
            if cur.rowcount == 0:
                raise ValueError(f"unknown product {pid}")
        conn.commit()


def _get_product_sync(pid: str) -> dict | None:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id,name,category,price,image,description,stock,active FROM products WHERE id=%s", (str(pid),))
            row = cur.fetchone()
            return dict(row) if row else None


_EDITABLE_PRODUCT_FIELDS = {"name", "category", "price", "image", "description", "stock", "active"}


def _update_product_field_sync(pid: str, field: str, value) -> dict:
    if field not in _EDITABLE_PRODUCT_FIELDS:
        raise ValueError(f"invalid field {field}")
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(f"UPDATE products SET {field}=%s WHERE id=%s RETURNING *", (value, str(pid)))
            row = cur.fetchone()
            if row is None:
                raise ValueError(f"unknown product {pid}")
        conn.commit()
    return dict(row)


def _add_driver_sync(driver_id: str, name: str, phone: str) -> None:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO drivers (driver_id, name, phone, active, added_at)
                VALUES (%s, %s, %s, TRUE, %s)
                ON CONFLICT (driver_id) DO UPDATE SET
                  name=EXCLUDED.name, phone=EXCLUDED.phone, active=TRUE
                """,
                (str(driver_id), name, phone, datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
        conn.commit()


def _list_drivers_sync(active_only: bool = False) -> list[dict]:
    sql = "SELECT driver_id,name,phone,active,added_at FROM drivers"
    if active_only:
        sql += " WHERE active = TRUE"
    sql += " ORDER BY added_at DESC"
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return [dict(r) for r in cur.fetchall()]


def _get_driver_sync(driver_id: str) -> dict | None:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT driver_id,name,phone,active,added_at FROM drivers WHERE driver_id=%s", (str(driver_id),))
            row = cur.fetchone()
            return dict(row) if row else None


def _link_driver_by_phone_sync(telegram_id: str, phone: str) -> dict | None:
    digits = re.sub(r"\D", "", phone or "")
    tail = digits[-9:] if len(digits) >= 9 else digits
    if not tail:
        return None
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT driver_id,name,phone,active FROM drivers WHERE active = TRUE")
            rows = cur.fetchall()
            match = None
            for r in rows:
                rd = re.sub(r"\D", "", r.get("phone", "") or "")
                if rd.endswith(tail) or (len(rd) >= 9 and digits.endswith(rd[-9:])):
                    match = dict(r)
                    break
            if not match:
                return None
            old_id = match["driver_id"]
            if old_id != str(telegram_id):
                cur.execute("UPDATE drivers SET driver_id=%s WHERE driver_id=%s", (str(telegram_id), old_id))
                cur.execute("UPDATE orders SET driver_id=%s WHERE driver_id=%s", (str(telegram_id), old_id))
                match["driver_id"] = str(telegram_id)
        conn.commit()
    return match


def _toggle_driver_sync(driver_id: str) -> bool:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active FROM drivers WHERE driver_id=%s", (str(driver_id),))
            row = cur.fetchone()
            if row is None:
                raise ValueError(f"unknown driver {driver_id}")
            new_active = not bool(row.get("active"))
            cur.execute("UPDATE drivers SET active=%s WHERE driver_id=%s", (new_active, str(driver_id)))
        conn.commit()
    return new_active


def _delete_driver_sync(driver_id: str) -> None:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM drivers WHERE driver_id=%s", (str(driver_id),))
            if cur.rowcount == 0:
                raise ValueError(f"unknown driver {driver_id}")
        conn.commit()


def _update_driver_sync(driver_id: str, name: str, phone: str) -> dict:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE drivers SET name=%s, phone=%s WHERE driver_id=%s RETURNING driver_id,name,phone,active,added_at",
                (name, phone, str(driver_id)),
            )
            row = cur.fetchone()
            if row is None:
                raise ValueError(f"unknown driver {driver_id}")
        conn.commit()
    return dict(row)


def _list_cities_sync(active_only: bool = False) -> list[dict]:
    sql = "SELECT id,name,fee,active FROM delivery_cities"
    if active_only:
        sql += " WHERE active = TRUE"
    sql += " ORDER BY name"
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return [dict(r) for r in cur.fetchall()]


def _get_city_sync(cid: str) -> dict | None:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id,name,fee,active FROM delivery_cities WHERE id=%s", (str(cid),))
            row = cur.fetchone()
            return dict(row) if row else None


def _save_city_sync(cid: str, name: str, fee: float, active: bool = True) -> dict:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO delivery_cities (id, name, fee, active)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET
                  name=EXCLUDED.name, fee=EXCLUDED.fee, active=EXCLUDED.active
                RETURNING id,name,fee,active
                """,
                (str(cid), name, float(fee), bool(active)),
            )
            row = cur.fetchone()
        conn.commit()
    return dict(row)


def _toggle_city_sync(cid: str) -> bool:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active FROM delivery_cities WHERE id=%s", (str(cid),))
            row = cur.fetchone()
            if row is None:
                raise ValueError(f"unknown city {cid}")
            new_active = not bool(row.get("active"))
            cur.execute("UPDATE delivery_cities SET active=%s WHERE id=%s", (new_active, str(cid)))
        conn.commit()
    return new_active


def _delete_city_sync(cid: str) -> None:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM delivery_cities WHERE id=%s", (str(cid),))
            if cur.rowcount == 0:
                raise ValueError(f"unknown city {cid}")
        conn.commit()


def _set_order_pin_sync(order_id: str, pin: str) -> dict | None:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE orders SET delivery_pin=%s WHERE order_id=%s RETURNING *", (pin, order_id))
            row = cur.fetchone()
        conn.commit()
    return dict(row) if row else None


def _assign_driver_sync(order_id: str, driver_id: str) -> dict | None:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE orders SET driver_id=%s WHERE order_id=%s RETURNING *", (str(driver_id), order_id))
            row = cur.fetchone()
        conn.commit()
    return dict(row) if row else None


def _driver_orders_sync(driver_id: str, include_done: bool = False) -> list[dict]:
    sql = "SELECT * FROM orders WHERE driver_id=%s"
    if not include_done:
        sql += " AND status NOT IN ('delivered','cancelled')"
    sql += " ORDER BY created_at DESC LIMIT 30"
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (str(driver_id),))
            return [dict(r) for r in cur.fetchall()]


def _verify_delivery_pin_sync(order_id: str, driver_id: str, pin: str) -> tuple[bool, dict | None]:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM orders WHERE order_id=%s", (order_id,))
            row = cur.fetchone()
            if not row:
                return False, None
            if str(row.get("driver_id", "")) != str(driver_id):
                return False, dict(row)
            expected = str(row.get("delivery_pin", "")).strip()
            if not expected or expected != str(pin).strip():
                return False, dict(row)
            cur.execute("UPDATE orders SET status='delivered' WHERE order_id=%s RETURNING *", (order_id,))
            updated = cur.fetchone()
        conn.commit()
    return True, dict(updated) if updated else dict(row)


class SlidingWindowRateLimiter:
    def __init__(self, limit: int, window: int):
        self.limit = limit
        self.window = window
        self.hits: dict[str, list[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = [t for t in self.hits.setdefault(key, []) if now - t < self.window]
        if len(q) >= self.limit:
            return False
        q.append(now)
        self.hits[key] = q
        return True


rate_limiter = SlidingWindowRateLimiter(ORDER_RATE_LIMIT, ORDER_RATE_WINDOW)


def is_admin(user_id) -> bool:
    try:
        return int(user_id) in ADMIN_IDS
    except (TypeError, ValueError):
        return False


def _order_row_to_dict(row) -> dict:
    if isinstance(row, dict):
        return {k: row.get(k, "") for k in ORDER_FIELDS}
    d = {}
    for i, h in enumerate(ORDER_FIELDS):
        if isinstance(row, (list, tuple)) and i < len(row):
            d[h] = row[i]
    return d


# --------------------------------------------------------------------------
# FastAPI app
# --------------------------------------------------------------------------
from fastapi.responses import JSONResponse


@asynccontextmanager
async def lifespan(app: FastAPI):
    if DATABASE_URL:
        await asyncio.to_thread(init_db_sync)
        log.info("Database initialized")
    else:
        log.warning("DATABASE_URL not set: skipping DB initialization")
    task = None
    if USE_POLLING:
        await bot.delete_webhook(drop_pending_updates=True)
        task = asyncio.create_task(dp.start_polling(bot))
    elif PUBLIC_URL:
        await bot.set_webhook(f"{PUBLIC_URL}/webhook", secret_token=WEBHOOK_SECRET,
                              drop_pending_updates=True)
        log.info("Webhook set: %s/webhook", PUBLIC_URL)
    else:
        log.warning("PUBLIC_URL not set: webhook not registered")
    yield
    if task is not None:
        task.cancel()
    await bot.session.close()


app = FastAPI(title="Telegram Shop API", lifespan=lifespan)


@app.middleware("http")
async def body_size_limit(request: Request, call_next):
    if request.method == "POST":
        cl = request.headers.get("content-length")
        if cl is not None and int(cl) > MAX_BODY_BYTES:
            return JSONResponse(status_code=413, content={"detail": "Request body too large"})
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
)


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/config")
async def config():
    return {"shop_name": SHOP_NAME, "currency": CURRENCY}


@app.get("/api/products")
async def products():
    try:
        return await get_products()
    except Exception:
        log.exception("products failed")
        raise HTTPException(status_code=502, detail="Products unavailable: database error")


@app.get("/api/image/{file_id}")
async def proxy_image(file_id: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,200}", file_id):
        raise HTTPException(status_code=400, detail="Invalid file_id")
    try:
        tg_file = await bot.get_file(file_id)
        if not tg_file.file_path:
            raise HTTPException(status_code=404, detail="Image not found")
        buf = io.BytesIO()
        await bot.download_file(tg_file.file_path, destination=buf)
        ext = tg_file.file_path.rsplit(".", 1)[-1].lower() if "." in tg_file.file_path else ""
        media = {"png": "image/png", "webp": "image/webp", "gif": "image/gif"}.get(ext, "image/jpeg")
        return Response(
            content=buf.getvalue(),
            media_type=media,
            headers={"Cache-Control": "public, max-age=86400"},
        )
    except HTTPException:
        raise
    except Exception:
        log.exception("image proxy failed for %s", file_id)
        raise HTTPException(status_code=404, detail="Image unavailable")


@app.get("/api/my-orders")
async def my_orders(request: Request, initData: str = ""):
    user = validate_init_data(initData)
    rows = await asyncio.to_thread(_orders_for_user_sync, str(user["id"]), 5)
    return [_order_row_to_dict(r) for r in rows]


@app.post("/api/orders")
async def create_order(body: OrderIn):
    user = validate_init_data(body.initData)
    uid = str(user.get("id", ""))
    if not rate_limiter.allow(uid):
        raise HTTPException(status_code=429,
                             detail="Too many orders from this account. Wait a minute.")
    catalog = await get_products(force=True)
    by_id = {p["id"]: p for p in catalog}
    lines, total = [], 0.0
    for it in body.items:
        p = by_id.get(it.id)
        if p is None:
            raise HTTPException(status_code=400, detail=f"Unknown product: {it.id}")
        if p["stock"] is not None and it.qty > p["stock"]:
            raise HTTPException(status_code=409,
                                 detail=f"Only {p['stock']} left in stock for {p['name']}")
        sub = p["price"] * it.qty
        total += sub
        lines.append({"id": p["id"], "name": p["name"], "qty": it.qty,
                      "price": p["price"], "sub": sub})

    
    order_id = new_order_id()
    c = body.customer
    dmethod = "Pickup" if (c.delivery_method or "").strip().lower() == "pickup" else "Delivery"
    delivery_city = ""
    delivery_fee = 0.0
    if dmethod == "Delivery" and c.city_id.strip():
        city = await asyncio.to_thread(_get_city_sync, c.city_id.strip())
        if not city or not bool(city.get("active", True)):
            raise HTTPException(status_code=400, detail="Invalid or inactive delivery city")
        delivery_city = str(city.get("name", ""))
        delivery_fee = float(city.get("fee", 0) or 0)
        total += delivery_fee
        lines.append({"id": "delivery", "name": f"Delivery ({delivery_city})", "qty": 1, "price": delivery_fee, "sub": delivery_fee})
    city_tag = f" - {delivery_city}" if delivery_city else ""
    extra_addr = f" {c.address}" if c.address and c.address.strip() != delivery_city else ""
    addr_display = f"[{dmethod}{city_tag}]{extra_addr}"
    items_text = "; ".join(f"{l['name']} x{l['qty']}" for l in lines)
    row = {
        "order_id": order_id,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "user_id": uid,
        "username": user.get("username", "") or "",
        "name": c.name,
        "phone": c.phone,
        "address": addr_display,
        "note": c.note,
        "items": items_text,
        "total": total,
        "status": "new",
        "payment_status": "pending",
        "payment_photo": "",
        "delivery_pin": "",
        "driver_id": "",
        "delivery_city": delivery_city,
        "delivery_fee": delivery_fee,
    }
    async with _order_lock:
        await asyncio.to_thread(_append_order_sync, row)
        try:
            deltas = {l["id"]: l["qty"] for l in lines if l["id"] != "delivery"}
            await asyncio.to_thread(_decrement_stock_sync, deltas)
        except Exception as exc:
            await asyncio.to_thread(_delete_order_sync, order_id)
            raise HTTPException(status_code=409, detail=f"Order could not be placed: {exc}")
    invalidate_product_cache()
    await _notify_order(user, order_id, lines, total, {"name": c.name, "phone": c.phone, "address": addr_display, "delivery": dmethod})
    return {"ok": True, "order_id": order_id, "total": total}


# --------------------------------------------------------------------------
# Admin & Driver Web App API
# --------------------------------------------------------------------------
def _get_init_data(request: Request) -> str:
    return request.headers.get("X-Telegram-Init-Data") or request.query_params.get("initData", "")


def _require_admin(request: Request) -> dict:
    user = validate_init_data(_get_init_data(request))
    if not is_admin(user.get("id")):
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


async def _require_driver(request: Request) -> dict:
    user = validate_init_data(_get_init_data(request))
    drv = await asyncio.to_thread(_get_driver_sync, str(user.get("id", "")))
    if not drv or not bool(drv.get("active", True)):
        raise HTTPException(status_code=403, detail="Active driver account required")
    return {"user": user, "driver": drv}


class StatusIn(BaseModel):
    status: str


class AssignIn(BaseModel):
    driver_id: str


class ProductIn(BaseModel):
    id: str = ""
    name: str = Field(min_length=2, max_length=120)
    category: str = Field(default="General", max_length=80)
    price: float = Field(ge=0)
    image: str = Field(default="", max_length=1000)
    description: str = Field(default="", max_length=1000)
    stock: int | None = None
    active: bool = True


class DriverIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    phone: str = Field(min_length=7, max_length=30)
    driver_id: str = ""


class VerifyPinIn(BaseModel):
    pin: str = Field(min_length=4, max_length=4)


class CityIn(BaseModel):
    id: str = ""
    name: str = Field(min_length=2, max_length=80)
    fee: float = Field(ge=0)
    active: bool = True


@app.get("/api/cities")
async def api_public_cities():
    return await asyncio.to_thread(_list_cities_sync, True)


@app.get("/api/admin/cities")
async def api_admin_cities(request: Request):
    _require_admin(request)
    return await asyncio.to_thread(_list_cities_sync, False)


@app.post("/api/admin/cities")
async def api_admin_save_city(body: CityIn, request: Request):
    _require_admin(request)
    cid = body.id.strip() or str(int(time.time() * 1000))
    city = await asyncio.to_thread(_save_city_sync, cid, body.name.strip(), float(body.fee), body.active)
    return {"ok": True, "city": city}


@app.post("/api/admin/cities/{cid}/toggle")
async def api_admin_toggle_city(cid: str, request: Request):
    _require_admin(request)
    try:
        new_active = await asyncio.to_thread(_toggle_city_sync, cid)
    except ValueError:
        raise HTTPException(status_code=404, detail="City not found")
    return {"ok": True, "active": new_active}


@app.delete("/api/admin/cities/{cid}")
async def api_admin_delete_city(cid: str, request: Request):
    _require_admin(request)
    try:
        await asyncio.to_thread(_delete_city_sync, cid)
    except ValueError:
        raise HTTPException(status_code=404, detail="City not found")
    return {"ok": True}


@app.get("/api/admin/orders")
async def api_admin_orders(request: Request):
    _require_admin(request)
    rows = await asyncio.to_thread(_recent_orders_sync, 100)
    out = []
    for r in reversed(rows):
        d = _order_row_to_dict(r)
        if d.get("payment_photo"):
            d["payment_photo_url"] = _format_image_urls(d["payment_photo"])
        out.append(d)
    return out


@app.post("/api/admin/orders/{order_id}/status")
async def api_admin_order_status(order_id: str, body: StatusIn, request: Request):
    _require_admin(request)
    status = body.status.strip().lower()
    if status not in STATUS_MSG:
        raise HTTPException(status_code=400, detail="Invalid status")
    row = await asyncio.to_thread(_set_order_status_sync, order_id, status)
    if not row:
        raise HTTPException(status_code=404, detail="Order not found")
    d = _order_row_to_dict(row)
    extra_cust = ""
    if status == "shipped":
        pin = str(d.get("delivery_pin", "")).strip() or f"{random.randint(1000, 9999)}"
        await asyncio.to_thread(_set_order_pin_sync, order_id, pin)
        d["delivery_pin"] = pin
        extra_cust = f"\n\n\U0001F510 Delivery PIN: <b>{pin}</b>\nGive this code to the driver when your order arrives."
    try:
        await bot.send_message(int(d.get("user_id")), f"#{esc(order_id)}\n{STATUS_MSG[status]}{extra_cust}")
    except Exception:
        pass
    return {"ok": True, "order": d}


@app.post("/api/admin/orders/{order_id}/assign")
async def api_admin_assign_driver(order_id: str, body: AssignIn, request: Request):
    _require_admin(request)
    row = await asyncio.to_thread(_assign_driver_sync, order_id, body.driver_id)
    if not row:
        raise HTTPException(status_code=404, detail="Order not found")
    d = _order_row_to_dict(row)
    if not str(d.get("delivery_pin", "")).strip():
        pin = f"{random.randint(1000, 9999)}"
        await asyncio.to_thread(_set_order_pin_sync, order_id, pin)
        d["delivery_pin"] = pin
        try:
            await bot.send_message(int(d.get("user_id")), f"#{esc(order_id)}\n\U0001F69A Driver assigned!\n\U0001F510 Delivery PIN: <b>{pin}</b>\nGive this code to the driver when your order arrives.")
        except Exception:
            pass
    try:
        await bot.send_message(int(body.driver_id), _format_driver_order(d), reply_markup=driver_order_kb(order_id))
    except Exception:
        pass
    return {"ok": True, "order": d}


@app.post("/api/admin/orders/{order_id}/payment")
async def api_admin_payment(order_id: str, body: StatusIn, request: Request):
    _require_admin(request)
    status = "confirmed" if body.status == "confirmed" else "rejected"
    row = await asyncio.to_thread(_set_payment_status_sync, order_id, status)
    if not row:
        raise HTTPException(status_code=404, detail="Order not found")
    d = _order_row_to_dict(row)
    msg = "Payment confirmed. Thank you." if status == "confirmed" else "Payment was not confirmed. Please contact the shop."
    try:
        await bot.send_message(int(d.get("user_id")), f"#{esc(order_id)}\n{msg}")
    except Exception:
        pass
    return {"ok": True, "order": d}


@app.get("/api/admin/products")
async def api_admin_products(request: Request):
    _require_admin(request)
    rows = await asyncio.to_thread(_load_products_sync_all)
    out = []
    for r in rows:
        p = _row_to_product(r)
        p["raw_image"] = str(r.get("image", "") or "").strip()
        out.append(p)
    return out


@app.post("/api/admin/products")
async def api_admin_save_product(body: ProductIn, request: Request):
    _require_admin(request)
    pid = body.id.strip() or str(int(time.time()))
    await asyncio.to_thread(
        _add_product_sync, pid, body.name.strip(), body.category.strip() or "General",
        float(body.price), body.image.strip(), body.description.strip(), body.stock, body.active,
    )
    invalidate_product_cache()
    return {"ok": True, "id": pid}


@app.post("/api/admin/products/{pid}/toggle")
async def api_admin_toggle_product(pid: str, request: Request):
    _require_admin(request)
    try:
        new_active = await asyncio.to_thread(_toggle_product_sync, pid)
    except ValueError:
        raise HTTPException(status_code=404, detail="Product not found")
    invalidate_product_cache()
    return {"ok": True, "active": new_active}


@app.delete("/api/admin/products/{pid}")
async def api_admin_delete_product(pid: str, request: Request):
    _require_admin(request)
    try:
        await asyncio.to_thread(_delete_product_sync, pid)
    except ValueError:
        raise HTTPException(status_code=404, detail="Product not found")
    invalidate_product_cache()
    return {"ok": True}


@app.get("/api/admin/drivers")
async def api_admin_drivers(request: Request):
    _require_admin(request)
    return await asyncio.to_thread(_list_drivers_sync, False)


@app.post("/api/admin/drivers")
async def api_admin_add_driver(body: DriverIn, request: Request):
    _require_admin(request)
    digits = re.sub(r"\D", "", body.phone)
    if len(digits) < 7:
        raise HTTPException(status_code=400, detail="Invalid phone number")
    did = body.driver_id.strip() or digits
    await asyncio.to_thread(_add_driver_sync, did, body.name.strip(), body.phone.strip())
    return {"ok": True, "driver_id": did}


@app.post("/api/admin/drivers/{did}")
async def api_admin_update_driver(did: str, body: DriverIn, request: Request):
    _require_admin(request)
    digits = re.sub(r"\D", "", body.phone)
    if len(digits) < 7:
        raise HTTPException(status_code=400, detail="Invalid phone number")
    try:
        drv = await asyncio.to_thread(_update_driver_sync, did, body.name.strip(), body.phone.strip())
    except ValueError:
        raise HTTPException(status_code=404, detail="Driver not found")
    return {"ok": True, "driver": drv}


@app.post("/api/admin/drivers/{did}/toggle")
async def api_admin_toggle_driver(did: str, request: Request):
    _require_admin(request)
    try:
        new_active = await asyncio.to_thread(_toggle_driver_sync, did)
    except ValueError:
        raise HTTPException(status_code=404, detail="Driver not found")
    return {"ok": True, "active": new_active}


@app.delete("/api/admin/drivers/{did}")
async def api_admin_delete_driver(did: str, request: Request):
    _require_admin(request)
    try:
        await asyncio.to_thread(_delete_driver_sync, did)
    except ValueError:
        raise HTTPException(status_code=404, detail="Driver not found")
    return {"ok": True}


@app.get("/api/admin/stats")
async def api_admin_stats(request: Request):
    _require_admin(request)
    rows = await asyncio.to_thread(_recent_orders_sync, 500)
    now = datetime.now(timezone.utc)
    today_str = now.date().isoformat()
    today_n, today_rev, week_n, week_rev, pending_n = 0, 0.0, 0, 0.0, 0
    for r in rows:
        d = _order_row_to_dict(r)
        st = str(d.get("status", "")).lower()
        if st in ("new", "confirmed", "shipped"):
            pending_n += 1
        if st == "cancelled":
            continue
        tot = float(d.get("total", 0) or 0)
        ts = str(d.get("created_at", ""))
        if ts.startswith(today_str):
            today_n += 1
            today_rev += tot
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if (now - dt).days < 7:
                week_n += 1
                week_rev += tot
        except Exception:
            pass
    return {"today_orders": today_n, "today_revenue": today_rev, "week_orders": week_n, "week_revenue": week_rev, "pending_orders": pending_n}


@app.get("/api/driver/orders")
async def api_driver_orders(request: Request):
    ctx = await _require_driver(request)
    did = str(ctx["driver"]["driver_id"])
    rows = await asyncio.to_thread(_driver_orders_sync, did, True)
    safe_orders = []
    for r in rows:
        d = _order_row_to_dict(r)
        d.pop("delivery_pin", None)
        safe_orders.append(d)
    return {"driver": ctx["driver"], "orders": safe_orders}


@app.post("/api/driver/orders/{order_id}/verify")
async def api_driver_verify(order_id: str, body: VerifyPinIn, request: Request):
    ctx = await _require_driver(request)
    did = str(ctx["driver"]["driver_id"])
    ok, order = await asyncio.to_thread(_verify_delivery_pin_sync, order_id, did, body.pin)
    if not ok:
        raise HTTPException(status_code=400, detail="Wrong PIN or order not assigned to you")
    if order:
        try:
            await bot.send_message(int(order.get("user_id")), f"#{esc(order_id)}\n\u2705 Your order has been delivered! Thank you.")
        except Exception:
            pass
        for admin in ADMIN_IDS:
            try:
                await bot.send_message(int(admin), f"\u2705 Order <b>#{esc(order_id)}</b> delivered and verified with PIN.")
            except Exception:
                pass
    return {"ok": True}


# --------------------------------------------------------------------------
# Bot UI strings (Afaan Oromoo default; Amharic and English parity)
# --------------------------------------------------------------------------
L = {
    "om": {
        "webapp": "\U0001F6CD Dukaana banuu",
        "ok": "\u2705", "ship": "\U0001F69A", "bad": "\u274C",
        "start": "Baga nagaan dhufte, <b>{name}</b>! <b>{shop}</b> keessatti oomisha filadhuu fi ajajuu dandeessa.",
        "help": "/start - Dukaana banuu\n/help - Gargaarsa\n/myorders - Ajajawwan koo",
        "help_admin": "\n\n<b>Admin</b>\n/orders - Ajaja dhiyoo 5\n/addproduct - Oomisha dabali\n/editproduct &lt;id&gt; - Oomisha gulaali\n/products - Oomisha hunda\n/delproduct &lt;id&gt; - Oomisha haqi\n/setstock &lt;id&gt; &lt;lakk&gt; - Kuusaa jijjiiri\n/adddriver &lt;id&gt; &lt;maqaa&gt; &lt;bilbila&gt; - Driver dabali\n/drivers - Driver hunda\n/broadcast &lt;ergaa&gt; - Ergaa hundaaf\n/stats - Istaatiksii\n/refresh - Oomisha haaromsi",
        "pay_shot": "Suuraa kaffaltii (screenshot) ergi.",
        "pay_ok": "Kaffaltiin mirkanaa'eera. Galatoomaa!",
        "pay_bad": "Kaffaltiin hin mirkanoofne. Maaloo suuqii qunnamaa.",
        "status_confirmed": "\u2705 Ajajni kee mirkanaa'eera. Nu qopheessaa jirra.",
        "status_shipped": "\U0001F69A Ajajni kee ergameera. Galatoomaa!",
        "status_cancelled": "\u274C Ajajni kee haqameera. Gaaffii yoo qabaatte nu qunnamaa.",
    },
    "am": {
        "webapp": "\U0001F6CD ሱቁን ክፈት",
        "ok": "\u2705", "ship": "\U0001F69A", "bad": "\u274C",
        "start": "እንኳን ደህና መጡ <b>{name}</b>! በ <b>{shop}</b> ምርት ይምረጡ እና ይዘዙ።",
        "help": "/start - ሱቁን ክፈት\n/help - እገዛ\n/myorders - ትዕዛዞቼ",
        "help_admin": "\n\n<b>አስተዳዳሪ</b>\n/orders - የቅርብ 5 ትዕዛዞች\n/addproduct - ምርት ጨምር\n/editproduct &lt;id&gt; - ምርት አስተካክል\n/products - ሁሉም ምርቶች\n/delproduct &lt;id&gt; - ምርት ሰርዝ\n/setstock &lt;id&gt; &lt;ቁጥር&gt; - ክምችት ቀይር\n/adddriver &lt;id&gt; &lt;ስም&gt; &lt;ስልክ&gt; - ሹፌር ጨምር\n/drivers - ሁሉም ሹፌሮች\n/broadcast &lt;መልእክት&gt; - ለሁሉም ላክ\n/stats - ስታቲስቲክስ\n/refresh - ምርቶችን አድስ",
        "pay_shot": "የክፍያ ስክሪንሾት ይላኩ።",
        "pay_ok": "ክፍያው ተረጋግጧል። እናመሰግናለን!",
        "pay_bad": "ክፍያው አልተረጋገጠም። እባክዎ ሱቁን ያነጋግሩ።",
        "status_confirmed": "\u2705 ትዕዛዝዎ ተረጋግጧል። በመዘጋጀት ላይ ነው።",
        "status_shipped": "\U0001F69A ትዕዛዝዎ ተልኳል። እናመሰግናለን!",
        "status_cancelled": "\u274C ትዕዛዝዎ ተሰርዟል። ጥያቄ ካለዎት ያነጋግሩን።",
    },
    "en": {
        "webapp": "\U0001F6CD\uFE0F Open Shop",
        "ok": "\u2705", "ship": "\U0001F69A", "bad": "\u274C",
        "start": (
            "\U0001F44B Welcome, <b>{name}</b>!\n\n"
            "\u2728 <b>{shop}</b>\n"
            "\u2022 Browse products &amp; live prices\n"
            "\u2022 Place your order in seconds\n"
            "\u2022 Track orders anytime with /myorders\n\n"
            "\U0001F447 Tap <b>Open Shop</b> below to get started!"
        ),
        "help": "/start - Open shop\n/help - Help\n/myorders - My orders",
        "help_admin": "\n\n<b>Admin</b>\n/orders - Last 5 orders\n/addproduct - Add a product\n/editproduct &lt;id&gt; - Edit product\n/products - List products\n/delproduct &lt;id&gt; - Delete product\n/setstock &lt;id&gt; &lt;n&gt; - Set stock\n/adddriver &lt;id&gt; &lt;name&gt; &lt;phone&gt; - Add driver\n/drivers - List drivers\n/broadcast &lt;msg&gt; - Message all users\n/stats - Statistics\n/refresh - Refresh products",
        "pay_shot": "Send a screenshot of your payment.",
        "pay_ok": "Payment confirmed. Thank you!",
        "pay_bad": "Payment not confirmed. Please contact the shop.",
        "status_confirmed": "\u2705 Your order is confirmed. We are preparing it.",
        "status_shipped": "\U0001F69A Your order is on the way. Thank you!",
        "status_cancelled": "\u274C Your order was cancelled. Contact us if you have questions.",
    },
}


def tr(key: str) -> str:
    return L.get(LOCALE, L["en"]).get(key, key)


LOCALE = os.getenv("BOT_LOCALE", "en")


class ProductForm(StatesGroup):
    name = State()
    category = State()
    price = State()
    photo = State()
    description = State()
    stock = State()


class EditProductForm(StatesGroup):
    value = State()


class DeliveryPinForm(StatesGroup):
    pin = State()


class AddDriverForm(StatesGroup):
    name = State()
    phone = State()


def esc(s) -> str:
    return html.escape(str(s), quote=True)


async def bot_send(chat_id, text: str, reply_markup=None, parse_mode=ParseMode.HTML):
    await bot.send_message(chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode)


def webapp_kb() -> InlineKeyboardMarkup | None:
    if not WEBAPP_URL:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=tr("webapp"), web_app=WebAppInfo(url=WEBAPP_URL))],
        [
            InlineKeyboardButton(text="\U0001F4E6 My Orders", callback_data="u:myorders"),
            InlineKeyboardButton(text="\u2753 Help", callback_data="u:help"),
        ],
    ])


def admin_kb(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=tr("ok") + " Confirm", callback_data=f"o:confirmed:{order_id}"),
            InlineKeyboardButton(text=tr("ship") + " Ship", callback_data=f"o:shipped:{order_id}"),
            InlineKeyboardButton(text=tr("bad") + " Cancel", callback_data=f"o:cancelled:{order_id}"),
        ],
        [
            InlineKeyboardButton(text="\U0001F464 Assign Driver", callback_data=f"o:assign:{order_id}"),
        ],
    ])


def driver_kb(driver_id: str, active: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Deactivate" if active else "Activate", callback_data=f"d:toggle:{driver_id}"),
        InlineKeyboardButton(text="Delete", callback_data=f"d:del:{driver_id}"),
    ]])


def driver_order_kb(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="\u2705 Confirm Delivery (Enter PIN)", callback_data=f"drv:pin:{order_id}"),
    ]])


def _format_driver_order(d: dict) -> str:
    return (
        f"\U0001F69A <b>Delivery #{esc(d.get('order_id', ''))}</b>\n\n"
        f"{esc(d.get('items', ''))}\n"
        f"<b>Total: {money(float(d.get('total', 0) or 0))}</b>\n\n"
        f"\U0001F464 {esc(d.get('name', ''))}\n"
        f"\U0001F4DE {esc(d.get('phone', ''))}\n"
        f"\U0001F4CD {esc(d.get('address', ''))}"
    )


def product_kb(pid: str, active: bool) -> InlineKeyboardMarkup:
    toggle_label = "Deactivate" if active else "Activate"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Edit", callback_data=f"p:edit:{pid}"),
            InlineKeyboardButton(text=toggle_label, callback_data=f"p:toggle:{pid}"),
        ],
        [
            InlineKeyboardButton(text=tr("set_stock"), callback_data=f"p:stock:{pid}"),
            InlineKeyboardButton(text=tr("del"), callback_data=f"p:del:{pid}"),
        ],
    ])


def edit_product_kb(pid: str, active: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Name", callback_data=f"e:name:{pid}"),
            InlineKeyboardButton(text="Category", callback_data=f"e:category:{pid}"),
            InlineKeyboardButton(text="Price", callback_data=f"e:price:{pid}"),
        ],
        [
            InlineKeyboardButton(text="Photo", callback_data=f"e:image:{pid}"),
            InlineKeyboardButton(text="Description", callback_data=f"e:description:{pid}"),
            InlineKeyboardButton(text="Stock", callback_data=f"e:stock:{pid}"),
        ],
        [
            InlineKeyboardButton(text="Set Unactive" if active else "Set Active", callback_data=f"e:active:{pid}"),
            InlineKeyboardButton(text="Done", callback_data=f"e:done:{pid}"),
        ],
    ])


def _format_product_card(p: dict) -> str:
    active = bool(p.get("active", True))
    stock = p.get("stock")
    stock_txt = "unlimited" if stock is None or str(stock).strip() == "" else str(stock)
    status_txt = "active" if active else "unactive"
    return (
        f"<b>{esc(p.get('name', ''))}</b> (<code>{esc(p.get('id', ''))}</code>)\n"
        f"Category: {esc(p.get('category', ''))} | {money(float(p.get('price', 0) or 0))}\n"
        f"Stock: {esc(stock_txt)} | Status: <b>{status_txt}</b>"
    )


def pay_kb(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=tr("pay_ok"), callback_data=f"pay:ok:{order_id}"),
        InlineKeyboardButton(text=tr("pay_bad"), callback_data=f"pay:bad:{order_id}"),
    ]])


# --------------------------------------------------------------------------
# Telegram handlers
# --------------------------------------------------------------------------
STATUS_MSG = {
    "confirmed": tr("status_confirmed"),
    "shipped": tr("status_shipped"),
    "cancelled": tr("status_cancelled"),
}


async def _notify_order(user: dict, order_id: str, lines: list[dict], total: float,
                        customer: dict):
    detail = "\n".join(
        f"{esc(l['name'])} x{l['qty']} = {money(l['sub'])}" for l in lines)
    uname = f"@{user['username']}" if user.get("username") else f"id {user['id']}"
    admin_text = (f"<b>New Order #{esc(order_id)}</b> ({esc(customer.get('delivery', 'Delivery'))})\n\n{detail}\n\n"
                  f"<b>Total: {money(total)}</b>\n\n"
                  f"{esc(customer['name'])} ({esc(uname)})\n"
                  f"{esc(customer['phone'])}\n{esc(customer['address'])}")
    for admin in ADMIN_IDS:
        try:
            await bot_send(int(admin), admin_text, reply_markup=admin_kb(order_id))
        except Exception:
            log.warning("could not notify admin %s", admin)
    # Customer confirmation + payment instructions
    confirm = (f"Ajajni kee fudhatameera!\n<b>#{esc(order_id)}</b>\n\n{detail}\n\n"
               f"<b>Waliigala: {money(total)}</b>")
    parts = []
    if TELEBIRR_ACCOUNT:
        parts.append(f"Telebirr: <b>{esc(TELEBIRR_ACCOUNT)}</b>")
    if CBE_BIRR_ACCOUNT:
        parts.append(f"CBE Birr: <b>{esc(CBE_BIRR_ACCOUNT)}</b>")
    if parts:
        confirm += "\n\n" + "\n".join(parts) + "\n\n" + tr("pay_shot")
    else:
        confirm += "\n\nTidhaan siif bilbilla."
    try:
        await bot_send(int(user["id"]), confirm)
    except Exception:
        log.warning("could not send confirmation to customer")


@router.callback_query(F.data.startswith("u:"))
async def cb_user_menu(c: CallbackQuery):
    action = c.data.split(":", 1)[1]
    await c.answer()
    if action == "help":
        text = tr("help") + (tr("help_admin") if is_admin(c.from_user.id) else "")
        await c.message.answer(text)
    elif action == "myorders":
        try:
            rows = await asyncio.to_thread(_orders_for_user_sync, str(c.from_user.id), 5)
        except Exception:
            return await c.message.answer("Could not load orders.")
        if not rows:
            return await c.message.answer("You have no orders yet.")
        for r in rows:
            d = _order_row_to_dict(r)
            await c.message.answer(
                f"<b>#{esc(d.get('order_id',''))}</b> · {esc(d.get('status',''))}\n"
                f"{esc(d.get('items',''))}\n<b>{money(float(d.get('total',0) or 0))}</b>"
            )


_not_cmd = ~(F.text & F.text.startswith("/"))


@router.message.middleware()
async def _clear_state_on_command(handler, event: Message, data: dict):
    if event.text and event.text.startswith("/"):
        st = data.get("state")
        if st is not None:
            await st.clear()
    return await handler(event, data)


@router.message(CommandStart())
async def cmd_start(m: Message):
    try:
        await asyncio.to_thread(_add_user_sync, m.from_user)
    except Exception:
        log.warning("could not save user")
    text = tr("start").format(name=esc(m.from_user.first_name or ""), shop=esc(SHOP_NAME))
    await m.answer(text, reply_markup=webapp_kb())


@router.message(Command("help"))
async def cmd_help(m: Message):
    text = tr("help")
    if is_admin(m.from_user.id):
        text += tr("help_admin")
    await m.answer(text)


@router.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Hiddu" if False else "Cancelled")


def _admin_filter():
    return F.from_user.id.in_(ADMIN_IDS)




@router.message(Command("admin"), _admin_filter())
async def cmd_admin_panel(m: Message):
    if not WEBAPP_URL:
        return await m.answer("WEBAPP_URL is not configured.")
    url = f"{WEBAPP_URL.rstrip('/')}/admin.html"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="\u2699\uFE0F Open Admin Panel", web_app=WebAppInfo(url=url))
    ]])
    await m.answer("<b>Admin Dashboard</b>\nManage orders, products, drivers, and stats:", reply_markup=kb)


@router.message(Command("orders"), _admin_filter())
async def cmd_orders(m: Message, command: CommandObject):
    arg = (command.args or "").strip().lower()
    limit = None if arg == "all" else (int(arg) if arg.isdigit() and int(arg) > 0 else 20)
    try:
        rows = await asyncio.to_thread(_recent_orders_sync, limit)
    except Exception:
        log.exception("orders failed")
        return await m.answer("Error loading orders.")
    if not rows:
        return await m.answer("No orders yet.")
    for r in rows:
        d = _order_row_to_dict(r)
        drv = f" | driver: {esc(d.get('driver_id',''))}" if d.get("driver_id") else ""
        addr = f"\n\U0001F4CD {esc(d.get('address',''))}" if d.get("address") else ""
        await m.answer(
            f"<b>#{esc(d.get('order_id',''))}</b> | {esc(d.get('status',''))} | pay:{esc(d.get('payment_status',''))}{drv}\n"
            f"\U0001F464 {esc(d.get('name',''))} ({esc(d.get('phone',''))}){addr}\n"
            f"{esc(d.get('items',''))}\n<b>{money(float(d.get('total',0) or 0))}</b>",
            reply_markup=admin_kb(d.get("order_id", "")),
        )


@router.message(Command("refresh"), _admin_filter())
async def cmd_refresh(m: Message):
    try:
        data = await get_products(force=True)
    except Exception:
        log.exception("refresh failed")
        return await m.answer("Refresh failed.")
    await m.answer(f"Refreshed. {len(data)} products.")


@router.message(Command("broadcast"), _admin_filter())
async def cmd_broadcast(m: Message, command: CommandObject):
    if not command.args:
        return await m.answer("Usage: /broadcast &lt;message&gt;")
    try:
        ids = await asyncio.to_thread(_all_user_ids_sync)
    except Exception:
        log.exception("broadcast load users failed")
        return await m.answer("Could not load users.")
    ok = fail = 0
    for uid in ids:
        try:
            await bot.send_message(uid, command.args, reply_markup=webapp_kb())
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)
    await m.answer(f"Sent: {ok}. Failed: {fail}.")


@router.message(Command("stats"), _admin_filter())
async def cmd_stats(m: Message):
    try:
        rows = await asyncio.to_thread(_recent_orders_sync, 2000)
    except Exception:
        log.exception("stats failed")
        return await m.answer("Stats unavailable.")
    now = datetime.now(UTC)
    today = now.strftime("%Y-%m-%d")
    week_ago = now.timestamp() - 7 * 86400
    today_n = today_rev = week_n = week_rev = 0.0
    product_counts: dict[str, int] = {}
    for r in rows:
        d = _order_row_to_dict(r)
        created = str(d.get("created_at", ""))
        try:
            total = float(d.get("total", 0) or 0)
        except Exception:
            total = 0.0
        is_today = created.startswith(today)
        is_week = False
        try:
            c = created.strip()
            ts = datetime.fromisoformat(c.replace("Z", "+00:00") if c.endswith("Z") else c).timestamp()
            is_week = ts >= week_ago
        except Exception:
            is_week = is_today
        if is_today:
            today_n += 1
            today_rev += total
        if is_week:
            week_n += 1
            week_rev += total
            for part in str(d.get("items", "")).split(";"):
                part = part.strip()
                if not part or " x" not in part:
                    continue
                name, q = part.rsplit(" x", 1)
                try:
                    product_counts[name.strip()] = product_counts.get(name.strip(), 0) + int(q)
                except Exception:
                    product_counts[name.strip()] = product_counts.get(name.strip(), 0) + 1
    top = sorted(product_counts.items(), key=lambda x: -x[1])[:5]
    top_lines = "\n".join(f"- {esc(n)}: {c}" for n, c in top) or "-"
    await m.answer(
        f"<b>Stats</b>\nToday: {int(today_n)} orders / {money(today_rev)}\n"
        f"Last 7 days: {int(week_n)} orders / {money(week_rev)}\n\n<b>Top 5 products (7 days)</b>\n{top_lines}"
    )


@router.message(Command("myorders"))
async def cmd_myorders(m: Message):
    try:
        rows = await asyncio.to_thread(_orders_for_user_sync, str(m.from_user.id), 5)
    except Exception:
        log.exception("myorders failed")
        return await m.answer("Could not load orders.")
    if not rows:
        return await m.answer("No orders yet. /start")
    lines = []
    for r in rows:
        d = _order_row_to_dict(r)
        lines.append(
            f"<b>#{esc(d.get('order_id',''))}</b> - {esc(d.get('status',''))} - {money(float(d.get('total',0) or 0))}"
        )
    await m.answer("<b>Your last orders</b>\n" + "\n".join(lines))


# --- Add product FSM (admin) ---
@router.message(Command("addproduct"), _admin_filter())
async def cmd_addproduct(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(ProductForm.name)
    await m.answer("Product name?")


@router.message(ProductForm.name, _admin_filter(), _not_cmd)
async def addp_name(m: Message, state: FSMContext):
    name = (m.text or "").strip()
    if len(name) < 2:
        return await m.answer("Enter a valid name.")
    await state.update_data(name=name)
    await state.set_state(ProductForm.category)
    await m.answer("Category? (e.g. Nyaata, Uffata)")


@router.message(ProductForm.category, _admin_filter(), _not_cmd)
async def addp_category(m: Message, state: FSMContext):
    cat = (m.text or "").strip() or "Kan biraa"
    await state.update_data(category=cat)
    await state.set_state(ProductForm.price)
    await m.answer("Price? (numbers only)")


@router.message(ProductForm.price, _admin_filter(), _not_cmd)
async def addp_price(m: Message, state: FSMContext):
    try:
        price = float((m.text or "").replace(",", "").strip())
        if price < 0 or price > 10**9:
            raise ValueError
    except Exception:
        return await m.answer("Enter a valid price (number).")
    await state.update_data(price=price)
    await state.set_state(ProductForm.photo)
    await m.answer("Send a product photo, or type a public image URL (or '-' to skip).")


@router.message(ProductForm.photo, _admin_filter(), _not_cmd)
async def addp_photo(m: Message, state: FSMContext):
    image = ""
    if m.photo:
        image = m.photo[-1].file_id
    else:
        txt = (m.text or "").strip()
        if txt and txt != "-":
            image = txt
    await state.update_data(image=image)
    await state.set_state(ProductForm.description)
    await m.answer("Description? (or '-' to skip)")


@router.message(ProductForm.description, _admin_filter(), _not_cmd)
async def addp_desc(m: Message, state: FSMContext):
    desc = (m.text or "").strip()
    if desc == "-":
        desc = ""
    await state.update_data(description=desc)
    await state.set_state(ProductForm.stock)
    await m.answer("Stock? (number, or '-' for unlimited)")


@router.message(ProductForm.stock, _admin_filter(), _not_cmd)
async def addp_stock(m: Message, state: FSMContext):
    raw = (m.text or "").strip()
    stock = None
    if raw and raw != "-":
        if not raw.isdigit():
            return await m.answer("Enter a whole number for stock, or '-' for unlimited.")
        stock = int(raw)
    data = await state.get_data()
    await state.clear()
    pid = str(int(time.time()))
    try:
        await asyncio.to_thread(
            _add_product_sync, pid, data["name"], data["category"], data["price"],
            data.get("image", ""), data.get("description", ""), stock, True,
        )
        invalidate_product_cache()
    except Exception:
        log.exception("add product failed")
        return await m.answer("Failed to save product.")
    await m.answer(f"Product added. id={pid}")


@router.message(Command("editproduct"), _admin_filter())
async def cmd_editproduct(m: Message, command: CommandObject):
    pid = (command.args or "").strip()
    if not pid:
        return await m.answer("Usage: /editproduct &lt;product_id&gt;")
    try:
        p = await asyncio.to_thread(_get_product_sync, pid)
    except Exception:
        log.exception("editproduct load failed")
        return await m.answer("Could not load product.")
    if not p:
        return await m.answer(f"Product not found: {esc(pid)}")
    active = bool(p.get("active", True))
    await m.answer(_format_product_card(p), reply_markup=edit_product_kb(pid, active))


_EDIT_PROMPTS = {
    "name": "Send the new product name (or /cancel):",
    "category": "Send the new category (or /cancel):",
    "price": "Send the new price (number, or /cancel):",
    "image": "Send the new photo or image URL (or '-' to clear, /cancel to abort):",
    "description": "Send the new description (or '-' to clear, /cancel to abort):",
    "stock": "Send the new stock (whole number, or '-' for unlimited, /cancel to abort):",
}


@router.message(EditProductForm.value, _admin_filter(), _not_cmd)
async def editp_value(m: Message, state: FSMContext):
    data = await state.get_data()
    pid = data.get("pid", "")
    field = data.get("field", "")
    if field == "price":
        try:
            val = float((m.text or "").replace(",", "").strip())
            if val < 0:
                raise ValueError
        except ValueError:
            return await m.answer("Enter a valid non-negative number for price.")
    elif field == "stock":
        raw = (m.text or "").strip()
        if raw == "-":
            val = None
        elif raw.isdigit():
            val = int(raw)
        else:
            return await m.answer("Enter a whole number for stock, or '-' for unlimited.")
    elif field == "image":
        if m.photo:
            val = m.photo[-1].file_id
        else:
            txt = (m.text or "").strip()
            val = "" if txt == "-" else txt
    elif field == "description":
        txt = (m.text or "").strip()
        val = "" if txt == "-" else txt
    elif field in ("name", "category"):
        val = (m.text or "").strip()
        if not val:
            return await m.answer(f"Please send a non-empty {field}.")
    else:
        await state.clear()
        return await m.answer("Unknown edit field.")

    try:
        p = await asyncio.to_thread(_update_product_field_sync, pid, field, val)
        invalidate_product_cache()
    except Exception:
        log.exception("edit product failed")
        await state.clear()
        return await m.answer("Failed to update product.")
    await state.clear()
    await m.answer(
        f"Updated <b>{esc(field)}</b>.\n\n{_format_product_card(p)}",
        reply_markup=edit_product_kb(pid, bool(p.get("active", True))),
    )


@router.message(Command("products"), _admin_filter())
async def cmd_products(m: Message):
    try:
        rows = await asyncio.to_thread(_load_products_sync_all)
    except Exception:
        log.exception("list products failed")
        return await m.answer("Could not load products.")
    if not rows:
        return await m.answer("No products.")
    for p in rows[:30]:
        active = _truthy(p.get("active", "TRUE"))
        pid = str(p.get("id", ""))
        txt = (
            f"<b>{esc(p.get('name',''))}</b> ({esc(pid)})\n"
            f"{money(float(p.get('price',0) or 0))} | stock: {esc(p.get('stock',''))} | "
            f"{'active' if active else 'hidden'}"
        )
        await m.answer(txt, reply_markup=product_kb(pid, active))


@router.message(Command("delproduct"), _admin_filter())
async def cmd_delproduct(m: Message, command: CommandObject):
    pid = (command.args or "").strip()
    if not pid:
        return await m.answer("Usage: /delproduct &lt;id&gt;")
    try:
        await asyncio.to_thread(_delete_product_sync, pid)
        invalidate_product_cache()
    except Exception:
        log.exception("delproduct failed")
        return await m.answer("Could not delete product.")
    await m.answer(f"Deleted {esc(pid)}.")


@router.message(Command("setstock"), _admin_filter())
async def cmd_setstock(m: Message, command: CommandObject):
    args = (command.args or "").split()
    if len(args) != 2 or not args[1].isdigit():
        return await m.answer("Usage: /setstock &lt;product_id&gt; &lt;number&gt;")
    pid, stock = args[0], int(args[1])
    try:
        await asyncio.to_thread(_set_product_stock_sync, pid, stock)
        invalidate_product_cache()
    except Exception:
        log.exception("setstock failed")
        return await m.answer("Failed to update stock.")
    await m.answer(f"Stock updated: {esc(pid)} = {stock}")


@router.message(Command("myid"))
async def cmd_myid(m: Message):
    await m.answer(f"Your Telegram ID: <code>{m.from_user.id}</code>")


@router.message(Command("adddriver"), _admin_filter())
async def cmd_adddriver(m: Message, command: CommandObject, state: FSMContext):
    parts = (command.args or "").strip().split(maxsplit=2)
    if len(parts) >= 3 and parts[0].lstrip("-").isdigit():
        did, name, phone = parts[0], parts[1], parts[2]
        try:
            await asyncio.to_thread(_add_driver_sync, did, name, phone)
        except Exception:
            log.exception("adddriver failed")
            return await m.answer("Failed to save driver.")
        await m.answer(f"Driver saved: <b>{esc(name)}</b> ({esc(phone)})")
        try:
            await bot.send_message(int(did), "You have been registered as a delivery driver! Send /driver anytime to see your assigned deliveries.")
        except Exception:
            pass
        return
    await state.set_state(AddDriverForm.name)
    await m.answer("Driver Full Name? (or /cancel)")


@router.message(AddDriverForm.name, _admin_filter(), _not_cmd)
async def adddrv_name(m: Message, state: FSMContext):
    name = (m.text or "").strip()
    if len(name) < 2:
        return await m.answer("Please enter the driver's full name:")
    await state.update_data(name=name)
    await state.set_state(AddDriverForm.phone)
    await m.answer("Driver Phone Number? (e.g. 0911223344)")


@router.message(AddDriverForm.phone, _admin_filter(), _not_cmd)
async def adddrv_phone(m: Message, state: FSMContext):
    phone = (m.text or "").strip()
    digits = re.sub(r"\D", "", phone)
    if len(digits) < 7:
        return await m.answer("Please enter a valid phone number:")
    data = await state.get_data()
    name = data.get("name", "")
    await state.clear()
    did = digits
    try:
        await asyncio.to_thread(_add_driver_sync, did, name, phone)
    except Exception:
        log.exception("adddriver failed")
        return await m.answer("Failed to save driver.")
    await m.answer(
        f"\u2705 Driver added: <b>{esc(name)}</b> ({esc(phone)})\n\n"
        f"<i>Tip: Ask the driver to open the bot and send /driver to link their Telegram account.</i>"
    )


@router.message(Command("drivers"), _admin_filter())
async def cmd_drivers(m: Message):
    try:
        rows = await asyncio.to_thread(_list_drivers_sync, False)
    except Exception:
        log.exception("list drivers failed")
        return await m.answer("Could not load drivers.")
    if not rows:
        return await m.answer("No drivers registered. Add one with /adddriver")
    for d in rows[:30]:
        active = bool(d.get("active", True))
        did = str(d.get("driver_id", ""))
        txt = f"\U0001F69A <b>{esc(d.get('name',''))}</b>\n\U0001F4DE {esc(d.get('phone',''))} | {'active' if active else 'unactive'}"
        await m.answer(txt, reply_markup=driver_kb(did, active))


@router.message(Command("driver"))
@router.message(Command("mydeliveries"))
async def cmd_driver(m: Message):
    did = str(m.from_user.id)
    try:
        drv = await asyncio.to_thread(_get_driver_sync, did)
    except Exception:
        return await m.answer("Could not check driver status.")
    if not drv or not bool(drv.get("active", True)):
        kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="\U0001F4F1 Link my phone number", request_contact=True)]],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        return await m.answer(
            "Tap <b>Link my phone number</b> below to activate your driver account:",
            reply_markup=kb,
        )
    if WEBAPP_URL:
        url = f"{WEBAPP_URL.rstrip('/')}/driver.html"
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="\U0001F69A Open Driver App", web_app=WebAppInfo(url=url))
        ]])
        await m.answer(f"Welcome, <b>{esc(drv['name'])}</b>!", reply_markup=kb)
    rows = await asyncio.to_thread(_driver_orders_sync, did)
    if not rows:
        return await m.answer("No active deliveries assigned to you right now.")
    for r in rows:
        d = _order_row_to_dict(r)
        await m.answer(_format_driver_order(d), reply_markup=driver_order_kb(d.get("order_id", "")))


@router.message(F.contact)
async def on_driver_contact(m: Message):
    if not m.contact or not m.contact.phone_number:
        return
    if m.contact.user_id and m.contact.user_id != m.from_user.id:
        return await m.answer("Please share your own phone number.")
    drv = await asyncio.to_thread(_link_driver_by_phone_sync, str(m.from_user.id), m.contact.phone_number)
    if not drv:
        return await m.answer("This phone number is not registered as an active driver.", reply_markup=ReplyKeyboardRemove())
    await m.answer(
        f"\u2705 Welcome, <b>{esc(drv['name'])}</b>! Your driver account is now linked. Send /driver anytime.",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.message(DeliveryPinForm.pin, _not_cmd)
async def drv_enter_pin(m: Message, state: FSMContext):
    data = await state.get_data()
    order_id = data.get("order_id", "")
    pin = (m.text or "").strip()
    if not pin.isdigit() or len(pin) != 4:
        return await m.answer("Enter the 4-digit PIN from the customer (or /cancel):")
    try:
        ok, order = await asyncio.to_thread(_verify_delivery_pin_sync, order_id, str(m.from_user.id), pin)
    except Exception:
        log.exception("verify pin failed")
        await state.clear()
        return await m.answer("Failed to verify PIN.")
    if not ok:
        return await m.answer("Wrong PIN (or order not assigned to you). Ask the customer and try again, or /cancel:")
    await state.clear()
    await m.answer(f"\u2705 Delivery confirmed for <b>#{esc(order_id)}</b>!")
    if order:
        try:
            await bot.send_message(int(order.get("user_id")), f"#{esc(order_id)}\n\u2705 Your order has been delivered! Thank you.")
        except Exception:
            pass
        for admin in ADMIN_IDS:
            try:
                await bot.send_message(int(admin), f"\u2705 Order <b>#{esc(order_id)}</b> delivered and verified with PIN.")
            except Exception:
                pass


# --- Callbacks ---
@router.callback_query(F.data.startswith("o:"))
async def cb_status(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Not allowed", show_alert=True)
    _, action, order_id = c.data.split(":", 2)
    if action == "assign":
        drivers = await asyncio.to_thread(_list_drivers_sync, True)
        if not drivers:
            return await c.answer("No active drivers. Add one with /adddriver", show_alert=True)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"\U0001F69A {d['name']} ({d['phone']})", callback_data=f"assign:{order_id}:{d['driver_id']}")]
            for d in drivers[:10]
        ])
        await c.answer()
        return await c.message.answer(f"Select driver for <b>#{esc(order_id)}</b>:", reply_markup=kb)

    status = action
    if status not in STATUS_MSG:
        return await c.answer("Bad status", show_alert=True)
    try:
        row = await asyncio.to_thread(_set_order_status_sync, order_id, status)
    except Exception:
        log.exception("status update failed")
        return await c.answer("Failed", show_alert=True)
    if not row:
        return await c.answer("Order not found", show_alert=True)
    d = _order_row_to_dict(row)
    extra_cust = ""
    if status == "shipped":
        pin = str(d.get("delivery_pin", "")).strip() or f"{random.randint(1000, 9999)}"
        await asyncio.to_thread(_set_order_pin_sync, order_id, pin)
        extra_cust = f"\n\n\U0001F510 Delivery PIN: <b>{pin}</b>\nGive this code to the driver when your order arrives."
    try:
        await bot.send_message(int(d.get("user_id")), f"#{esc(order_id)}\n{STATUS_MSG[status]}{extra_cust}")
    except Exception:
        log.warning("could not notify customer")
    await c.answer(f"Status: {status}")
    try:
        await c.message.edit_text(f"{c.message.html_text}\n\n<i>-> {esc(status)}</i>", reply_markup=admin_kb(order_id))
    except Exception:
        pass


@router.callback_query(F.data.startswith("assign:"))
async def cb_assign(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Not allowed", show_alert=True)
    _, order_id, driver_id = c.data.split(":", 2)
    row = await asyncio.to_thread(_assign_driver_sync, order_id, driver_id)
    if not row:
        return await c.answer("Order not found", show_alert=True)
    d = _order_row_to_dict(row)
    if not str(d.get("delivery_pin", "")).strip():
        pin = f"{random.randint(1000, 9999)}"
        await asyncio.to_thread(_set_order_pin_sync, order_id, pin)
        try:
            await bot.send_message(int(d.get("user_id")), f"#{esc(order_id)}\n\U0001F69A Driver assigned!\n\U0001F510 Delivery PIN: <b>{pin}</b>\nGive this code to the driver when your order arrives.")
        except Exception:
            pass
    drv = await asyncio.to_thread(_get_driver_sync, driver_id)
    try:
        await bot.send_message(int(driver_id), _format_driver_order(d), reply_markup=driver_order_kb(order_id))
    except Exception:
        return await c.answer("Assigned, but could not DM driver (ask driver to /start bot)", show_alert=True)
    await c.answer("Driver assigned")
    try:
        await c.message.edit_text(f"Assigned <b>#{esc(order_id)}</b> to <b>{esc(drv['name'] if drv else driver_id)}</b>.")
    except Exception:
        pass


@router.callback_query(F.data.startswith("d:"))
async def cb_driver_admin(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Not allowed", show_alert=True)
    _, action, did = c.data.split(":", 2)
    try:
        if action == "toggle":
            new_active = await asyncio.to_thread(_toggle_driver_sync, did)
            await c.answer("Active" if new_active else "Unactive")
            await c.message.edit_reply_markup(reply_markup=driver_kb(did, new_active))
        elif action == "del":
            await asyncio.to_thread(_delete_driver_sync, did)
            await c.answer("Deleted")
            await c.message.edit_text(f"Deleted driver {esc(did)}")
    except Exception:
        log.exception("driver admin action failed")
        await c.answer("Failed", show_alert=True)


@router.callback_query(F.data.startswith("drv:"))
async def cb_driver_pin(c: CallbackQuery, state: FSMContext):
    _, action, order_id = c.data.split(":", 2)
    if action == "pin":
        await state.set_state(DeliveryPinForm.pin)
        await state.update_data(order_id=order_id)
        await c.answer()
        await c.message.answer(f"Enter the 4-digit PIN from customer for <b>#{esc(order_id)}</b> (or /cancel):")


@router.callback_query(F.data.startswith("pay:"))
async def cb_pay(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Not allowed", show_alert=True)
    _, action, order_id = c.data.split(":", 2)
    status = "confirmed" if action == "ok" else "rejected"
    try:
        row = await asyncio.to_thread(_set_payment_status_sync, order_id, status)
    except Exception:
        log.exception("payment status failed")
        return await c.answer("Failed", show_alert=True)
    if not row:
        return await c.answer("Order not found", show_alert=True)
    d = _order_row_to_dict(row)
    msg = "Payment confirmed. Thank you." if action == "ok" else "Payment was not confirmed. Please contact the shop."
    try:
        await bot.send_message(int(d.get("user_id")), f"#{esc(order_id)}\n{msg}")
    except Exception:
        log.warning("could not notify customer payment")
    await c.answer(f"Payment: {status}")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@router.callback_query(F.data.startswith("p:"))
async def cb_product(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Not allowed", show_alert=True)
    parts = c.data.split(":", 2)
    action = parts[1]
    pid = parts[2] if len(parts) > 2 else ""
    try:
        if action == "toggle":
            new_active = await asyncio.to_thread(_toggle_product_sync, pid)
            invalidate_product_cache()
            await c.answer("Active" if new_active else "Unactive")
            p = await asyncio.to_thread(_get_product_sync, pid)
            try:
                if p:
                    await c.message.edit_text(_format_product_card(p), reply_markup=product_kb(pid, new_active))
                else:
                    await c.message.edit_reply_markup(reply_markup=product_kb(pid, new_active))
            except Exception:
                pass
        elif action == "edit":
            p = await asyncio.to_thread(_get_product_sync, pid)
            if not p:
                return await c.answer("Product not found", show_alert=True)
            await c.answer()
            await c.message.edit_text(_format_product_card(p), reply_markup=edit_product_kb(pid, bool(p.get("active", True))))
        elif action == "del":
            await asyncio.to_thread(_delete_product_sync, pid)
            invalidate_product_cache()
            await c.answer("Deleted")
            try:
                await c.message.edit_text(f"Deleted {esc(pid)}")
            except Exception:
                pass
        elif action == "stock":
            await c.answer()
            await c.message.answer(f"Send: <code>/setstock {esc(pid)} &lt;number&gt;</code>")
        else:
            await c.answer("Unknown")
    except Exception:
        log.exception("product action failed")
        await c.answer("Failed", show_alert=True)


@router.callback_query(F.data.startswith("e:"))
async def cb_edit_product(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return await c.answer("Not allowed", show_alert=True)
    parts = c.data.split(":", 2)
    field = parts[1] if len(parts) > 1 else ""
    pid = parts[2] if len(parts) > 2 else ""
    try:
        if field == "done":
            await state.clear()
            p = await asyncio.to_thread(_get_product_sync, pid)
            await c.answer("Done")
            try:
                if p:
                    await c.message.edit_text(_format_product_card(p), reply_markup=product_kb(pid, bool(p.get("active", True))))
                else:
                    await c.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
        elif field == "active":
            new_active = await asyncio.to_thread(_toggle_product_sync, pid)
            invalidate_product_cache()
            p = await asyncio.to_thread(_get_product_sync, pid)
            await c.answer("Active" if new_active else "Unactive")
            try:
                if p:
                    await c.message.edit_text(_format_product_card(p), reply_markup=edit_product_kb(pid, new_active))
            except Exception:
                pass
        elif field in _EDIT_PROMPTS:
            await state.set_state(EditProductForm.value)
            await state.update_data(pid=pid, field=field)
            await c.answer()
            await c.message.answer(_EDIT_PROMPTS[field])
        else:
            await c.answer("Unknown")
    except Exception:
        log.exception("edit product callback failed")
        await c.answer("Failed", show_alert=True)


# --- Payment screenshot handler (any photo from a user) ---
@router.message(F.photo)
async def on_photo(m: Message):
    if is_admin(m.from_user.id):
        return
    try:
        rows = await asyncio.to_thread(_orders_for_user_sync, str(m.from_user.id), 1)
    except Exception:
        return
    if not rows:
        return
    d = _order_row_to_dict(rows[-1])
    if str(d.get("payment_status", "")).lower() not in ("pending", "", "none"):
        return
    order_id = d.get("order_id")
    file_id = m.photo[-1].file_id
    try:
        await asyncio.to_thread(_set_order_photo_sync, order_id, file_id)
        await asyncio.to_thread(_set_payment_status_sync, order_id, "proof_submitted")
    except Exception:
        log.exception("save payment photo failed")
    caption = (
        f"Payment proof for <b>#{esc(order_id)}</b>\n"
        f"{esc(d.get('name',''))} {esc(d.get('phone',''))}\nTotal: {money(float(d.get('total',0) or 0))}"
    )
    for admin in ADMIN_IDS:
        try:
            await bot.send_photo(int(admin), file_id, caption=caption, reply_markup=pay_kb(order_id))
        except Exception:
            log.warning("could not forward proof to admin")
    await m.answer("Screenshot received. We will confirm your payment soon.")


# --------------------------------------------------------------------------
# Webhook
# --------------------------------------------------------------------------
@app.post("/webhook")
async def webhook(request: Request, x_telegram_bot_api_secret_token: str | None = Header(default=None)):
    if x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=401, detail="bad secret")
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="too large")
    update = Update.model_validate(json.loads(body), context={"bot": bot})
    await dp.feed_update(bot, update)
    return {"ok": True}
