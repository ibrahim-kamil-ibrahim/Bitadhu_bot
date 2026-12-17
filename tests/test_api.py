import hashlib
import hmac
import json
import os
import time
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

# Minimal env before importing app (token must look valid to aiogram)
os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd")
os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("ADMIN_IDS", "111")
os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("PUBLIC_URL", "")  # no webhook registration on startup

import main  # noqa: E402


def make_init_data(bot_token: str, user: dict, auth_date: int | None = None) -> str:
    if auth_date is None:
        auth_date = int(time.time())
    payload = {"auth_date": str(auth_date), "query_id": "AAHdF6IQAAAAAN0XohDhrOrc", "user": json.dumps(user, separators=(",", ":"))}
    check = "\n".join(f"{k}={payload[k]}" for k in sorted(payload))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    payload["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(payload)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    # Fresh in-memory state per test
    monkeypatch.setattr(main, "BOT_TOKEN", "123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd")
    monkeypatch.setattr(main, "WEBHOOK_SECRET", "test-secret")
    monkeypatch.setattr(main, "ADMIN_IDS", {111})
    monkeypatch.setattr(main, "DATABASE_URL", "")
    monkeypatch.setattr(main, "_product_cache", {"at": 0.0, "data": None})
    main.rate_limiter.hits.clear()

    async def fake_send(*args, **kwargs):
        return None

    monkeypatch.setattr(main.bot, "send_message", fake_send)
    monkeypatch.setattr(main.bot, "send_photo", fake_send)
    yield


@pytest.fixture
def client():
    # TestClient runs lifespan; PUBLIC_URL empty means no webhook set
    with TestClient(main.app) as c:
        yield c


def sample_products():
    return [
        {"id": "1", "name": "Buna", "category": "Nyaata", "price": 100.0, "image": "", "description": "", "stock": 5, "active": True},
        {"id": "2", "name": "Damma", "category": "Nyaata", "price": 50.0, "image": "", "description": "", "stock": None, "active": True},
    ]


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_webhook_bad_secret(client):
    r = client.post("/webhook", json={"update_id": 1}, headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"})
    assert r.status_code == 401


def test_webhook_good_secret(client, monkeypatch):
    calls = {}

    async def fake_feed(bot, update):
        calls["ok"] = True

    monkeypatch.setattr(main.dp, "feed_update", fake_feed)
    # Minimal valid update shape
    update = {"update_id": 1, "message": {"message_id": 1, "date": 1, "chat": {"id": 1, "type": "private"}, "text": "hi"}}
    r = client.post("/webhook", json=update, headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"})
    assert r.status_code == 200
    assert calls.get("ok") is True


def test_initdata_valid(client, monkeypatch):
    products = sample_products()
    async def fake_get_products(force=False):
        return products
    monkeypatch.setattr(main, "get_products", fake_get_products)

    recorded = {}
    async def fake_to_thread(fn, *args, **kwargs):
        name = getattr(fn, "__name__", "")
        if name == "_append_order_sync":
            recorded["row"] = args[0]
            return None
        if name == "_decrement_stock_sync":
            recorded["deltas"] = args[0]
            return None
        return None
    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)

    init = make_init_data("123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", {"id": 42, "username": "u"})
    body = {"initData": init, "customer": {"name": "Abebe", "phone": "0911223344", "address": "Addis"}, "items": [{"id": "1", "qty": 2}]}
    r = client.post("/api/orders", json=body)
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["total"] == 200.0
    # price comes from server catalog (100 * 2)
    assert recorded["row"]["total"] == 200.0
    assert recorded["deltas"] == {"1": 2}


def test_initdata_tampered(client, monkeypatch):
    async def fake_get_products(force=False):
        return sample_products()
    monkeypatch.setattr(main, "get_products", fake_get_products)
    init = make_init_data("123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", {"id": 42})
    # tamper: change a character in the hash so signature no longer matches
    bad = init[:-1] + ("a" if init[-1] != "a" else "b")
    body = {"initData": bad, "customer": {"name": "Abebe", "phone": "0911223344", "address": "Addis"}, "items": [{"id": "1", "qty": 1}]}
    r = client.post("/api/orders", json=body)
    assert r.status_code == 401


def test_initdata_expired(client, monkeypatch):
    async def fake_get_products(force=False):
        return sample_products()
    monkeypatch.setattr(main, "get_products", fake_get_products)
    init = make_init_data("123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", {"id": 42}, auth_date=int(time.time()) - 90000)
    body = {"initData": init, "customer": {"name": "Abebe", "phone": "0911223344", "address": "Addis"}, "items": [{"id": "1", "qty": 1}]}
    r = client.post("/api/orders", json=body)
    assert r.status_code == 401


def test_price_tampering_ignored(client, monkeypatch):
    # client tries to send price; server must ignore and use catalog price
    products = sample_products()
    async def fake_get_products(force=False):
        return products
    monkeypatch.setattr(main, "get_products", fake_get_products)
    recorded = {}
    async def fake_to_thread(fn, *args, **kwargs):
        name = getattr(fn, "__name__", "")
        if name == "_append_order_sync":
            recorded["row"] = args[0]
        return None
    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)

    init = make_init_data("123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", {"id": 42})
    body = {"initData": init, "customer": {"name": "Abebe", "phone": "0911223344", "address": "Addis"},
            "items": [{"id": "1", "qty": 1, "price": 1}]}  # bogus price
    r = client.post("/api/orders", json=body)
    assert r.status_code == 200
    assert r.json()["total"] == 100.0
    assert recorded["row"]["total"] == 100.0


def test_stock_limit(client, monkeypatch):
    async def fake_get_products(force=False):
        return sample_products()  # product 1 stock=5
    monkeypatch.setattr(main, "get_products", fake_get_products)
    init = make_init_data("123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", {"id": 42})
    body = {"initData": init, "customer": {"name": "Abebe", "phone": "0911223344", "address": "Addis"},
            "items": [{"id": "1", "qty": 6}]}
    r = client.post("/api/orders", json=body)
    assert r.status_code == 409


def test_unknown_product(client, monkeypatch):
    async def fake_get_products(force=False):
        return sample_products()
    monkeypatch.setattr(main, "get_products", fake_get_products)
    init = make_init_data("123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", {"id": 42})
    body = {"initData": init, "customer": {"name": "Abebe", "phone": "0911223344", "address": "Addis"},
            "items": [{"id": "999", "qty": 1}]}
    r = client.post("/api/orders", json=body)
    assert r.status_code == 400


def test_format_image_urls(monkeypatch):
    monkeypatch.setattr(main, "PUBLIC_URL", "https://bitadhu-bot.onrender.com")
    assert main._format_image_urls("AgACAgQAAxkBAA123456") == "https://bitadhu-bot.onrender.com/api/image/AgACAgQAAxkBAA123456"
    assert main._format_image_urls("https://example.com/a.jpg") == "https://example.com/a.jpg"
    assert main._format_image_urls("") == ""


def test_image_proxy(client, monkeypatch):
    class FakeFile:
        file_path = "photos/file_0.jpg"

    async def fake_get_file(file_id):
        return FakeFile()

    async def fake_download_file(file_path, destination):
        destination.write(b"fakejpegdata")

    monkeypatch.setattr(main.bot, "get_file", fake_get_file)
    monkeypatch.setattr(main.bot, "download_file", fake_download_file)

    r = client.get("/api/image/AgACAgQAAxkBAA123456")
    assert r.status_code == 200
    assert r.content == b"fakejpegdata"
    assert r.headers["content-type"].startswith("image/jpeg")

    bad = client.get("/api/image/bad")
    assert bad.status_code == 400


def test_product_crud_keyboards_and_card():
    p = {"id": "123", "name": "Buna", "category": "Drink", "price": 75.0, "stock": 10, "active": True}
    card = main._format_product_card(p)
    assert "Buna" in card
    assert "active" in card

    kb = main.product_kb("123", True)
    callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "p:edit:123" in callbacks
    assert "p:toggle:123" in callbacks
    assert "p:stock:123" in callbacks
    assert "p:del:123" in callbacks

    ekb = main.edit_product_kb("123", False)
    ecallbacks = [btn.callback_data for row in ekb.inline_keyboard for btn in row]
    assert "e:name:123" in ecallbacks
    assert "e:price:123" in ecallbacks
    assert "e:active:123" in ecallbacks
    assert "e:done:123" in ecallbacks


def test_driver_keyboards_and_card():
    akb = main.admin_kb("261217-1234")
    acbs = [btn.callback_data for row in akb.inline_keyboard for btn in row]
    assert "o:assign:261217-1234" in acbs

    dkb = main.driver_kb("999", True)
    dcbs = [btn.callback_data for row in dkb.inline_keyboard for btn in row]
    assert "d:toggle:999" in dcbs
    assert "d:del:999" in dcbs

    dokb = main.driver_order_kb("261217-1234")
    docbs = [btn.callback_data for row in dokb.inline_keyboard for btn in row]
    assert "drv:pin:261217-1234" in docbs

    card = main._format_driver_order({
        "order_id": "261217-1234",
        "items": "Buna x1",
        "total": 75.0,
        "name": "Abebe",
        "phone": "0911223344",
        "address": "https://maps.google.com/?q=9.0,38.7",
    })
    assert "261217-1234" in card
    assert "Abebe" in card


def test_admin_api_auth_and_orders(client, monkeypatch):
    # Non-admin rejected
    user_init = make_init_data("123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", {"id": 999})
    r = client.get("/api/admin/orders", headers={"X-Telegram-Init-Data": user_init})
    assert r.status_code == 403

    # Admin accepted
    admin_init = make_init_data("123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", {"id": 111})
    async def fake_to_thread(fn, *args, **kwargs):
        if getattr(fn, "__name__", "") == "_recent_orders_sync":
            return [{"order_id": "261217-0001", "status": "new", "payment_status": "pending", "total": 100.0}]
        return []
    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)

    r2 = client.get("/api/admin/orders", headers={"X-Telegram-Init-Data": admin_init})
    assert r2.status_code == 200
    assert r2.json()[0]["order_id"] == "261217-0001"


