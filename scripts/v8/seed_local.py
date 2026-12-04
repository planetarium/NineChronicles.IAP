#!/usr/bin/env python3
"""로컬 시험 DB 에 V8 시험 상품을 넣는다(이름에 'test' 가 든 로컬 DB 만). 이미 있으면 그대로 둔다.
  g_pkg_v8e2e01 : 유료 1x1, USD 2.99 → VX 299, 마일리지 48, 계정 한도 없음
  g_pkg_v8e2e02 : 유료, USD 1.99 → VX 199, 계정 한도 1
  g_pkg_v8e2efree : 무료, 일 1회
게임 상점 카탈로그(켜진 카테고리 V8E2E)에 넣는다 — intent 가 카탈로그 밖 상품을 거절한다(app/catalog.py).
출력: JSON {sku: product_id}
"""
import json
import os
import sys

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from shared.enums import ProductAssetUISize, ProductType, Store
from shared.models.product import Category, Price, Product, category_product_table
from shared.utils.v8 import vx_price_from_usd


def main():
    dsn = os.environ.get("API_PG_DSN", "")
    if "test" not in dsn.rsplit("/", 1)[-1] or not any(h in dsn for h in ("localhost", "127.0.0.1")):
        sys.exit("로컬 시험 DB 만")
    out = {}
    with Session(create_engine(dsn)) as s:
        cat = s.scalar(select(Category).where(Category.name == "V8E2E"))
        if not cat:
            cat = Category(name="V8E2E", order=1, active=True, l10n_key="V8E2E")
            s.add(cat)
            s.flush()
        for sku, ptype, usd, mileage, limits in [
            ("g_pkg_v8e2e01", ProductType.IAP, 2.99, 48, {}),
            ("g_pkg_v8e2e02", ProductType.IAP, 1.99, 32, {"account_limit": 1}),
            ("g_pkg_v8e2efree", ProductType.FREE, None, 0, {"daily_limit": 1}),
        ]:
            p = s.scalar(select(Product).where(Product.google_sku == sku))
            if not p:
                p = Product(name=sku, google_sku=sku, apple_sku=sku + "_a", apple_sku_k=sku + "_k", product_type=ptype,
                            active=True, size=ProductAssetUISize.ONE_BY_ONE, path=f"test/{sku}.png",
                            l10n_key=sku.upper(), mileage=mileage, **limits)
                s.add(p)
                s.flush()
                if usd:
                    s.add(Price(product_id=p.id, store=Store.GOOGLE, currency="USD", price=usd, active=True))
                    s.add(Price(product_id=p.id, store=Store.V8, currency="VX", price=vx_price_from_usd(usd), active=True))
            linked = s.execute(select(category_product_table.c.product_id).where(
                category_product_table.c.category_id == cat.id, category_product_table.c.product_id == p.id)).first()
            if not linked:
                s.execute(category_product_table.insert().values(category_id=cat.id, product_id=p.id))
            out[sku] = p.id
        s.commit()
    print(json.dumps(out))


if __name__ == "__main__":
    main()
