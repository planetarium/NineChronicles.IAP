"""같은 영수증 uuid 의 지급 메시지가 두 번 와서 두 처리기가 동시에 돌 때 grant_items tx 는 하나만 만든다(재리뷰 11/30 ①).

두 처리기 모두 시작 때 "tx 없음"을 읽고, 행성 nonce 잠금을 기다린다. 먼저 잠근 쪽이 tx 를 만들고 커밋하면, 뒤쪽은
잠금 뒤 영수증 행을 잠그고 다시 읽어 그 tx 를 재사용(스테이징만)하거나 끝낸다. 여기서는 처리기 A 가 잠금을 잡기 직전에
처리기 B 를 끝까지 돌려 그 순서를 재현한다. 실제 DB(TEST_DB_URI) 를 쓰고, 노드·KMS·서명·스테이징은 전부 대역.
"""
import importlib
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import delete
from sqlalchemy.orm import Session

from shared.enums import PackageName, PlanetID, ProductAssetUISize, ProductType, ReceiptStatus, Store
from shared.models.product import Product
from shared.models.receipt import Receipt
from shared.schemas.message import SendProductMessage
from tests.worker.test_reconcile_purchase_signal import worker_app_imported


class _FakeGQL:
    def __init__(self, *a, **k):
        pass

    def get_next_nonce(self, address):
        return 7


class _AnyPlanetUrl(dict):
    def __missing__(self, key):
        return "http://fake"


class _FakeAccount:
    def __init__(self, *a, **k):
        self.address = "0x" + "a" * 40


@pytest.fixture
def worker_module():
    with worker_app_imported():
        yield importlib.import_module("app.tasks.send_product_task")


@pytest.fixture
def committed_receipt(db_engine):
    """처리기들은 각자 커넥션을 쓰므로 실제로 커밋한다(끝나면 지운다)."""
    with Session(db_engine) as s:
        sku = f"g_pkg_dup_{uuid.uuid4().hex[:8]}"
        p = Product(name=sku, google_sku=sku, apple_sku=sku + "_a", apple_sku_k=sku + "_k", product_type=ProductType.IAP,
                    active=True, size=ProductAssetUISize.ONE_BY_ONE, path=f"t/{sku}.png", l10n_key=sku.upper())
        s.add(p)
        s.flush()
        r = Receipt(store=Store.V8_TEST, order_id=f"v8:dup:{uuid.uuid4().hex}", data={"Store": "V8Payment"},
                    status=ReceiptStatus.VALID, product_id=p.id, package_name=PackageName.NINE_CHRONICLES_V8.value, planet_id=PlanetID.ODIN_INTERNAL.value,
                    agent_addr="0x" + "1" * 40, avatar_addr="0x" + "2" * 40)
        s.add(r)
        s.commit()
        rid, pid, ruuid = r.id, p.id, r.uuid
    yield ruuid
    with Session(db_engine) as s:
        s.execute(delete(Receipt).where(Receipt.id == rid))
        s.execute(delete(Product).where(Product.id == pid))
        s.commit()


@pytest.mark.parametrize("b_stages", [True, False], ids=["B_staged", "B_stage_failed"])
def test_same_uuid_concurrent_handlers_create_one_tx(worker_module, committed_receipt, db_engine, b_stages):
    m = worker_module
    created, staged = [], []

    def fake_create_tx(sess, account, receipt):
        created.append(receipt.nonce)
        return f"tx-{receipt.nonce}".encode()

    stage_results = iter([(b_stages, "ok" if b_stages else "node down", "txid-1" if b_stages else None), (True, "ok", "txid-1")])

    def fake_stage(receipt):
        staged.append(receipt.tx)
        return next(stage_results)

    real_lock = m.lock_planet_nonce
    state = {"nested": False}

    def lock_then_race(sess, planet_id):
        # A 가 잠그기 직전에 B 를 끝까지 돌린다(B 가 먼저 잠그고 tx 를 만들어 커밋)
        if not state["nested"]:
            state["nested"] = True
            m.handle(SendProductMessage(uuid=str(committed_receipt)))
        return real_lock(sess, planet_id)

    with patch.object(m, "engine", db_engine), patch.object(m, "GQL", _FakeGQL), \
            patch.object(m, "Account", _FakeAccount), patch.object(m, "create_tx", side_effect=fake_create_tx), \
            patch.object(m, "stage_tx", side_effect=fake_stage), patch.object(m, "lock_planet_nonce", side_effect=lock_then_race), \
            patch.object(type(m.config), "converted_gql_url_map", new=property(lambda self: _AnyPlanetUrl())):
        m.handle(SendProductMessage(uuid=str(committed_receipt)))

    assert created == [7], created  # tx 는 B 가 만든 하나뿐
    with Session(db_engine) as s:
        r = s.query(Receipt).filter(Receipt.uuid == committed_receipt).one()
        assert r.nonce == 7 and r.tx == b"tx-7".hex() and r.tx_id == "txid-1"
    # B 가 스테이징까지 했으면 A 는 끝, 실패했으면 A 가 같은 tx 를 스테이징만 다시
    assert staged == ([b"tx-7".hex()] if b_stages else [b"tx-7".hex(), b"tx-7".hex()])
