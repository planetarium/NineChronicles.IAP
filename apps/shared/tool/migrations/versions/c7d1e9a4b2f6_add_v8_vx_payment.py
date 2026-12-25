"""Add V8(VX) payment: store labels, v8_order, v8_event, receipt unique index for V8

Revision ID: c7d1e9a4b2f6
Revises: f3b8d2a7c591
Create Date: 2026-11-27 18:00:00.000000

배포 시 수동 적용이 필요하다(이미지 기동에 alembic 단계가 없다):

    cd apps/shared && alembic current   # f3b8d2a7c591 인지 먼저 확인
    cd apps/shared && alembic upgrade head

## 무엇을

1. `store` PG enum 에 `V8`·`V8_TEST` 라벨 — 원스토어(`a5f3c8d21b7e`)와 같은 `ADD VALUE IF NOT EXISTS`
   (테이블 재작성 없음, PG 10 은 트랜잭션 밖이어야 해서 autocommit_block).
2. `v8_order`·`v8_event` 테이블(shared/models/v8.py).
3. `receipt (order_id)` 유일 부분 색인 — V8·V8_TEST 를 합쳐서(store 라벨만 바꿔 같은 판매를 두 번 받지 못하게). 기존 WEB 중복 66건(purchase.py 주석)과 무관한
   새 store 라 바로 걸 수 있다. 같은 V8 판매(`v8:<verse>:<saleId>`)가 두 영수증이 되는 것을 DB 가 막는다.
   CONCURRENTLY(잠금 없음). 술어의 새 라벨은 1단계 autocommit_block 에서 이미 커밋돼 있어 쓸 수 있다
   (`store::text` 비교는 IMMUTABLE 이 아니라 부분 색인 술어에 못 쓴다).
   재실행 안전: 테이블은 없을 때만 만든다(색인 단계가 실패해도 앞 단계는 autocommit 으로 남기 때문).

## 잠금
- `v8_order` 의 외래 키(`product.id`·`receipt.id`)는 테이블을 만들 때 참조 테이블에 SHARE ROW EXCLUSIVE 를 잡는다 —
  `receipt` 쓰기(결제·지급)를 막는 잠금이라, 긴 트랜잭션 뒤에 줄을 서면 그동안 결제가 멈춘다. 그래서 테이블 생성 구간에
  `SET LOCAL lock_timeout = '5s'` 를 건다(못 잡으면 실패 — 테이블 생성은 같은 트랜잭션이라 되돌려지고, 다시 돌리면 된다).
  `receipt_id` 외래 키는 남긴다: 주문 → 영수증 연결은 상태 조회·health·재처리가 따라가는 값이고, 영수증 행은 지우지 않으며,
  잠금은 테이블 생성 순간뿐이다(빠른 실패로 결제 경로를 세우지 않는다).
- 유일 색인은 CONCURRENTLY 로 만든다. CONCURRENTLY 빌드가 실패하면 INVALID 색인이 남고, 다시 돌리면 `IF NOT EXISTS` 가 그걸
  "있음"으로 보고 넘어간다(c8f4a2e61b09 주의와 같은 함정) — 그러면 DB 가 같은 판매의 두 영수증을 막지 못한다. 그래서
  INVALID 로 남은 색인은 지우고 다시 만들고, 만든 뒤 `pg_index.indisvalid` 를 확인해 유효하지 않으면 실패한다.

## 주의
원스토어 마이그레이션과 같이 `autocommit_block()` 은 그때까지 적용된 앞 리비전까지 커밋한다 → 적용 전
`alembic current` 확인. 라벨은 롤백되지 않는다(PG 는 enum 라벨을 못 지움, 남아도 무해).
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c7d1e9a4b2f6"
down_revision = "f3b8d2a7c591"
branch_labels = None
depends_on = None

NEW_LABELS = ("V8", "V8_TEST")
RECEIPT_INDEX_NAME = "uq_receipt_v8_order"
RECEIPT_INDEX = f"""
CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {RECEIPT_INDEX_NAME}
    ON receipt (order_id)
 WHERE store IN ('V8', 'V8_TEST')
