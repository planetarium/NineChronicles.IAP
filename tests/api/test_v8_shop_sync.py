"""IAP 상품 → V8 VX 상점 상품 동기화(POST /api/admin/v8/products/sync).

변환 규칙 단위 시험(DB 없음) + 가짜 V8 상품 서버(로컬 HTTP, g2-sync vxShop.service 의 저장 규칙 흉내)로 드라이런·적용·멱등·
오류 처리. 실제 V8 호출 없음. DB 는 tests/conftest.py 의 db_session(테스트마다 롤백).
실행(리포 루트): TEST_DB_URI=postgresql://…/iap_…test PYTHONPATH=apps/api:apps/shared apps/api/.venv/bin/python -m pytest tests/api/test_v8_shop_sync.py -q
"""
import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from shared.enums import ProductAssetUISize, ProductType, Store
from shared.models.product import Price, Product
from shared.utils.v8_shop import (
    AVATARS_PER_ACCOUNT,
    V8_STOCK,
    HttpV8ShopItemClient,
    SourceProduct,
    V8ShopError,
    normalize_constraints,
    plan_product,
    v8_constraints,
)

VERSE = "Test-9c-Verse"  # V8 은 verseId 를 소문자로 저장한다 — 대소문자 섞어 시험
OWNER_TOKEN = "owner-token-must-not-leak-7f3a"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


# ───────────────────────────────────────────── 가짜 V8 상품 서버


class FakeV8Shop:
    """g2-sync vxShop.service 의 상품 저장 규칙: purchaseConstraints 는 metadata 안에 합쳐 저장, 수정 때 빼면 지움,
    같은 verse 같은 productId 는 생성 거부(보관 항목 포함), 목록은 소유자 토큰·페이지."""

    def __init__(self):
        self.items: list[dict] = []
        self.writes: list[tuple] = []
        self.lists = 0
        self.fail_list = False
        self.fail_create_skus: set[str] = set()
        self.fail_update_ids: set[int] = set()
        self.seen_auth: set[str] = set()

    @staticmethod
    def _merge(metadata, pc):
        obj = {}
        if metadata:
            try:
                obj = json.loads(metadata)
            except ValueError:
                obj = {}
        if pc:
            obj["purchaseConstraints"] = pc
        else:
            obj.pop("purchaseConstraints", None)
        return json.dumps(obj) if obj else None

    def seed(self, verse, product_id, **kw) -> dict:
        item = {"id": len(self.items) + 1, "verseId": verse.lower(), "productId": product_id, "name": kw.get("name", product_id),
                "price": kw.get("price", 100), "stock": kw.get("stock", V8_STOCK), "soldCount": 0,
                "imageUrl": kw.get("imageUrl"), "description": None,
                "metadata": self._merge(kw.get("metadata"), kw.get("purchaseConstraints")),
                "isActive": kw.get("isActive", True), "isArchived": kw.get("isArchived", False)}
        self.items.append(item)
        return item

    def handle(self, method, path, query, body, auth):
        self.seen_auth.add(auth or "")
        if auth != f"Bearer {OWNER_TOKEN}":
            return 401, {"message": "Unauthorized"}
        if method == "GET" and path == "/v1/vx-shop-items":
            self.lists += 1
            if self.fail_list:
                return 500, {"message": "internal"}
            verse = (query.get("verseId") or [""])[0].lower()
            page, limit = int(query["page"][0]), int(query["limit"][0])
            archived = (query.get("includeArchived") or ["false"])[0] == "true"
            rows = [x for x in self.items if x["verseId"] == verse and (archived or not x["isArchived"])]
            return 200, {"items": rows[(page - 1) * limit: page * limit], "total": len(rows), "page": page, "limit": limit}
        if method == "POST" and path == "/v1/vx-shop-items":
            self.writes.append(("POST", body["productId"]))
            if body["productId"] in self.fail_create_skus:
                return 500, {"message": "boom"}
            if any(x["verseId"] == body["verseId"].lower() and x["productId"] == body["productId"] for x in self.items):
                return 400, {"message": f"Product ID '{body['productId']}' already exists in this verse"}
            b = dict(body)
            pc = b.pop("purchaseConstraints", None)
            item = self.seed(b.pop("verseId"), b.pop("productId"), purchaseConstraints=pc, **b)
            return 201, item
        if method == "PUT" and path.startswith("/v1/vx-shop-items/"):
            iid = int(path.rsplit("/", 1)[1])
            self.writes.append(("PUT", iid))
            if iid in self.fail_update_ids:
                return 503, {"message": "unavailable"}
            item = next((x for x in self.items if x["id"] == iid), None)
            if item is None:
                return 404, {"message": "not found"}
            b = dict(body)
            pc = b.pop("purchaseConstraints", None)
            md = b.pop("metadata", None)
            item["metadata"] = self._merge(md if md is not None else item["metadata"], pc)
            item.update(b)
            return 200, item
        return 404, {"message": "no route"}

    def by_sku(self, sku) -> dict:
        return next(x for x in self.items if x["productId"] == sku)


