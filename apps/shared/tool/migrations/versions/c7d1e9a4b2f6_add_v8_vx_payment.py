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
RECEIPT_INDEX = """
CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_receipt_v8_order
    ON receipt (order_id)
 WHERE store IN ('V8', 'V8_TEST')
"""


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for label in NEW_LABELS:
            op.execute(f"ALTER TYPE store ADD VALUE IF NOT EXISTS '{label}'")

    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "v8_order" not in existing:
        _create_v8_order()
    if "v8_event" not in existing:
        _create_v8_event()

    with op.get_context().autocommit_block():
        op.execute(RECEIPT_INDEX)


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
