"""같은 agent 의 마일리지를 건드리는 요청이 겹쳐도 잔액·지급·영수증이 맞는지 본다(실제 Postgres).

마일리지 행을 다른 연결이 잠가 둔 채 요청을 모두 그 행 앞까지 보낸 다음 풀어 준다. 요청마다 자기
Session 을 쓰고 실제로 commit 하므로, 되돌리는 `db_session` 대신 만든 행을 끝에 지운다.

실행: 리포 루트에서 `TEST_DB_URI=… PYTHONPATH=apps/api:apps/shared python -m pytest tests/api/test_mileage_concurrency.py`
"""
import json
import os
import sys
import threading
import time
from collections import Counter

import pytest
from shared.enums import (
    PackageName,
    PlanetID,
    ProductAssetUISize,
    ProductType,
    ReceiptStatus,
    Store,
)
from shared.models.mileage import Mileage
from shared.models.product import Product
from shared.models.receipt import Receipt
from shared.models.user import AvatarLevel
from shared.schemas.receipt import FreeReceiptSchema, ReceiptSchema
from sqlalchemy import create_engine, delete, event, select, text, update
from sqlalchemy.orm import Session

API_ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "apps", "api")

CONCURRENCY = 8
AGENT = "0x12345678901234567890123456789012345678ab"
AVATAR = "0x1a3e21fd1332f3b17602bb291a4cbed4ff05e6f1"  # AGENT 의 아바타 슬롯 0
PLANET = PlanetID.ODIN_INTERNAL
SKU = "g_mileage_concurrency"
PRICE = 100


@pytest.fixture(scope="module")
def purchase_api():
    sys.path.insert(0, API_ROOT)
    try:
        from app.api import purchase
    finally:
        sys.path.remove(API_ROOT)
    return purchase


@pytest.fixture
def engine(db_engine):
    """요청 8개 + 잠금 연결 + 감시 연결이 동시에 붙을 만큼 풀이 넉넉한 엔진. 만든 행은 끝에 지운다."""
    e = create_engine(db_engine.url, pool_size=20)
    yield e
    with Session(e) as s:
        s.execute(delete(Receipt).where(Receipt.agent_addr == AGENT))
        s.execute(delete(Mileage).where(Mileage.agent_addr == AGENT))
        s.execute(delete(AvatarLevel).where(AvatarLevel.agent_addr == AGENT))
        s.execute(delete(Product).where(Product.google_sku.startswith(SKU)))
        s.commit()
    e.dispose()


@pytest.fixture(autouse=True)
def sent(monkeypatch, purchase_api):
    """소유 확인은 통과로 두고, 워커로 보낸 지급 요청을 모은다."""
    messages = []
    monkeypatch.setattr(purchase_api, "verify_avatar_owner", lambda _receipt: None)
    monkeypatch.setattr(
        purchase_api,
        "send_to_worker",
        lambda _name, msg: messages.append(msg["uuid"]) or "task",
    )
    return messages


def add_product(engine, product_type, suffix="", **kw) -> int:
    sku = f"{SKU}{suffix}"
    product = Product(
        name="test product",
        google_sku=sku,
        apple_sku=sku,
        apple_sku_k=sku,
        product_type=product_type,
        active=True,
        size=ProductAssetUISize.ONE_BY_ONE,
        path="test.png",
        l10n_key="TEST",
        mileage=kw.pop("mileage", 0),
        **kw,
    )
    with Session(engine) as s:
        s.add(product)
        s.commit()
        return product.id


def set_balance(engine, value: int):
    with Session(engine) as s:
        s.add(Mileage(agent_addr=AGENT, mileage=value))
        s.commit()


def balance(engine) -> int:
    with Session(engine) as s:
        return s.scalar(select(Mileage.mileage).where(Mileage.agent_addr == AGENT))


def receipts(engine, status=None):
    stmt = select(Receipt).where(Receipt.agent_addr == AGENT).order_by(Receipt.id)
    if status is not None:
        stmt = stmt.where(Receipt.status == status)
    with Session(engine) as s:
        return s.scalars(stmt).all()


def free_schema(suffix=""):
    return FreeReceiptSchema(
        sku=f"{SKU}{suffix}",
        agentAddress=AGENT,
        avatarAddress=AVATAR,
        store=Store.TEST,
        planetId=PLANET.value.decode(),
    )


def buy_with_mileage(purchase_api):
    return lambda sess, _i: purchase_api.mileage_product(
        free_schema(), x_iap_packagename=PackageName.NINE_CHRONICLES_M, sess=sess
    )


def claim_free(purchase_api, suffix):
    return lambda sess, _i: purchase_api.free_product(
        free_schema(suffix), x_iap_packagename=PackageName.NINE_CHRONICLES_M, sess=sess
    )