@pytest.fixture
def fake_v8():
    state = FakeV8Shop()

    class Handler(BaseHTTPRequestHandler):
        def _go(self, method):
            u = urlparse(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n)) if n else None
            code, out = state.handle(method, u.path, parse_qs(u.query), body, self.headers.get("Authorization"))
            raw = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

        def do_PUT(self):
            self._go("PUT")

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    state.url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield state
    srv.shutdown()


@pytest.fixture
def api(db_session, fake_v8, monkeypatch):
    from app.config import config
    from app.dependencies import session as app_session
    from app.utils import verify_token
    from app.v8_client import set_v8_shop_client
    from main import app

    set_v8_shop_client(None)  # 운영과 같은 HTTP 클라이언트로 가짜 서버를 부른다
    monkeypatch.setattr(config, "v8_verses", {VERSE: ["0x100000000000"]})
    monkeypatch.setattr(config, "v8_api_base", fake_v8.url)
    monkeypatch.setattr(config, "v8_owner_token", OWNER_TOKEN)
    monkeypatch.setitem(config.cdn_host_map, "com.planetariumlabs.ninechroniclesv8", "https://cdn.example")
    app.dependency_overrides[app_session] = lambda: db_session
    app.dependency_overrides[verify_token] = lambda: None
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(app_session, None)
        app.dependency_overrides.pop(verify_token, None)


def list_in_category(db_session, product, active=True) -> None:
    """게임 상점 카탈로그에 실리려면 켜진 카테고리에 들어 있어야 한다(app/catalog.py)."""
    from shared.models.product import Category, category_product_table

    cat = Category(name="V8Sync", order=1, active=active, l10n_key="V8SYNC")
    db_session.add(cat)
    db_session.flush()
    db_session.execute(category_product_table.insert().values(category_id=cat.id, product_id=product.id))
    db_session.flush()


def make_product(db_session, sku, *, vx=299, ptype=ProductType.IAP, active=True, path=None, listed=True, **kw) -> Product:
    p = Product(name=kw.pop("name", f"Name {sku}"), google_sku=sku, apple_sku=sku + "_a", apple_sku_k=sku + "_k",
                product_type=ptype, active=active, size=ProductAssetUISize.ONE_BY_ONE,
                path=path or f"shop/images/product/list/{sku}.png", l10n_key=sku.upper(), mileage=0, **kw)
    db_session.add(p)
    db_session.flush()
    if listed:
        list_in_category(db_session, p)
    if vx is not None:
        db_session.add(Price(product_id=p.id, store=Store.V8, currency="VX", price=vx, active=True))
    db_session.commit()
    return p


def sync(api, *, dry_run=True, skus=None, ids=None, verse=VERSE, **extra):
    params = {"dry_run": str(dry_run).lower(), "verse_id": verse, **extra}
    if skus:
        params["skus"] = ",".join(skus)
    if ids:
        params["product_ids"] = ",".join(str(i) for i in ids)
    return api.post("/api/admin/v8/products/sync", params=params, headers={"Authorization": "Bearer x"})


def by_sku(resp, sku) -> dict:
    return next(x for x in resp.json()["items"] if x["sku"] == sku)


# ───────────────────────────────────────────── 변환 규칙(DB 없음)


