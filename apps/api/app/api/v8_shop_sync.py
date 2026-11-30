"""
IAP 상품 → V8 VX 상점 상품 동기화(관리자 인증). 변환 규칙은 `shared/utils/v8_shop.py` 머리말.

    POST /api/admin/v8/products/sync?dry_run=true&verse_id=<허용 verse>[&product_ids=3,8][&skus=g_single_ap01]

- 기본 드라이런: 상품별 할 일(create/update/deactivate/skip/unchanged)과 바뀌는 필드(from→to), 건너뛴 이유.
- `dry_run=false`: V8 상품 API 호출(POST 생성 / PUT 수정·비활성). 실패는 상품별로 모아 돌려주고 나머지는 계속한다.
- 멱등: 바뀔 것이 없으면 V8 쓰기 호출을 하지 않는다(목록 조회 1회만).
- 언제 돌리나: IAP 상품(활성·기간·한도)이나 V8 가격 행(`POST /api/admin/prices/v8/sync`)을 바꾼 뒤.
- IAP DB 는 읽기만 한다(쓰기·마이그레이션 없음). V8 호출은 읽기 트랜잭션을 끝낸 뒤에 한다.
"""
from datetime import datetime, timezone
from typing import Annotated, List, Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from shared.enums import PackageName, ProductType, Store
from shared.models.product import Price, Product, is_season_pass_product
from shared.utils.v8_shop import (
    ACTION_CREATE,
    ACTION_DEACTIVATE,
    ACTION_SKIP,
    ACTION_UNCHANGED,
    ACTION_UPDATE,
    HttpV8ShopItemClient,
    Plan,
    SourceProduct,
    V8ShopError,
    plan_product,
    sale_state,
)
from sqlalchemy import or_, select

from app.catalog import cash_catalog_product_ids
from app.config import config
from app.dependencies import session
from app.utils import verify_token
from app.v8_client import get_v8_shop_client

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/admin/v8", tags=["Admin"], dependencies=[Depends(verify_token)])

_IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")
_WRITE_ACTIONS = (ACTION_CREATE, ACTION_UPDATE, ACTION_DEACTIVATE)


class V8ProductSyncResult(BaseModel):
    dry_run: bool
    verse_id: str
    summary: dict
    items: List[dict]
    failed: List[dict]
    #: V8 에만 있고 IAP 상품 SKU 와 안 맞는 항목(필터 없이 돌렸을 때만, 보고만 — 손대지 않는다)
    v8_only: List[dict]


def _split(values: Optional[List[str]]) -> list[str]:
    """`?skus=a&skus=b` 와 `?skus=a,b` 둘 다 받는다."""
    out: list[str] = []
    for v in values or []:
        out.extend(x.strip() for x in str(v).split(",") if x.strip())
    return out


def _resolve_verse(verse_id: Optional[str]) -> str:
    allowed = list((config.v8_verses or {}).keys())
    if verse_id is None:
        if len(allowed) == 1:
            return allowed[0]
        raise HTTPException(status_code=400, detail=f"verse_id is required (allowed: {allowed})")
    match = next((v for v in allowed if v.lower() == verse_id.lower()), None)
    if match is None:
        raise HTTPException(status_code=400, detail=f"verse {verse_id} is not in API_V8_VERSES")
    return match


def _image_url(product: Product) -> Optional[str]:
    """상점 CDN 의 목록 그림. 호스트가 로컬 기본값이거나 경로가 그림 파일이 아니면 None(V8 그림은 건드리지 않음)."""
    host = (config.cdn_host_map.get(PackageName.NINE_CHRONICLES_V8.value) or "").rstrip("/")
    path = (product.path or "").strip().lstrip("/")
    if not host or "localhost" in host or not path.lower().endswith(_IMAGE_EXT):
        return None
    return f"{host}/{path}"


def _source(product: Product, vx: Optional[int], listed: bool = True) -> SourceProduct:
    # 캐릭터 한도: IAP 는 시즌패스 상품의 account_limit 을 아바타 기준으로 센다(purchase.py use_avatar=True).
    #   그 밖의 상품은 계정(에이전트) 기준이다.
    avatar_based = is_season_pass_product(product)
    return SourceProduct(
        id=product.id,
        sku=product.google_sku,
        name=product.name,
        product_type=product.product_type.name if product.product_type is not None else "",
        active=bool(product.active),
        open_at=product.open_timestamp,
        close_at=product.close_timestamp,
        account_limit=None if avatar_based else product.account_limit,
        avatar_limit=product.account_limit if avatar_based else None,
        daily_limit=product.daily_limit,
        weekly_limit=product.weekly_limit,
        vx_price=vx,
        image_url=_image_url(product),
        listed=listed,
    )