def test_driver_api_orders_and_verify(client, monkeypatch):
    drv_init = make_init_data("123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", {"id": 555})

    async def fake_to_thread(fn, *args, **kwargs):
        name = getattr(fn, "__name__", "")
        if name == "_get_driver_sync":
            return {"driver_id": "555", "name": "Abebe", "phone": "0911223344", "active": True}
        if name == "_driver_orders_sync":
            return [{"order_id": "261217-0001", "status": "shipped", "delivery_pin": "4829", "total": 75.0}]
        if name == "_verify_delivery_pin_sync":
            return (args[2] == "4829", {"order_id": "261217-0001", "user_id": "42"})
        return None

    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)

    r = client.get("/api/driver/orders", headers={"X-Telegram-Init-Data": drv_init})
    assert r.status_code == 200
    data = r.json()
    assert data["driver"]["name"] == "Abebe"
    # delivery_pin must never be leaked to driver
    assert "delivery_pin" not in data["orders"][0]

    bad = client.post("/api/driver/orders/261217-0001/verify", json={"pin": "0000"}, headers={"X-Telegram-Init-Data": drv_init})
    assert bad.status_code == 400

    ok = client.post("/api/driver/orders/261217-0001/verify", json={"pin": "4829"}, headers={"X-Telegram-Init-Data": drv_init})
    assert ok.status_code == 200
    assert ok.json()["ok"] is True