def src(**kw) -> SourceProduct:
    base = dict(id=7, sku="g_pkg_x", name="X", product_type="IAP", active=True, vx_price=499)
    base.update(kw)
    return SourceProduct(**base)


class TestConstraints:
    def test_account_limit_same_value(self):
        assert v8_constraints(account_limit=2) == {"maxPurchasePerUser": 2}

    def test_avatar_limit_times_avatars(self):
        assert v8_constraints(avatar_limit=1) == {"maxPurchasePerUser": 1 * AVATARS_PER_ACCOUNT}

    def test_account_and_avatar_takes_stricter(self):
        assert v8_constraints(account_limit=5, avatar_limit=1) == {"maxPurchasePerUser": 3}
        assert v8_constraints(account_limit=2, avatar_limit=1) == {"maxPurchasePerUser": 2}

    def test_daily(self):
        assert v8_constraints(daily_limit=3) == {"maxPurchasePerPeriod": 3, "purchasePeriodDays": 1}

    def test_weekly_left_empty(self):
        assert v8_constraints(weekly_limit=2) is None

    def test_daily_and_weekly_daily_only(self):
        assert v8_constraints(daily_limit=1, weekly_limit=5) == {"maxPurchasePerPeriod": 1, "purchasePeriodDays": 1}

    def test_zero_means_unlimited(self):
        assert v8_constraints(account_limit=0, daily_limit=0) is None

    def test_period(self):
        o = datetime(2026, 12, 1, 0, 0, 0, 123456, tzinfo=timezone.utc)
        c = datetime(2026, 12, 8, 9, 0, tzinfo=timezone(timedelta(hours=9)))  # KST → UTC
        assert v8_constraints(open_at=o, close_at=c) == {"purchaseStartDate": "2026-12-01T00:00:00Z",
                                                          "purchaseEndDate": "2026-12-08T00:00:00Z"}

    def test_normalize_matches_v8_round_trip(self):
        a = normalize_constraints({"purchaseStartDate": "2026-12-01T00:00:00.000Z", "maxPurchasePerUser": "2", "x": None})
        assert a == normalize_constraints({"purchaseStartDate": "2026-12-01T00:00:00Z", "maxPurchasePerUser": 2})


