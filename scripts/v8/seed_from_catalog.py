#!/usr/bin/env python3
"""인터널 IAP 카탈로그(GET /api/product 응답 JSON, 읽기만 해서 저장한 파일)를 로컬 시험 DB 에 같은 상품 번호로 넣는다.
웹 미리보기(nc-web-spike src/mshop-ui/fixtures/products-internal-odin.json)의 상품 번호로 로컬 IAP 주문이 되게 하려는 것.
지급 내용(fav·아이템)은 넣지 않는다(지급 큐는 대역). 가격: USD 행 + V8 VX 행(VX = round(USD×100)).
  API_PG_DSN=postgresql://…/iap_v8_e2e_test python scripts/v8/seed_from_catalog.py <products.json>
"""
import json
import os
import sys

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from shared.enums import ProductAssetUISize, ProductRarity, ProductType, Store
from shared.models.product import Category, Price, Product, category_product_table
from shared.utils.v8 import vx_price_from_usd


def main():
    dsn = os.environ.get("API_PG_DSN", "")
    if "test" not in dsn.rsplit("/", 1)[-1] or not any(h in dsn for h in ("localhost", "127.0.0.1")):
        sys.exit("로컬 시험 DB 만")
    cats = json.load(open(sys.argv[1]))
    seen = {}
    for c in cats:
        for p in c["product_list"]:
            seen[p["id"]] = p
    n = 0
    with Session(create_engine(dsn)) as s:
        for pid, p in seen.items():
            if s.get(Product, pid):
                continue
            s.add(Product(id=pid, name=p["name"], google_sku=p["google_sku"], apple_sku=p.get("apple_sku") or "",
                          apple_sku_k=p.get("apple_sku_k") or "", product_type=ProductType(p["product_type"]),
                          active=True, daily_limit=p.get("daily_limit"), weekly_limit=p.get("weekly_limit"),
                          account_limit=p.get("account_limit"), required_level=p.get("required_level"),
                          mileage=p.get("mileage") or 0, mileage_price=p.get("mileage_price"),
                          rarity=ProductRarity(p.get("rarity", "Normal")), size=ProductAssetUISize(p.get("size", "1x1")),
                          path=p.get("path") or "x.png", l10n_key=p.get("l10n_key") or p["google_sku"]))
            s.flush()
            usd = next((x for x in p.get("price_list", []) if x.get("currency") == "USD"), None)
            if usd and p["product_type"] == "IAP" and float(usd["price"]) > 0:
                s.add(Price(product_id=pid, store=Store.GOOGLE, currency="USD", price=usd["price"], active=True))
                s.add(Price(product_id=pid, store=Store.V8, currency="VX", price=vx_price_from_usd(usd["price"]), active=True))
            n += 1
        s.execute(text("SELECT setval(pg_get_serial_sequence('product','id'), (SELECT max(id) FROM product))"))
        # 카테고리도 같은 번호로(켜진 카테고리에 있어야 게임 상점 카탈로그 = intent 허용, app/catalog.py)
        for c in cats:
            if not s.get(Category, c["id"]):
                s.add(Category(id=c["id"], name=c.get("name") or f"cat{c['id']}", order=c.get("order") or 0, active=True,
                               l10n_key=c.get("l10n_key") or f"CAT{c['id']}"))
                s.flush()
            for p in c["product_list"]:
                if not s.execute(select(category_product_table.c.product_id).where(
                        category_product_table.c.category_id == c["id"],
                        category_product_table.c.product_id == p["id"])).first():
                    s.execute(category_product_table.insert().values(category_id=c["id"], product_id=p["id"]))
        s.execute(text("SELECT setval(pg_get_serial_sequence('category','id'), (SELECT max(id) FROM category))"))
        s.commit()
    print(json.dumps({"inserted": n, "total": len(seen)}))


if __name__ == "__main__":
    main()
