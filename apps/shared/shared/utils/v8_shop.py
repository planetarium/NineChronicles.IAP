"""IAP 상품 → V8 VX 상점 상품 동기화 — 변환 규칙(순수 함수)과 V8 상품 API 클라이언트.

V8 사양 근거(읽기만, g2-sync `src/controller/vxShop.controller.ts`·`src/service/vxShop.service.ts`·
`src/dto/request/vxShopItem.dto.ts`):
  - 목록 `GET /v1/vx-shop-items?verseId&page&limit&includeArchived`(verse 소유자 토큰) → {items, total, page, limit}.
    항목: {id, verseId(소문자), productId, name, price, stock, soldCount, imageUrl, description, metadata(JSON 문자열),
    isActive, isArchived, …}. 구매 제한은 따로 안 내려 주고 metadata 안 `purchaseConstraints` 에 들어 있다.
  - 생성 `POST /v1/vx-shop-items` {verseId, productId, name, price(정수 VX), stock, imageUrl, description, metadata,
    purchaseConstraints{maxPurchasePerUser, maxPurchasePerPeriod, purchasePeriodDays, purchaseStartDate, purchaseEndDate},
    isActive}. 같은 verse 에 같은 productId 가 있으면 400(보관된 항목 포함).
  - 수정 `PUT /v1/vx-shop-items/:id` — verseId·productId 는 못 바꾼다. ⚠️ `purchaseConstraints` 를 빼고 보내면 V8 이
    기존 제한을 **지운다**(`mergeMetadataWithConstraints` 의 else 분기). 그래서 수정 때는 제한을 늘 같이 보낸다.
  - 재고(stock)는 판매마다 줄어든다 → 많이 줄었을 때만 다시 채운다(V8_STOCK_REFILL_BELOW).
  - 하루 한도(purchasePeriodDays=1)는 V8 서버 시각 0시 기준(IAP 는 KST 09:00 = UTC 0시). 주간(7)은 월요일 시작이라
    IAP(일요일 시작)와 못 맞춰 비워 둔다(설계 문서 "결정(11/30): V8 상품 구매 제한").

변환 규칙(같은 결정 절):
  - 가격 = IAP `Price(store=V8, currency=VX)` 행. 없으면 건너뛰고 "가격 동기화 먼저"(`POST /api/admin/prices/v8/sync`).
  - 판매 기간 = IAP 상품 open/close 시각 → purchaseStartDate/EndDate.
  - 계정 한도 → maxPurchasePerUser 같은 값. 캐릭터(아바타) 한도 → 한도 × AVATARS_PER_ACCOUNT(V8 은 캐릭터를 모른다).
    둘 다 있으면 더 엄한 쪽(작은 값). 하루 한도 → maxPurchasePerPeriod + purchasePeriodDays=1. 주간 한도는 비움.
  - IAP 에서 비활성·기간 종료·게임 상점 카탈로그 밖(app/catalog.py)·V8 판매 대상 아님 → V8 isActive=false(삭제하지 않음).
    무료·마일리지 상품은 올리지 않는다.
"""
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Protocol

import requests

#: 계정당 아바타(캐릭터) 수 — 캐릭터 한도를 V8 계정 한도로 옮길 때 곱한다(느슨한 1차 관문, 판정은 IAP).
AVATARS_PER_ACCOUNT = 3
#: V8 재고 — IAP 상품은 재고 개념이 없어 사실상 무한으로 둔다.
V8_STOCK = 9_999_999
#: 판매로 재고가 이보다 줄면 동기화가 V8_STOCK 으로 다시 채운다(그 전엔 재고 차이로 수정하지 않는다 — 멱등).
V8_STOCK_REFILL_BELOW = 1_000_000

ACTION_CREATE = "create"
ACTION_UPDATE = "update"
ACTION_DEACTIVATE = "deactivate"
ACTION_SKIP = "skip"
ACTION_UNCHANGED = "unchanged"

_CONSTRAINT_INTS = ("maxPurchasePerUser", "maxPurchasePerPeriod", "purchasePeriodDays")
_CONSTRAINT_DATES = ("purchaseStartDate", "purchaseEndDate")


# ---------------------------------------------------------------- 변환 규칙(순수)