class TestPlan:
    def test_create_payload(self):
        p = src(account_limit=1, daily_limit=2, weekly_limit=9, image_url="https://cdn/x.png")
        plan = plan_product(p, None, NOW)
        assert plan.action == "create"
        assert plan.payload == {
            "productId": "g_pkg_x", "name": "X", "price": 499, "isActive": True, "imageUrl": "https://cdn/x.png",
            "stock": V8_STOCK, "metadata": '{"iapProductId":7}',
            "purchaseConstraints": {"maxPurchasePerUser": 1, "maxPurchasePerPeriod": 2, "purchasePeriodDays": 1},
        }

    def test_no_price_skips(self):
        plan = plan_product(src(vx_price=None), None, NOW)
        assert plan.action == "skip" and "prices/v8/sync" in plan.reason

    def test_inactive_deactivates_and_keeps_constraints(self):
        existing = {"id": 5, "isActive": True,
                    "metadata": json.dumps({"iapProductId": 7, "purchaseConstraints": {"maxPurchasePerUser": 1}})}
        plan = plan_product(src(active=False), existing, NOW)
        assert plan.action == "deactivate" and plan.reason == "inactive"
        assert plan.payload == {"isActive": False, "purchaseConstraints": {"maxPurchasePerUser": 1}}

    def test_closed_deactivates(self):
        plan = plan_product(src(close_at=NOW - timedelta(seconds=1)), {"id": 5, "isActive": True}, NOW)
        assert plan.action == "deactivate" and plan.reason == "closed"
        assert plan.payload == {"isActive": False}

    def test_not_yet_open_is_created_with_start_date(self):
        plan = plan_product(src(open_at=NOW + timedelta(days=1)), None, NOW)
        assert plan.action == "create" and plan.payload["purchaseConstraints"]["purchaseStartDate"] == "2026-12-02T12:00:00Z"

    def test_not_listed(self):
        assert plan_product(src(listed=False), None, NOW).reason == "not_in_catalog"
        assert plan_product(src(listed=False), {"id": 5, "isActive": True}, NOW).action == "deactivate"

    def test_inactive_absent_or_already_inactive(self):
        assert plan_product(src(active=False), None, NOW).action == "skip"
        assert plan_product(src(active=False), {"id": 5, "isActive": False}, NOW).action == "unchanged"

    def test_free_and_mileage_not_uploaded(self):
        for t in ("FREE", "MILEAGE"):
            assert plan_product(src(product_type=t), None, NOW).reason == "free_or_mileage"
            assert plan_product(src(product_type=t), {"id": 1, "isActive": True}, NOW).action == "deactivate"

    def test_unchanged_and_diff(self):
        p = src(daily_limit=1, image_url="https://cdn/x.png")
        existing = {"id": 5, "productId": "g_pkg_x", "name": "X", "price": 499, "stock": V8_STOCK - 10,
                    "imageUrl": "https://cdn/x.png", "isActive": True, "isArchived": False,
                    "metadata": json.dumps({"iapProductId": 7, "purchaseConstraints":
                                            {"maxPurchasePerPeriod": 1, "purchasePeriodDays": 1}})}
        assert plan_product(p, existing, NOW).action == "unchanged"
        plan = plan_product(src(daily_limit=None, account_limit=2, vx_price=599, image_url="https://cdn/x.png"), existing, NOW)
        assert plan.action == "update"
        assert plan.changes == {
            "price": {"from": 499, "to": 599},
            "purchaseConstraints.maxPurchasePerUser": {"from": None, "to": 2},
            "purchaseConstraints.maxPurchasePerPeriod": {"from": 1, "to": None},
            "purchaseConstraints.purchasePeriodDays": {"from": 1, "to": None},
        }
        assert plan.payload["purchaseConstraints"] == {"maxPurchasePerUser": 2}  # 수정 때 제한은 늘 같이 보낸다

    def test_update_without_constraints_omits_key(self):
        existing = {"id": 5, "name": "X", "price": 499, "stock": V8_STOCK, "isActive": True,
                    "metadata": json.dumps({"iapProductId": 7, "keep": 1, "purchaseConstraints": {"maxPurchasePerUser": 1}})}
        plan = plan_product(src(), existing, NOW)
        assert plan.action == "update" and "purchaseConstraints" not in plan.payload  # 빼서 V8 이 지우게
        assert json.loads(plan.payload["metadata"]) == {"iapProductId": 7, "keep": 1}  # 다른 metadata 키는 지킨다

    def test_stock_refill_only_when_low(self):
        existing = {"id": 5, "name": "X", "price": 499, "stock": 10, "isActive": True, "metadata": '{"iapProductId":7}'}
        plan = plan_product(src(), existing, NOW)
        assert plan.action == "update" and plan.changes == {"stock": {"from": 10, "to": V8_STOCK}}

    def test_archived_skip(self):
        assert plan_product(src(), {"id": 5, "isActive": False, "isArchived": True}, NOW).reason.startswith("archived_on_v8")
        # 보관 + 활성 항목이라도 IAP 가 비활성이면 손대지 않는다
        assert plan_product(src(active=False), {"id": 5, "isActive": True, "isArchived": True}, NOW).action == "skip"

    def test_price_removed_deactivates_active_item(self):
        existing = {"id": 5, "isActive": True,
                    "metadata": json.dumps({"iapProductId": 7, "purchaseConstraints": {"maxPurchasePerUser": 0, "maxPurchasePerPeriod": 2}})}
        for vx in (None, 0):
            plan = plan_product(src(vx_price=vx), existing, NOW)
            assert plan.action == "deactivate" and plan.reason.startswith("no_v8_price")
            # 손으로 넣은 0 같은 V8 DTO 위반 값은 다시 보내지 않는다(@Min(1))
            assert plan.payload == {"isActive": False, "purchaseConstraints": {"maxPurchasePerPeriod": 2}}
        assert plan_product(src(vx_price=None), {"id": 5, "isActive": False}, NOW).action == "skip"