def pay(purchase_api, product_id):
    """유료 결제(/request). 주문마다 order_id 가 다르다."""
    return lambda sess, i: purchase_api.request_product(
        ReceiptSchema(
            store=Store.TEST,
            data=json.dumps(
                {
                    "productId": product_id,
                    "orderId": f"order-mileage-concurrency-{i}",
                    "purchaseTime": 1790000000,
                }
            ),
            agentAddress=AGENT,
            avatarAddress=AVATAR,
            planetId=PLANET.value.decode(),
        ),
        x_iap_packagename=PackageName.NINE_CHRONICLES_M,
        sess=sess,
    )


def wait_lock_waiters(engine, n: int, timeout: float = 10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with engine.connect() as c:
            waiting = c.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
        if waiting >= n:
            return
        time.sleep(0.05)
    raise AssertionError(f"{n} 건이 마일리지 행에서 기다려야 한다")


def run_overlapped(engine, calls, hold):
    """`hold` 문장으로 마일리지 행을 잠근 채 `calls` 를 모두 그 앞까지 보내고, commit 해서 푼다."""
    results = [None] * len(calls)

    def run(i):
        with Session(engine) as sess:
            try:
                results[i] = calls[i](sess, i).status
            except Exception as e:  # 아래에서 확인한다
                results[i] = e

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(calls))]
    with engine.connect() as conn:
        conn.execute(hold)
        try:
            for t in threads:
                t.start()
            wait_lock_waiters(engine, len(calls))
        finally:
            conn.commit()
            for t in threads:
                t.join(timeout=30)
    assert not [t for t in threads if t.is_alive()]
    return results


LOCK_ROW = select(Mileage.id).where(Mileage.agent_addr == AGENT).with_for_update()


def test_overlapped_purchases_spend_balance_once(engine, purchase_api, sent):
    """한 번 살 수 있는 잔액이면 8건이 겹쳐도 한 건만 지급하고, 나머지는 평소의 잔액 부족으로 끝난다."""
    add_product(engine, ProductType.MILEAGE, mileage_price=PRICE)
    set_balance(engine, PRICE)

    results = run_overlapped(
        engine, [buy_with_mileage(purchase_api)] * CONCURRENCY, LOCK_ROW
    )

    valid = receipts(engine, ReceiptStatus.VALID)
    assert len(valid) == 1
    assert sent == [str(valid[0].uuid)]
    assert (valid[0].mileage_change, valid[0].mileage_result) == (-PRICE, 0)
    assert balance(engine) == 0

    errors = [x for x in results if isinstance(x, Exception)]
    assert len(errors) == CONCURRENCY - 1
    assert all(
        isinstance(e, ValueError) and "is not enough to buy" in str(e) for e in errors
    )
    rejected = receipts(engine, ReceiptStatus.NOT_ENOUGH_MILEAGE)
    assert len(rejected) == CONCURRENCY - 1
    assert all(x.msg.startswith("0 is not enough to buy product") for x in rejected)
    assert all((x.mileage_change, x.mileage_result) == (0, 0) for x in rejected)


def test_overlapped_purchases_each_pay(engine, purchase_api, sent):
    """세 번 살 수 있는 잔액이면 세 건만 지급하고 영수증마다 그때의 잔액이 남는다."""
    add_product(engine, ProductType.MILEAGE, mileage_price=PRICE)
    set_balance(engine, PRICE * 3 + 50)

    run_overlapped(engine, [buy_with_mileage(purchase_api)] * CONCURRENCY, LOCK_ROW)

    valid = receipts(engine, ReceiptStatus.VALID)
    assert sorted(x.mileage_result for x in valid) == [50, 150, 250]
    assert len(sent) == 3
    assert balance(engine) == 50


@pytest.mark.parametrize("limit", [1, 3])
def test_overlapped_purchases_fill_exactly_the_limit(engine, purchase_api, sent, limit):
    """한도 검사도 같은 잠금 안에서 한다 — 잔액이 넉넉하면 한도만큼 지급하고 나머지는 한도 초과다."""
    add_product(engine, ProductType.MILEAGE, mileage_price=PRICE, account_limit=limit)
    set_balance(engine, PRICE * CONCURRENCY)

    run_overlapped(engine, [buy_with_mileage(purchase_api)] * CONCURRENCY, LOCK_ROW)

    assert Counter(x.status for x in receipts(engine)) == {
        ReceiptStatus.VALID: limit,
        ReceiptStatus.PURCHASE_LIMIT_EXCEED: CONCURRENCY - limit,
    }
    assert len(sent) == limit
    assert balance(engine) == PRICE * (CONCURRENCY - limit)