def iso_z(dt: datetime) -> str:
    """V8 이 받는 ISO 8601(UTC, 초 단위, Z)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_dt(v) -> Optional[datetime]:
    if v is None or v == "":
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def v8_constraints(
    *,
    account_limit: Optional[int] = None,
    avatar_limit: Optional[int] = None,
    daily_limit: Optional[int] = None,
    weekly_limit: Optional[int] = None,
    open_at: Optional[datetime] = None,
    close_at: Optional[datetime] = None,
) -> Optional[dict]:
    """IAP 한도·기간 → V8 purchaseConstraints. 아무 제한이 없으면 None(V8 에 제한을 두지 않음).

    0·None 은 IAP 와 같이 "제한 없음"(IAP `if product.daily_limit:` 판정). 주간 한도(weekly_limit)는 받기만 하고 버린다 —
    V8 주 시작(월요일)이 IAP(일요일)와 달라 정확히 못 맞춘다. 넘으면 IAP 가 거절하고 V8 환불로 끝난다.
    """
    del weekly_limit  # 의도적으로 V8 에 옮기지 않는다(위 설명)
    per_user = []
    if account_limit:
        per_user.append(int(account_limit))
    if avatar_limit:
        per_user.append(int(avatar_limit) * AVATARS_PER_ACCOUNT)
    c: dict[str, Any] = {}
    if per_user:
        c["maxPurchasePerUser"] = min(per_user)
    if daily_limit:
        c["maxPurchasePerPeriod"] = int(daily_limit)
        c["purchasePeriodDays"] = 1
    if open_at:
        c["purchaseStartDate"] = iso_z(open_at)
    if close_at:
        c["purchaseEndDate"] = iso_z(close_at)
    return c or None


def normalize_constraints(c: Optional[dict]) -> dict:
    """비교용 — 값 없는 키 제거, 정수·UTC 초 단위 날짜로 맞춘다(V8 이 받은 문자열 그대로 돌려줘도 같은 값이면 같게)."""
    if not isinstance(c, dict):
        return {}
    out: dict[str, Any] = {}
    for k in _CONSTRAINT_INTS:
        v = c.get(k)
        if v is not None:
            try:
                out[k] = int(v)
            except (TypeError, ValueError):
                out[k] = v
    for k in _CONSTRAINT_DATES:
        v = c.get(k)
        if v is not None:
            d = _parse_dt(v)
            out[k] = iso_z(d) if d else v
    return out


def valid_constraints(c: Optional[dict]) -> dict:
    """V8 DTO 가 받는 값만(정수 ≥ 1, 날짜 문자열) — 손으로 넣은 0 등을 그대로 돌려보내 400 이 나지 않게."""
    out: dict[str, Any] = {}
    for k, v in normalize_constraints(c).items():
        if k in _CONSTRAINT_INTS:
            if isinstance(v, int) and v >= 1:
                out[k] = v
        elif isinstance(v, str) and _parse_dt(v):
            out[k] = v
    return out


def split_metadata(metadata: Optional[str]) -> tuple[dict, dict]:
    """V8 metadata 문자열 → (purchaseConstraints 를 뺀 나머지, purchaseConstraints). JSON 아니면 둘 다 빈 dict."""
    if not metadata:
        return {}, {}
    try:
        obj = json.loads(metadata)
    except (TypeError, ValueError):
        return {}, {}
    if not isinstance(obj, dict):
        return {}, {}
    rest = {k: v for k, v in obj.items() if k != "purchaseConstraints"}
    pc = obj.get("purchaseConstraints")
    return rest, (pc if isinstance(pc, dict) else {})


def dump_metadata(obj: dict) -> str:
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


@dataclass
class SourceProduct:
    """동기화에 필요한 IAP 상품 값만(DB 모델과 떨어뜨려 단위 시험이 쉽게)."""

    id: int
    sku: Optional[str]
    name: str
    product_type: str  # "IAP" | "FREE" | "MILEAGE"
    active: bool
    open_at: Optional[datetime] = None
    close_at: Optional[datetime] = None
    account_limit: Optional[int] = None
    avatar_limit: Optional[int] = None
    daily_limit: Optional[int] = None
    weekly_limit: Optional[int] = None
    vx_price: Optional[int] = None
    image_url: Optional[str] = None
    #: 게임 상점 카탈로그(GET /api/product — 켜진 카테고리 + 현금 카탈로그)에 실리는가(app/catalog.py)
    listed: bool = True


@dataclass
class Plan:
    product_id: Optional[int]
    sku: Optional[str]
    action: str
    reason: Optional[str] = None
    v8_item_id: Optional[int] = None
    changes: dict = field(default_factory=dict)
    payload: Optional[dict] = None
    #: 응답 목록에 꼭 보일 것(조용한 건너뜀 — 비활성·대상 아님인데 V8 에도 없음 — 은 False)
    notable: bool = True

    def view(self) -> dict:
        d: dict[str, Any] = {"product_id": self.product_id, "sku": self.sku, "action": self.action}
        if self.reason:
            d["reason"] = self.reason
        if self.v8_item_id is not None:
            d["v8_item_id"] = self.v8_item_id
        if self.changes:
            d["changes"] = self.changes
        return d


def sale_state(p: SourceProduct, now: datetime) -> Optional[str]:
    """V8 에서 팔면 안 되는 이유(없으면 None = 판매 대상). 열리기 전(open_at 미래)은 판매 대상 — V8 시작일이 막는다."""
    if p.product_type != "IAP":
        return "free_or_mileage"
    if not p.sku:
        return "no_google_sku"
    if not p.active:
        return "inactive"
    if p.close_at and (p.close_at if p.close_at.tzinfo else p.close_at.replace(tzinfo=timezone.utc)) <= now:
        return "closed"  # IAP intent 와 같은 경계(close <= now 면 못 산다)
    if not p.listed:
        return "not_in_catalog"  # 게임 상점에 안 보이는 상품(꺼진 카테고리뿐·포인트샵 전용) — intent 도 거절한다
    return None


def desired_fields(p: SourceProduct) -> dict:
    """판매 대상 상품의 V8 쪽 값(재고·verseId·productId 제외)."""
    d: dict[str, Any] = {
        "name": (p.name or p.sku or "")[:255],
        "price": int(p.vx_price),
        "purchaseConstraints": v8_constraints(
            account_limit=p.account_limit, avatar_limit=p.avatar_limit, daily_limit=p.daily_limit,
            weekly_limit=p.weekly_limit, open_at=p.open_at, close_at=p.close_at,
        ),
        "isActive": True,
    }
    if p.image_url:
        d["imageUrl"] = p.image_url[:500]
    return d


def _diff(changes: dict, key: str, old, new) -> None:
    if old != new:
        changes[key] = {"from": old, "to": new}


def plan_product(p: SourceProduct, existing: Optional[dict], now: datetime) -> Plan:
    """상품 하나의 할 일. existing = V8 목록의 같은 productId 항목(없으면 None)."""
    base = dict(product_id=p.id, sku=p.sku, v8_item_id=(existing or {}).get("id"))
    if existing is not None and existing.get("isArchived"):
        # 보관 항목은 V8 공개 목록에 안 보인다 — 판매 여부와 상관없이 손대지 않는다(사람이 처리)
        return Plan(**base, action=ACTION_SKIP, reason="archived_on_v8: unarchive on V8 manually (not automated)")
    why_not = sale_state(p, now)
    no_price = p.vx_price is None or int(p.vx_price) <= 0
    if why_not is None and no_price:
        # 판매 대상인데 VX 가격이 없다 → IAP 주문이 NO_V8_PRICE 로 막히므로 V8 에서도 내린다(만들지는 않는다)
        why_not = "no_v8_price: run POST /api/admin/prices/v8/sync first"
        if existing is None or not existing.get("isActive"):
            return Plan(**base, action=ACTION_SKIP, reason=why_not)

    if why_not:
        if existing is None:
            return Plan(**base, action=ACTION_SKIP, reason=why_not, notable=False)
        if not existing.get("isActive"):
            return Plan(**base, action=ACTION_UNCHANGED, reason=f"{why_not}; already inactive on V8", notable=False)
        _, cur_pc = split_metadata(existing.get("metadata"))
        payload: dict[str, Any] = {"isActive": False}
        keep = valid_constraints(cur_pc)
        if keep:
            payload["purchaseConstraints"] = keep  # 빼면 V8 이 제한을 지운다 — 있던 그대로 다시 보낸다
        return Plan(**base, action=ACTION_DEACTIVATE, reason=why_not,
                    changes={"isActive": {"from": True, "to": False}}, payload=payload)

    want = desired_fields(p)
    pc = want.pop("purchaseConstraints")

    if existing is None:
        payload = {"productId": p.sku, **want, "stock": V8_STOCK, "metadata": dump_metadata({"iapProductId": p.id})}
        if pc:
            payload["purchaseConstraints"] = pc
        changes = {k: {"from": None, "to": v} for k, v in payload.items() if k != "productId"}
        return Plan(**base, action=ACTION_CREATE, changes=changes, payload=payload)

    changes: dict[str, Any] = {}
    _diff(changes, "name", existing.get("name"), want["name"])
    try:
        cur_price = int(round(float(existing.get("price"))))
    except (TypeError, ValueError):
        cur_price = existing.get("price")
    _diff(changes, "price", cur_price, want["price"])
    if "imageUrl" in want:
        _diff(changes, "imageUrl", existing.get("imageUrl"), want["imageUrl"])
    _diff(changes, "isActive", bool(existing.get("isActive")), True)
    stock = existing.get("stock")
    try:
        if stock is None or float(stock) < V8_STOCK_REFILL_BELOW:
            changes["stock"] = {"from": stock, "to": V8_STOCK}
    except (TypeError, ValueError):
        changes["stock"] = {"from": stock, "to": V8_STOCK}

    cur_rest, cur_pc = split_metadata(existing.get("metadata"))
    new_rest = {**cur_rest, "iapProductId": p.id}
    _diff(changes, "metadata.iapProductId", cur_rest.get("iapProductId"), p.id)
    old_c, new_c = normalize_constraints(cur_pc), normalize_constraints(pc)
    for k in _CONSTRAINT_INTS + _CONSTRAINT_DATES:
        _diff(changes, f"purchaseConstraints.{k}", old_c.get(k), new_c.get(k))

    if not changes:
        return Plan(**base, action=ACTION_UNCHANGED)

    payload = {k: want[k] for k in ("name", "price", "imageUrl", "isActive") if k in want}
    if "stock" in changes:
        payload["stock"] = V8_STOCK
    payload["metadata"] = dump_metadata(new_rest)
    if pc:
        payload["purchaseConstraints"] = pc  # 늘 같이 보낸다(빼면 V8 이 지움). 원하는 제한이 없으면 빼서 지우게 둔다
    return Plan(**base, action=ACTION_UPDATE, changes=changes, payload=payload)


# ---------------------------------------------------------------- V8 상품 API 클라이언트


class V8ShopError(Exception):
    """V8 상품 API 실패. 메시지에 토큰은 들어가지 않는다(상태 코드 + 응답 앞부분만)."""


class V8ShopItemClient(Protocol):
    def list_items(self, verse_id: str) -> list[dict]: ...

    def create_item(self, payload: dict) -> dict: ...

    def update_item(self, item_id: int, payload: dict) -> dict: ...


class HttpV8ShopItemClient:
    """V8 meme-api 상품 CRUD(verse 소유자 토큰). 시험은 `app.v8_client.set_v8_shop_client(가짜)` 로 바꾼다."""

    PAGE_LIMIT = 100
    MAX_PAGES = 50

    def __init__(self, api_base: str, token: Optional[str], timeout: float = 10.0):
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _headers(self) -> dict:
        h = {"Accept": "*/*", "Content-Type": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def _call(self, method: str, path: str, **kw) -> Any:
        try:
            resp = requests.request(method, f"{self.api_base}{path}", headers=self._headers(), timeout=self.timeout, **kw)
        except requests.RequestException as e:
            # 예외 문자열엔 URL 까지만 있다(머리글 없음)
            raise V8ShopError(f"request failed: {type(e).__name__}") from None
        if not 200 <= resp.status_code < 300:
            raise V8ShopError(f"{resp.status_code} {resp.text[:300]}")
        try:
            return resp.json()
        except ValueError:
            return {}

    def list_items(self, verse_id: str) -> list[dict]:
        out: list[dict] = []
        for page in range(1, self.MAX_PAGES + 1):
            body = self._call("GET", "/v1/vx-shop-items",
                              params={"verseId": verse_id, "page": page, "limit": self.PAGE_LIMIT, "includeArchived": "true"})
            items = body.get("items", []) if isinstance(body, dict) else (body or [])
            out.extend(items)
            total = body.get("total") if isinstance(body, dict) else None
            if len(items) < self.PAGE_LIMIT or (isinstance(total, int) and len(out) >= total):
                return out
        raise V8ShopError(f"too many V8 items (> {self.PAGE_LIMIT * self.MAX_PAGES})")

    def create_item(self, payload: dict) -> dict:
        return self._call("POST", "/v1/vx-shop-items", json=payload)

    def update_item(self, item_id: int, payload: dict) -> dict:
        return self._call("PUT", f"/v1/vx-shop-items/{int(item_id)}", json=payload)