class TestHttpClient:
    def test_paging_and_error_has_no_token(self, fake_v8, monkeypatch):
        for i in range(5):
            fake_v8.seed(VERSE, f"sku{i}")
        monkeypatch.setattr(HttpV8ShopItemClient, "PAGE_LIMIT", 2)
        c = HttpV8ShopItemClient(fake_v8.url, OWNER_TOKEN)
        assert [x["productId"] for x in c.list_items(VERSE)] == [f"sku{i}" for i in range(5)]
        assert fake_v8.lists == 3
        with pytest.raises(V8ShopError) as e:
            HttpV8ShopItemClient(fake_v8.url, "wrong").list_items(VERSE)
        assert str(e.value).startswith("401") and "wrong" not in str(e.value)
        with pytest.raises(V8ShopError) as e:
            HttpV8ShopItemClient("http://127.0.0.1:9", OWNER_TOKEN, timeout=0.5).list_items(VERSE)
        assert OWNER_TOKEN not in str(e.value)


# ───────────────────────────────────────────── API(DB + 가짜 V8 서버)


class TestSyncApi:
    def test_dry_run_apply_idempotent(self, api, db_session, fake_v8):
        a = make_product(db_session, "g_single_ap_t1", vx=199)
        b = make_product(db_session, "g_pkg_starter_t1", vx=999, account_limit=1, daily_limit=1, weekly_limit=3)
        skus = [a.google_sku, b.google_sku]

        r = sync(api, skus=skus)
        assert r.status_code == 200, r.text
        assert r.json()["dry_run"] is True and r.json()["summary"]["create"] == 2
        assert fake_v8.writes == []  # 드라이런은 쓰지 않는다
        assert by_sku(r, b.google_sku)["changes"]["purchaseConstraints"]["to"] == {
            "maxPurchasePerUser": 1, "maxPurchasePerPeriod": 1, "purchasePeriodDays": 1}

        r = sync(api, skus=skus, dry_run=False)
        assert r.status_code == 200, r.text
        assert r.json()["summary"]["applied"] == 2 and r.json()["failed"] == []
        item = fake_v8.by_sku(b.google_sku)
        assert item["verseId"] == VERSE.lower() and item["price"] == 999 and item["stock"] == V8_STOCK and item["isActive"]
        assert item["imageUrl"] == f"https://cdn.example/shop/images/product/list/{b.google_sku}.png"
        meta = json.loads(item["metadata"])
        assert meta == {"iapProductId": b.id, "purchaseConstraints":
                        {"maxPurchasePerUser": 1, "maxPurchasePerPeriod": 1, "purchasePeriodDays": 1}}
        assert by_sku(r, b.google_sku)["v8_item_id"] == item["id"]

        n = len(fake_v8.writes)
        for dry in (True, False):  # 두 번째부터는 바뀔 것이 없다 → 쓰기 호출 없음
            r = sync(api, skus=skus, dry_run=dry)
            assert r.json()["summary"]["unchanged"] == 2 and r.json()["summary"]["applied"] == 0, r.text
        assert len(fake_v8.writes) == n
        assert OWNER_TOKEN not in r.text

    def test_update_and_deactivate(self, api, db_session, fake_v8):
        p = make_product(db_session, "g_pkg_upd_t1", vx=499, daily_limit=1)
        q = make_product(db_session, "g_pkg_off_t1", vx=299, account_limit=2)
        sync(api, ids=[p.id, q.id], dry_run=False)

        p.daily_limit = None
        p.weekly_limit = 2  # 주간만 → V8 제한 없음
        db_session.add(Price(product_id=p.id, store=Store.V8, currency="VX", price=599, active=True))
        q.active = False
        db_session.commit()

        r = sync(api, ids=[p.id, q.id])
        up, off = by_sku(r, p.google_sku), by_sku(r, q.google_sku)
        assert up["action"] == "update" and up["changes"]["price"] == {"from": 499, "to": 599}
        assert up["changes"]["purchaseConstraints.maxPurchasePerPeriod"] == {"from": 1, "to": None}
        assert off["action"] == "deactivate" and off["reason"] == "inactive"

        r = sync(api, ids=[p.id, q.id], dry_run=False)
        assert r.json()["summary"]["applied"] == 2
        assert json.loads(fake_v8.by_sku(p.google_sku)["metadata"]) == {"iapProductId": p.id}  # 제한 지워짐
        off_item = fake_v8.by_sku(q.google_sku)
        assert off_item["isActive"] is False and off_item in fake_v8.items  # 삭제하지 않는다
        assert json.loads(off_item["metadata"])["purchaseConstraints"] == {"maxPurchasePerUser": 2}  # 비활성화가 제한을 안 지움
        assert sync(api, ids=[p.id, q.id]).json()["summary"]["unchanged"] == 2

    def test_skip_reasons(self, api, db_session, fake_v8):
        noprice = make_product(db_session, "g_pkg_noprice_t1", vx=None)
        free = make_product(db_session, "g_pkg_free_t1", vx=None, ptype=ProductType.FREE)
        closed = make_product(db_session, "g_pkg_closed_t1", close_timestamp=datetime.now(timezone.utc) - timedelta(days=1))
        r = sync(api, skus=[noprice.google_sku, free.google_sku, closed.google_sku, "g_missing_t1"], dry_run=False)
        reasons = {x["sku"]: (x["action"], x.get("reason", "")) for x in r.json()["items"]}
        assert reasons[noprice.google_sku][0] == "skip" and reasons[noprice.google_sku][1].startswith("no_v8_price")
        assert reasons[free.google_sku] == ("skip", "free_or_mileage")
        assert reasons[closed.google_sku] == ("skip", "closed")
        assert reasons["g_missing_t1"] == ("skip", "not_found")
        assert fake_v8.writes == []

    def test_duplicate_sku_respects_products_outside_filter(self, api, db_session, fake_v8):
        old = make_product(db_session, "g_pkg_dup_t1", vx=299)
        new = make_product(db_session, "g_pkg_dup_t1", vx=499, account_limit=1)
        # 둘 다 판매 중 → 필터가 하나만 골라도 둘 다 건너뜀
        for r in (sync(api, ids=[old.id]), sync(api, ids=[new.id]), sync(api, skus=["g_pkg_dup_t1"])):
            assert {x["action"] for x in r.json()["items"]} == {"skip"}, r.text
            assert all(x["reason"].startswith("duplicate_sku") for x in r.json()["items"])
        assert all(x["product_id"] == old.id for x in sync(api, ids=[old.id]).json()["items"])  # 범위 밖 상품은 목록에 안 싣는다
        # 옛 상품을 끄면 V8 항목은 새 상품을 따른다 — 옛 상품만 골라 돌려도 V8 항목을 끄거나 덮지 않는다
        old.active = False
        db_session.commit()
        sync(api, ids=[new.id], dry_run=False)
        r = sync(api, ids=[old.id], dry_run=False)
        item = r.json()["items"][0]
        assert item["action"] == "skip" and item["reason"].startswith(f"same_sku_as_product_{new.id}")
        v8 = fake_v8.by_sku("g_pkg_dup_t1")
        assert v8["isActive"] and v8["price"] == 499 and json.loads(v8["metadata"])["iapProductId"] == new.id
        assert sync(api, ids=[new.id]).json()["summary"]["unchanged"] == 1

    def test_stock_refill_via_api(self, api, db_session, fake_v8):
        p = make_product(db_session, "g_pkg_stock_t1")
        sync(api, ids=[p.id], dry_run=False)
        fake_v8.by_sku(p.google_sku)["stock"] = 10
        r = sync(api, ids=[p.id], dry_run=False)
        assert by_sku(r, p.google_sku)["changes"] == {"stock": {"from": 10, "to": V8_STOCK}}
        assert fake_v8.by_sku(p.google_sku)["stock"] == V8_STOCK

    def test_not_in_catalog_not_uploaded_and_deactivated(self, api, db_session, fake_v8):
        hidden = make_product(db_session, "g_pkg_hidden_t1", listed=False)
        off_cat = make_product(db_session, "g_pkg_offcat_t1", listed=False)
        list_in_category(db_session, off_cat, active=False)
        point = make_product(db_session, "g_pkg_point_t1", point_shop_grantable=True)
        db_session.commit()
        fake_v8.seed(VERSE, point.google_sku, isActive=True)  # 예전에 올라간 포인트샵 상품
        r = sync(api, skus=[hidden.google_sku, off_cat.google_sku, point.google_sku])
        got = {x["sku"]: (x["action"], x.get("reason")) for x in r.json()["items"]}
        assert got == {hidden.google_sku: ("skip", "not_in_catalog"), off_cat.google_sku: ("skip", "not_in_catalog"),
                       point.google_sku: ("deactivate", "not_in_catalog")}, r.text

    def test_season_pass_avatar_limit_times_three(self, api, db_session, fake_v8):
        p = make_product(db_session, "g_pkg_couragepass_t1", vx=999, account_limit=1)
        r = sync(api, ids=[p.id])
        assert by_sku(r, p.google_sku)["changes"]["purchaseConstraints"]["to"] == {"maxPurchasePerUser": 3}

    def test_v8_errors(self, api, db_session, fake_v8):
        ok = make_product(db_session, "g_pkg_ok_t1")
        bad = make_product(db_session, "g_pkg_bad_t1")
        fake_v8.fail_create_skus.add(bad.google_sku)
        r = sync(api, skus=[ok.google_sku, bad.google_sku], dry_run=False)
        assert r.status_code == 200
        body = r.json()
        assert body["summary"]["applied"] == 1 and body["summary"]["failed"] == 1
        assert body["failed"] == [{"product_id": bad.id, "sku": bad.google_sku, "action": "create", "error": '500 {"message": "boom"}'}]
        assert by_sku(r, ok.google_sku)["result"] == "ok"
        # 다시 돌리면 실패한 것만 다시 시도
        fake_v8.fail_create_skus.clear()
        r = sync(api, skus=[ok.google_sku, bad.google_sku], dry_run=False)
        assert r.json()["summary"] == {**r.json()["summary"], "create": 1, "unchanged": 1, "applied": 1, "failed": 0}

        # 수정 실패
        ok.active = False
        db_session.commit()
        fake_v8.fail_update_ids.add(fake_v8.by_sku(ok.google_sku)["id"])
        r = sync(api, skus=[ok.google_sku], dry_run=False)
        assert r.json()["failed"][0]["action"] == "deactivate" and r.json()["failed"][0]["error"].startswith("503")

        # 목록 실패 → 502, 아무것도 안 씀
        fake_v8.fail_list = True
        n = len(fake_v8.writes)
        r = sync(api, skus=[ok.google_sku], dry_run=False)
        assert r.status_code == 502 and len(fake_v8.writes) == n
        assert OWNER_TOKEN not in r.text

    def test_config_guards(self, api, db_session, fake_v8, monkeypatch):
        from app.config import config

        assert sync(api, verse="other-verse").status_code == 400
        assert sync(api, ids=["x"]).status_code == 400
        monkeypatch.setattr(config, "v8_owner_token", None)
        r = sync(api)
        assert r.status_code == 503 and fake_v8.lists == 0

    def test_requires_admin_auth(self, api, fake_v8):
        from app.utils import verify_token
        from main import app

        app.dependency_overrides.pop(verify_token, None)
        for h in ({}, {"Authorization": "Bearer not-a-jwt"}):
            r = api.post("/api/admin/v8/products/sync", params={"verse_id": VERSE}, headers=h)
            assert r.status_code in (400, 401, 403, 422), r.text
        assert fake_v8.lists == 0

    def test_unfiltered_reports_v8_only_and_hides_quiet(self, api, db_session, fake_v8):
        fake_v8.seed(VERSE, "v8_only_item_t1")
        make_product(db_session, "g_pkg_inactive_t1", active=False)
        r = sync(api)
        assert r.status_code == 200, r.text
        assert any(x["productId"] == "v8_only_item_t1" for x in r.json()["v8_only"])
        assert all(x["sku"] != "g_pkg_inactive_t1" for x in r.json()["items"])  # 조용한 건너뜀은 목록에서 뺀다
        r = sync(api, verbose="true")
        assert any(x["sku"] == "g_pkg_inactive_t1" for x in r.json()["items"])