def test_overlapped_earning_and_spending_both_count(engine, purchase_api, sent):
    """유료 결제·무료 상품 적립과 마일리지 구매가 겹쳐도 어느 쪽도 사라지지 않는다."""
    add_product(engine, ProductType.MILEAGE, mileage_price=PRICE)
    paid = add_product(engine, ProductType.IAP, "_paid", mileage=7)
    add_product(engine, ProductType.FREE, "_free", mileage=3)
    set_balance(engine, 1000)

    results = run_overlapped(
        engine,
        [buy_with_mileage(purchase_api)] * 3
        + [pay(purchase_api, paid)] * 3
        + [claim_free(purchase_api, "_free")] * 2,
        LOCK_ROW,
    )

    assert results == [ReceiptStatus.VALID] * 8
    assert len(sent) == 8
    assert balance(engine) == 1000 - 3 * PRICE + 3 * 7 + 2 * 3
    assert Counter(x.mileage_change for x in receipts(engine)) == {
        -PRICE: 3,
        7: 3,
        3: 2,
    }


def test_overlapped_first_earning_without_row(engine, purchase_api, sent):
    """마일리지 행이 아직 없는 agent 의 첫 결제들이 겹쳐도 모두 적립된다."""
    paid = add_product(engine, ProductType.IAP, "_paid", mileage=7)

    results = run_overlapped(
        engine,
        [pay(purchase_api, paid)] * CONCURRENCY,
        # 다른 요청이 막 행을 만들고 아직 commit 하지 않은 상태
        text(
            "INSERT INTO mileage (agent_addr, mileage, created_at, updated_at) "
            f"VALUES ('{AGENT}', 5, now(), now())"
        ),
    )

    assert results == [ReceiptStatus.VALID] * CONCURRENCY
    assert balance(engine) == 5 + 7 * CONCURRENCY
    assert len(receipts(engine, ReceiptStatus.VALID)) == CONCURRENCY


def test_level_lookup_runs_without_the_lock_and_balance_is_checked_again(
    engine, purchase_api, monkeypatch, sent
):
    """레벨 조회(노드 왕복) 동안 마일리지 행을 쥐지 않고, 그 사이 줄어든 잔액을 다시 본다."""
    add_product(engine, ProductType.MILEAGE, mileage_price=PRICE, required_level=10)
    set_balance(engine, PRICE)

    def node_level(_receipt):
        with Session(engine) as other:  # 잠겨 있으면 여기서 바로 실패한다
            other.execute(LOCK_ROW.with_for_update(nowait=True))
            other.execute(
                update(Mileage).where(Mileage.agent_addr == AGENT).values(mileage=30)
            )
            other.commit()
        return 50

    monkeypatch.setattr(purchase_api, "fetch_avatar_level", node_level)

    with Session(engine) as sess, pytest.raises(ValueError, match="^30 is not enough"):
        buy_with_mileage(purchase_api)(sess, 0)

    assert [x.status for x in receipts(engine)] == [ReceiptStatus.NOT_ENOUGH_MILEAGE]
    assert balance(engine) == 30
    assert sent == []


@pytest.mark.parametrize("endpoint", ["mileage", "free", "request"])
def test_mileage_row_is_locked_after_avatar_level(
    engine, purchase_api, monkeypatch, endpoint
):
    """세 경로 모두 avatar_level 을 먼저 쓰고 마일리지 행을 잠근다 — 순서가 같아 서로 물리지 않는다.
    잠근 뒤에는 노드를 부르지 않는다."""
    steps = []
    monkeypatch.setattr(
        purchase_api, "fetch_avatar_level", lambda _receipt: steps.append("node") or 50
    )
    kind = {
        "mileage": ProductType.MILEAGE,
        "free": ProductType.FREE,
        "request": ProductType.IAP,
    }[endpoint]
    product_id = add_product(
        engine, kind, mileage_price=PRICE, required_level=10, account_limit=5
    )
    set_balance(engine, PRICE)
    call = {
        "mileage": buy_with_mileage(purchase_api),
        "free": claim_free(purchase_api, ""),
        "request": pay(purchase_api, product_id),
    }[endpoint]

    def record(_conn, _cursor, statement, *_a):
        if statement.startswith("INSERT INTO avatar_level"):
            steps.append("avatar_level")
        elif "FROM mileage" in statement and "FOR UPDATE" in statement:
            steps.append("lock")

    event.listen(engine, "before_cursor_execute", record)
    with Session(engine) as sess:
        assert call(sess, 0).status == ReceiptStatus.VALID

    assert steps == ["node", "avatar_level", "lock"]