def test_admin_drivers_crud(client, monkeypatch):
    admin_init = make_init_data("123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", {"id": 111})

    async def fake_to_thread(fn, *args, **kwargs):
        name = getattr(fn, "__name__", "")
        if name == "_add_driver_sync":
            return None
        if name == "_update_driver_sync":
            return {"driver_id": args[0], "name": args[1], "phone": args[2], "active": True}
        if name == "_toggle_driver_sync":
            return False
        if name == "_delete_driver_sync":
            return None
        return []

    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)

    c_res = client.post("/api/admin/drivers", json={"name": "Abebe", "phone": "0911223344"}, headers={"X-Telegram-Init-Data": admin_init})
    assert c_res.status_code == 200
    assert c_res.json()["ok"] is True

    u_res = client.post("/api/admin/drivers/0911223344", json={"name": "Abebe K", "phone": "0911223355"}, headers={"X-Telegram-Init-Data": admin_init})
    assert u_res.status_code == 200
    assert u_res.json()["driver"]["name"] == "Abebe K"

    t_res = client.post("/api/admin/drivers/0911223344/toggle", headers={"X-Telegram-Init-Data": admin_init})
    assert t_res.status_code == 200
    assert t_res.json()["active"] is False

    d_res = client.delete("/api/admin/drivers/0911223344", headers={"X-Telegram-Init-Data": admin_init})
    assert d_res.status_code == 200


def test_cities_crud_and_order_delivery_fee(client, monkeypatch):
    admin_init = make_init_data("123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", {"id": 111})
    user_init = make_init_data("123456:TEST_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", {"id": 42})

    async def fake_get_products(force=False):
        return sample_products()

    monkeypatch.setattr(main, "get_products", fake_get_products)

    recorded = {}

    async def fake_to_thread(fn, *args, **kwargs):
        name = getattr(fn, "__name__", "")
        if name == "_save_city_sync":
            return {"id": args[0], "name": args[1], "fee": args[2], "active": args[3]}
        if name == "_list_cities_sync":
            return [{"id": "c1", "name": "Harar", "fee": 50.0, "active": True}]
        if name == "_toggle_city_sync":
            return False
        if name == "_delete_city_sync":
            return None
        if name == "_get_city_sync":
            return {"id": "c1", "name": "Harar", "fee": 50.0, "active": True} if args[0] == "c1" else None
        if name == "_append_order_sync":
            recorded["row"] = args[0]
        return None

    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)

    # Admin create/update/toggle/delete city
    c = client.post("/api/admin/cities", json={"name": "Harar", "fee": 50}, headers={"X-Telegram-Init-Data": admin_init})
    assert c.status_code == 200
    assert c.json()["city"]["fee"] == 50.0

    pub = client.get("/api/cities")
    assert pub.status_code == 200
    assert pub.json()[0]["name"] == "Harar"

    tog = client.post("/api/admin/cities/c1/toggle", headers={"X-Telegram-Init-Data": admin_init})
    assert tog.status_code == 200
    assert tog.json()["active"] is False

    d = client.delete("/api/admin/cities/c1", headers={"X-Telegram-Init-Data": admin_init})
    assert d.status_code == 200

    # Order with city_id adds server-side delivery fee (100 + 50 = 150)
    ord_res = client.post("/api/orders", json={
        "initData": user_init,
        "customer": {"name": "Abebe", "phone": "0911223344", "address": "Harar Jugol", "delivery_method": "delivery", "city_id": "c1"},
        "items": [{"id": "1", "qty": 1}],
    })
    assert ord_res.status_code == 200
    assert ord_res.json()["total"] == 150.0
    assert recorded["row"]["delivery_city"] == "Harar"
    assert recorded["row"]["delivery_fee"] == 50.0






