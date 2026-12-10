"""게임 상점 카탈로그 노출 판정 — `GET /api/product`(app/api/product.py `product_list`)가 상품을 내보내는 기준.

그 목록에 실리는 상품 = ① 켜진 카테고리(`Category.active`)에 들어 있고 ② 현금 카탈로그(`point_shop_grantable=false`)
이며 ③ 상품이 켜져 있고 기간 안(`active`·open/close)인 것. 원작 모바일 상점·V8 웹 게임이 이 응답으로 상점을 그린다.

V8 결제(`/api/v8/intent`)와 V8 상점 동기화(`/api/admin/v8/products/sync`)는 ①·②를 여기서 같이 본다(③은 각자 이미 본다) —
게임 상점에 안 보이는 상품을 V8 에서 팔지 않게. `product_list` 와 판정이 갈라지지 않도록 기준을 바꾸면 양쪽을 같이 바꾼다.
"""
from typing import Iterable

from shared.models.product import Category, Product, category_product_table
from sqlalchemy import select


def cash_catalog_product_ids(sess, product_ids: Iterable[int]) -> set[int]:
    """주어진 상품 중 게임 상점 카탈로그(켜진 카테고리 + 현금 카탈로그)에 실리는 것의 id."""
    ids = list({int(i) for i in product_ids})
    if not ids:
        return set()
    rows = sess.execute(
        select(category_product_table.c.product_id)
        .join(Category, Category.id == category_product_table.c.category_id)
        .join(Product, Product.id == category_product_table.c.product_id)
        .where(
            category_product_table.c.product_id.in_(ids),
            Category.active.is_(True),
            Product.point_shop_grantable.is_(False),
        )
    ).all()
    return {r[0] for r in rows}


def in_cash_catalog(sess, product_id: int) -> bool:
    return product_id in cash_catalog_product_ids(sess, [product_id])