def _v8_prices(sess, product_ids: list[int]) -> dict[int, int]:
    """상품별 최신 V8 VX 가격 행(app/api/v8.py `_v8_price` 와 같은 규칙: 가장 최근 행, 0 이하는 없음)."""
    out: dict[int, int] = {}
    if not product_ids:
        return out
    rows = sess.scalars(
        select(Price)
        .where(Price.product_id.in_(product_ids), Price.store == Store.V8, Price.currency == "VX")
        .order_by(Price.id.desc())
    ).all()
    for r in rows:
        if r.product_id not in out:
            out[r.product_id] = int(r.price)
    return {k: v for k, v in out.items() if v > 0}


def _plans(sess, verse_items: list[dict], product_ids: list[int], skus: list[str], now: datetime) -> tuple[list[Plan], list[dict]]:
    filtered = bool(product_ids or skus)
    q = select(Product).order_by(Product.id)
    if filtered:
        conds = []
        if product_ids:
            conds.append(Product.id.in_(product_ids))
        if skus:
            conds.append(Product.google_sku.in_(skus))
        q = q.where(or_(*conds))
    selected = sess.scalars(q).all()
    selected_ids = {p.id for p in selected}
    products = selected
    if filtered:
        # 같은 SKU(=V8 항목 하나)를 가진 범위 밖 상품도 함께 읽는다 — 안 그러면 범위 안 상품 하나가
        #   다른 상품이 팔고 있는 V8 항목의 가격·제한을 덮거나 끈다
        same_sku = {p.google_sku for p in selected if p.google_sku}
        if same_sku:
            extra = sess.scalars(select(Product).where(Product.google_sku.in_(same_sku), Product.id.notin_(selected_ids))).all()
            products = sorted([*selected, *extra], key=lambda p: p.id)
    prices = _v8_prices(sess, [p.id for p in products])
    listed = cash_catalog_product_ids(sess, [p.id for p in products])
    by_sku_v8 = {str(x.get("productId")): x for x in verse_items}

    plans: list[Plan] = []
    # SKU(=V8 productId)가 같은 IAP 상품이 여럿이면: 판매 중인 것이 하나면 그것, 여럿이면 모두 건너뜀(사람 확인)
    groups: dict[str, list[Product]] = {}
    for p in products:
        if not p.google_sku:
            plans.append(Plan(product_id=p.id, sku=None, action=ACTION_SKIP, reason="no_google_sku", notable=filtered))
            continue
        groups.setdefault(p.google_sku, []).append(p)
    for sku, group in groups.items():
        srcs = [_source(p, prices.get(p.id), p.id in listed) for p in group]
        if len(srcs) == 1:
            chosen, others = srcs[0], []
        else:
            on_sale = [s for s in srcs if sale_state(s, now) is None]
            if len(on_sale) > 1:
                for s in srcs:
                    if s.id in selected_ids:
                        plans.append(Plan(product_id=s.id, sku=sku, action=ACTION_SKIP,
                                          reason=f"duplicate_sku: products {[x.id for x in on_sale]} are all on sale"))
                continue
            chosen = on_sale[0] if on_sale else max(srcs, key=lambda s: s.id)
            others = [s for s in srcs if s is not chosen]
        if chosen.id in selected_ids:
            plans.append(plan_product(chosen, by_sku_v8.get(sku), now))
        for s in others:
            if s.id in selected_ids:
                plans.append(Plan(product_id=s.id, sku=sku, action=ACTION_SKIP,
                                  reason=f"same_sku_as_product_{chosen.id}: V8 item follows product {chosen.id}",
                                  notable=filtered))

    if filtered:
        found_ids = selected_ids
        found_skus = {p.google_sku for p in selected}
        for pid in product_ids:
            if pid not in found_ids:
                plans.append(Plan(product_id=pid, sku=None, action=ACTION_SKIP, reason="not_found"))
        for sku in skus:
            if sku not in found_skus:
                plans.append(Plan(product_id=None, sku=sku, action=ACTION_SKIP, reason="not_found"))
        v8_only: list[dict] = []
    else:
        known = set(groups)
        v8_only = [
            {"v8_item_id": x.get("id"), "productId": x.get("productId"), "isActive": x.get("isActive"),
             "isArchived": x.get("isArchived")}
            for x in verse_items if str(x.get("productId")) not in known
        ]
    return plans, v8_only