"""


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for label in NEW_LABELS:
            op.execute(f"ALTER TYPE store ADD VALUE IF NOT EXISTS '{label}'")

    existing = set(sa.inspect(op.get_bind()).get_table_names())
    # 외래 키가 receipt·product 에 SHARE ROW EXCLUSIVE 를 잡는다 — 줄 서서 결제를 세우지 말고 빨리 실패(도커스트링 "잠금").
    #   SET LOCAL 은 이 트랜잭션(아래 autocommit_block 이 커밋)까지만이지만, 같은 런의 다른 DDL 로 새지 않게 원복도 한다.
    op.execute("SET LOCAL lock_timeout = '5s'")
    if "v8_order" not in existing:
        _create_v8_order()
    if "v8_event" not in existing:
        _create_v8_event()
    op.execute("SET LOCAL lock_timeout = DEFAULT")

    with op.get_context().autocommit_block():
        _create_receipt_index()


def _receipt_index_valid():
    """uq_receipt_v8_order 의 pg_index.indisvalid — 색인이 없으면 None."""
    return op.get_bind().execute(
        sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:n)"), {"n": RECEIPT_INDEX_NAME}
    ).scalar()


def _create_receipt_index() -> None:
    """CONCURRENTLY 유일 색인 — 앞선 빌드가 INVALID 로 남겼으면 지우고 다시 만들고, 끝에 유효한지 확인한다."""
    if _receipt_index_valid() is False:
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {RECEIPT_INDEX_NAME}")
    op.execute(RECEIPT_INDEX)
    if _receipt_index_valid() is not True:
        raise RuntimeError(
            f"{RECEIPT_INDEX_NAME} is missing or INVALID after CREATE INDEX CONCURRENTLY — "
            "check duplicate V8 receipts (receipt.order_id where store in V8/V8_TEST) and rerun"
        )


def _create_v8_order() -> None:
    op.create_table(
        "v8_order",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("uuid", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("verse_id", sa.Text(), nullable=False),
        sa.Column("v8_account", sa.Text(), nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=False),
        sa.Column("sku", sa.Text(), nullable=False),
        sa.Column("agent_addr", sa.Text(), nullable=False),
        sa.Column("avatar_addr", sa.Text(), nullable=False),
        sa.Column("planet_id", sa.Text(), nullable=False),
        sa.Column("price_vx", sa.Integer(), nullable=True),
        sa.Column("status", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sale_id", sa.Text(), nullable=True),
        sa.Column("event_id", sa.Text(), nullable=True),
        sa.Column("receipt_id", sa.Integer(), nullable=True),
        sa.Column("msg", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.ForeignKeyConstraint(["product_id"], ["product.id"]),
        sa.ForeignKeyConstraint(["receipt_id"], ["receipt.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("uuid"),
        sa.UniqueConstraint("sale_id"),
    )
    op.create_index("ix_v8_order_v8_account", "v8_order", ["v8_account"])
    op.create_index("ix_v8_order_status", "v8_order", ["status"])
    op.create_index("ix_v8_order_match", "v8_order", ["v8_account", "sku", "status", "created_at"])


def _create_v8_event() -> None:
    op.create_table(
        "v8_event",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("event_id", sa.Text(), nullable=False),
        sa.Column("verse_id", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=True),
        sa.Column("sale_id", sa.Text(), nullable=True),
        sa.Column("result", sa.Text(), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.ForeignKeyConstraint(["order_id"], ["v8_order.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("event_id"),
        sa.UniqueConstraint("sale_id"),
    )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS uq_receipt_v8_order")
    op.drop_table("v8_event")
    op.drop_index("ix_v8_order_match", table_name="v8_order")
    op.drop_index("ix_v8_order_status", table_name="v8_order")
    op.drop_index("ix_v8_order_v8_account", table_name="v8_order")
    op.drop_table("v8_order")
    # store 라벨은 지우지 않는다(a5f3c8d21b7e 와 같은 이유).
