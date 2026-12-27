"""Guided store setup (GateKeeper onboarding) Phase 1A: onboarding_sessions, onboarding_action_log, onboarding_snapshots.

Revision ID: 0039_gatekeeper_onboarding
Revises: 0038_agent_budget_keys
Create Date: 2026-12-27
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0039_gatekeeper_onboarding"
down_revision: str | Sequence[str] | None = "0038_agent_budget_keys"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SESSIONS = "onboarding_sessions"
ACTION_LOG = "onboarding_action_log"
SNAPSHOTS = "onboarding_snapshots"

PLATFORMS = ("woocommerce", "shopify")
SHOPIFY_MODES = ("pay_link", "partner_bridge")
ENVIRONMENTS = ("testnet", "mainnet")
STATES = (
    "created",
    "recon_complete",
    "awaiting_plugin_install",
    "ownership_verified",
    "applied_testnet",
    "testnet_verified",
    "completed",
    "rolled_back",
    "partial_rollback",
    "halted_human_handoff",
    "expired",
)
ACTORS = ("merchant", "system")
ACTION_STATUSES = ("ok", "error", "halted", "skipped")


def _sql(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _json_type() -> sa.JSON:
    return sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.create_table(
        SESSIONS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("merchant_id", sa.Uuid(), nullable=False),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("shopify_mode", sa.String(length=32), nullable=True),
        sa.Column("environment", sa.String(length=16), server_default="testnet", nullable=False),
        sa.Column("store_url", sa.String(length=500), nullable=False),
        sa.Column("state", sa.String(length=32), server_default="created", nullable=False),
        sa.Column("current_step", sa.String(length=64), server_default="recon", nullable=False),
        sa.Column("consecutive_failures", sa.Integer(), server_default="0", nullable=False),
        sa.Column("ownership_verified", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("testnet_tx_id", sa.String(length=64), nullable=True),
        sa.Column("encrypted_creds_blob", sa.LargeBinary(), nullable=True),
        sa.Column("creds_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pending_approval_json", _json_type(), nullable=True),
        sa.Column("handoff_reference_id", sa.String(length=64), nullable=True),
        sa.Column("handoff_bundle_json", _json_type(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_onboarding_sessions")),
        sa.ForeignKeyConstraint(
            ["merchant_id"],
            ["merchants.id"],
            name=op.f("fk_onboarding_sessions_merchant_id_merchants"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("handoff_reference_id", name=op.f("uq_onboarding_sessions_handoff_reference_id")),
        sa.CheckConstraint(f"platform IN ({_sql(PLATFORMS)})", name=op.f("ck_onboarding_sessions_platform_known")),
        sa.CheckConstraint(
            f"shopify_mode IS NULL OR shopify_mode IN ({_sql(SHOPIFY_MODES)})",
            name=op.f("ck_onboarding_sessions_shopify_mode_known"),
        ),
        sa.CheckConstraint(
            f"environment IN ({_sql(ENVIRONMENTS)})", name=op.f("ck_onboarding_sessions_environment_known")
        ),
        sa.CheckConstraint(f"state IN ({_sql(STATES)})", name=op.f("ck_onboarding_sessions_state_known")),
        sa.CheckConstraint("consecutive_failures >= 0", name=op.f("ck_onboarding_sessions_failures_nonneg")),
    )
    op.create_index("ix_onboarding_sessions_merchant_id", SESSIONS, ["merchant_id"])
    op.create_index("ix_onboarding_sessions_merchant_created", SESSIONS, ["merchant_id", "created_at"])
    op.create_index("ix_onboarding_sessions_merchant_state", SESSIONS, ["merchant_id", "state"])

    op.create_table(
        ACTION_LOG,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("actor", sa.String(length=32), nullable=False),
        sa.Column("action_type", sa.String(length=64), nullable=False),
        sa.Column("target", sa.String(length=256), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("summary", sa.String(length=500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_onboarding_action_log")),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["onboarding_sessions.id"],
            name=op.f("fk_onboarding_action_log_session_id_onboarding_sessions"),
        ),
        sa.UniqueConstraint("session_id", "seq", name=op.f("uq_onboarding_action_log_session_id_seq")),
        sa.CheckConstraint(f"actor IN ({_sql(ACTORS)})", name=op.f("ck_onboarding_action_log_actor_known")),
        sa.CheckConstraint(f"status IN ({_sql(ACTION_STATUSES)})", name=op.f("ck_onboarding_action_log_status_known")),
    )
    op.create_index("ix_onboarding_action_log_session_id", ACTION_LOG, ["session_id"])
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute(
            """
            CREATE OR REPLACE FUNCTION onboarding_action_log_append_only() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'onboarding_action_log is append-only';
            END;
            $$ LANGUAGE plpgsql
            """
        )
        op.execute(
            "CREATE TRIGGER trg_onboarding_action_log_append_only BEFORE UPDATE OR DELETE ON onboarding_action_log "
            "FOR EACH ROW EXECUTE FUNCTION onboarding_action_log_append_only()"
        )
    elif dialect == "sqlite":
        op.execute(
            "CREATE TRIGGER trg_onboarding_action_log_no_update BEFORE UPDATE ON onboarding_action_log "
            "BEGIN SELECT RAISE(ABORT, 'onboarding_action_log is append-only'); END"
        )
        op.execute(
            "CREATE TRIGGER trg_onboarding_action_log_no_delete BEFORE DELETE ON onboarding_action_log "
            "BEGIN SELECT RAISE(ABORT, 'onboarding_action_log is append-only'); END"
        )

    op.create_table(
        SNAPSHOTS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("resource_type", sa.String(length=64), nullable=False),
        sa.Column("resource_id", sa.String(length=256), nullable=False),
        sa.Column("before_json", _json_type(), nullable=True),
        sa.Column("after_json", _json_type(), nullable=True),
        sa.Column("rolled_back_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_onboarding_snapshots")),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["onboarding_sessions.id"],
            name=op.f("fk_onboarding_snapshots_session_id_onboarding_sessions"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("session_id", "seq", name=op.f("uq_onboarding_snapshots_session_id_seq")),
    )
    op.create_index("ix_onboarding_snapshots_session_id", SNAPSHOTS, ["session_id"])


def downgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_onboarding_action_log_append_only ON onboarding_action_log")
        op.execute("DROP FUNCTION IF EXISTS onboarding_action_log_append_only()")
    elif dialect == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS trg_onboarding_action_log_no_update")
        op.execute("DROP TRIGGER IF EXISTS trg_onboarding_action_log_no_delete")
    op.drop_index("ix_onboarding_snapshots_session_id", table_name=SNAPSHOTS)
    op.drop_table(SNAPSHOTS)
    op.drop_index("ix_onboarding_action_log_session_id", table_name=ACTION_LOG)
    op.drop_table(ACTION_LOG)
    op.drop_index("ix_onboarding_sessions_merchant_state", table_name=SESSIONS)
    op.drop_index("ix_onboarding_sessions_merchant_created", table_name=SESSIONS)
    op.drop_index("ix_onboarding_sessions_merchant_id", table_name=SESSIONS)
    op.drop_table(SESSIONS)