@router.post("/products/sync", response_model=V8ProductSyncResult)
def sync_v8_products(
    dry_run: bool = True,
    verse_id: Optional[str] = None,
    product_ids: Annotated[Optional[List[str]], Query(description="IAP Product.id (반복 또는 쉼표)")] = None,
    skus: Annotated[Optional[List[str]], Query(description="IAP google_sku = V8 productId (반복 또는 쉼표)")] = None,
    verbose: bool = False,
    sess=Depends(session),
):
    """
    IAP 상품 → V8 VX 상점 상품(verse 소유자 토큰). 기본 드라이런 — `dry_run=false` 로 적용.

    - `verse_id`: `API_V8_VERSES` 의 verse(하나만 설정돼 있으면 생략 가능)
    - `product_ids`·`skus`: 범위(합집합). 없으면 모든 상품(무료·마일리지·비활성은 V8 에 있을 때만 비활성으로)
    - `verbose`: 필터 없이 돌릴 때 생략되는 항목(바뀔 것 없음·V8 에 없는 비활성 상품)도 목록에 싣는다
    """
    verse = _resolve_verse(verse_id)
    ids_raw = _split(product_ids)
    try:
        ids = [int(x) for x in ids_raw]
    except ValueError:
        raise HTTPException(status_code=400, detail="product_ids must be integers")
    sku_list = _split(skus)

    client = get_v8_shop_client()
    if isinstance(client, HttpV8ShopItemClient) and not client.token:
        raise HTTPException(status_code=503, detail="API_V8_OWNER_TOKEN is not configured")
    try:
        verse_items = [x for x in client.list_items(verse)
                       if str(x.get("verseId") or verse).lower() == verse.lower()]
    except V8ShopError as e:
        raise HTTPException(status_code=502, detail=f"V8 item list failed: {e}")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"V8 item list failed: {type(e).__name__}")

    now = datetime.now(timezone.utc)
    plans, v8_only = _plans(sess, verse_items, ids, sku_list, now)
    sess.commit()  # 읽기 트랜잭션을 끝내고 V8 을 부른다(느린 응답이 커넥션을 붙잡지 않게)

    summary = {a: 0 for a in (ACTION_CREATE, ACTION_UPDATE, ACTION_DEACTIVATE, ACTION_SKIP, ACTION_UNCHANGED)}
    summary.update(applied=0, failed=0)
    items: list[dict] = []
    failed: list[dict] = []
    for plan in plans:
        summary[plan.action] += 1
        view = plan.view()
        if not dry_run and plan.action in _WRITE_ACTIONS:
            try:
                if plan.action == ACTION_CREATE:
                    res = client.create_item({"verseId": verse, **plan.payload})
                    view["v8_item_id"] = (res or {}).get("id")
                else:
                    client.update_item(plan.v8_item_id, plan.payload)
                view["result"] = "ok"
                summary["applied"] += 1
                logger.info("[V8_SHOP_SYNC] applied", action=plan.action, product_id=plan.product_id, sku=plan.sku,
                            v8_item_id=view.get("v8_item_id"), fields=sorted(plan.changes))
            except Exception as e:  # noqa: BLE001 — 한 상품 실패로 나머지를 멈추지 않는다
                msg = str(e) if isinstance(e, V8ShopError) else type(e).__name__
                view["result"] = "failed"
                view["error"] = msg
                summary["failed"] += 1
                failed.append({"product_id": plan.product_id, "sku": plan.sku, "action": plan.action, "error": msg})
                logger.warning("[V8_SHOP_SYNC] failed", action=plan.action, product_id=plan.product_id, sku=plan.sku, error=msg)
        # 범위를 줬으면 전부, 아니면 조용한 건너뜀·바뀔 것 없음은 뺀다(verbose 면 전부)
        if verbose or ids or sku_list or (plan.notable and plan.action != ACTION_UNCHANGED):
            items.append(view)
    return V8ProductSyncResult(dry_run=dry_run, verse_id=verse, summary=summary, items=items, failed=failed, v8_only=v8_only)
