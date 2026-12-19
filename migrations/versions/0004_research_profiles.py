"""Add owned research profiles, active asset-key bindings, and per-profile preferences (P0b)."""
from alembic import op
import sqlalchemy as sa

revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def _index_names(inspector, table_name: str) -> set[str]:
    return {ix['name'] for ix in inspector.get_indexes(table_name) if ix.get('name')}


def _unique_names_and_cols(inspector, table_name: str) -> tuple[set[str], set[tuple[str, ...]]]:
    constraints = inspector.get_unique_constraints(table_name)
    names = {c['name'] for c in constraints if c.get('name')}
    cols = {tuple(c.get('column_names') or ()) for c in constraints}
    return names, cols


def _fk_names_and_sigs(inspector, table_name: str) -> tuple[set[str], set[tuple[tuple[str, ...], str, tuple[str, ...]]]]:
    fks = inspector.get_foreign_keys(table_name)
    names = {fk['name'] for fk in fks if fk.get('name')}
    sigs = {
        (tuple(fk.get('constrained_columns') or ()), str(fk.get('referred_table') or ''), tuple(fk.get('referred_columns') or ()))
        for fk in fks
    }
    return names, sigs


def _check_names(inspector, table_name: str) -> set[str]:
    return {ck['name'] for ck in inspector.get_check_constraints(table_name) if ck.get('name')}


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())

    # 1. research_profiles (parent table with (owner_id, id) unique constraint for same-owner composite FKs)
    if 'research_profiles' not in existing:
        op.create_table(
            'research_profiles',
            sa.Column('id', sa.String(36), primary_key=True),
            sa.Column('owner_id', sa.String(36), nullable=False, server_default='legacy'),
            sa.Column('display_name', sa.String(160), nullable=False),
            sa.Column('asset_type', sa.String(20), nullable=False, server_default='other'),
            sa.Column('market', sa.String(30), nullable=False, server_default=''),
            sa.Column('currency', sa.String(20), nullable=False, server_default=''),
            sa.Column('raw_symbol', sa.String(40), nullable=False, server_default=''),
            sa.Column('canonical_code', sa.String(60), nullable=False, server_default=''),
            sa.Column('provider_symbol', sa.String(60), nullable=False, server_default=''),
            sa.Column('exchange', sa.String(60), nullable=False, server_default=''),
            sa.Column('external_ids', sa.JSON(), nullable=False),
            sa.Column('field_sources', sa.JSON(), nullable=False),
            sa.Column('manual_locks', sa.JSON(), nullable=False),
            sa.Column('pending_suggestions', sa.JSON(), nullable=False),
            sa.Column('identity_status', sa.String(24), nullable=False, server_default='unconfirmed'),
            sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('version', sa.Integer(), nullable=False, server_default='1'),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint('owner_id', 'id', name='uq_research_profiles_owner_id_id'),
        )
        op.create_index('ix_research_profiles_owner_id', 'research_profiles', ['owner_id'])
        op.create_index('ix_research_profiles_owner_updated', 'research_profiles', ['owner_id', 'updated_at'])
    else:
        uq_names, uq_cols = _unique_names_and_cols(inspector, 'research_profiles')
        if 'uq_research_profiles_owner_id_id' not in uq_names and ('owner_id', 'id') not in uq_cols:
            op.create_unique_constraint(
                'uq_research_profiles_owner_id_id', 'research_profiles', ['owner_id', 'id']
            )
        ix_names = _index_names(inspector, 'research_profiles')
        if 'ix_research_profiles_owner_id' not in ix_names:
            op.create_index('ix_research_profiles_owner_id', 'research_profiles', ['owner_id'])
        if 'ix_research_profiles_owner_updated' not in ix_names:
            op.create_index('ix_research_profiles_owner_updated', 'research_profiles', ['owner_id', 'updated_at'])

    # 2. profile_bindings (one active binding per owner + asset_key, with effective window & composite FK)
    if 'profile_bindings' not in existing:
        op.create_table(
            'profile_bindings',
            sa.Column('id', sa.String(36), primary_key=True),
            sa.Column('owner_id', sa.String(36), nullable=False, server_default='legacy'),
            sa.Column('profile_id', sa.String(36), nullable=False),
            sa.Column('asset_key', sa.String(160), nullable=False),
            sa.Column('raw_symbol', sa.String(40), nullable=False, server_default=''),
            sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column('effective_from', sa.DateTime(timezone=True), nullable=False),
            sa.Column('effective_to', sa.DateTime(timezone=True), nullable=True),
            sa.Column('reason', sa.String(200), nullable=False, server_default=''),
            sa.Column('previous_asset_key', sa.String(160), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(
                ['owner_id', 'profile_id'],
                ['research_profiles.owner_id', 'research_profiles.id'],
                name='fk_profile_bindings_owner_profile',
                ondelete='RESTRICT',
            ),
            sa.CheckConstraint(
                '(is_active IS TRUE AND effective_to IS NULL) OR (is_active IS FALSE AND effective_to IS NOT NULL)',
                name='ck_profile_bindings_active_window',
            ),
        )
        op.create_index('ix_profile_bindings_owner_id', 'profile_bindings', ['owner_id'])
        op.create_index(
            'ix_profile_bindings_owner_profile_active',
            'profile_bindings',
            ['owner_id', 'profile_id', 'is_active'],
        )
        op.create_index(
            'uq_profile_bindings_owner_asset_active',
            'profile_bindings',
            ['owner_id', 'asset_key'],
            unique=True,
            postgresql_where=sa.text('is_active IS TRUE'),
        )
    else:
        fk_names, fk_sigs = _fk_names_and_sigs(inspector, 'profile_bindings')
        if (
            'fk_profile_bindings_owner_profile' not in fk_names
            and (('owner_id', 'profile_id'), 'research_profiles', ('owner_id', 'id')) not in fk_sigs
        ):
            op.create_foreign_key(
                'fk_profile_bindings_owner_profile',
                'profile_bindings',
                'research_profiles',
                ['owner_id', 'profile_id'],
                ['owner_id', 'id'],
                ondelete='RESTRICT',
            )
        ck_names = _check_names(inspector, 'profile_bindings')
        if 'ck_profile_bindings_active_window' not in ck_names:
            op.create_check_constraint(
                'ck_profile_bindings_active_window',
                'profile_bindings',
                '(is_active IS TRUE AND effective_to IS NULL) OR (is_active IS FALSE AND effective_to IS NOT NULL)',
            )
        ix_names = _index_names(inspector, 'profile_bindings')
        if 'ix_profile_bindings_owner_id' not in ix_names:
            op.create_index('ix_profile_bindings_owner_id', 'profile_bindings', ['owner_id'])
        if 'ix_profile_bindings_owner_profile_active' not in ix_names:
            op.create_index(
                'ix_profile_bindings_owner_profile_active',
                'profile_bindings',
                ['owner_id', 'profile_id', 'is_active'],
            )
        if 'uq_profile_bindings_owner_asset_active' not in ix_names:
            op.create_index(
                'uq_profile_bindings_owner_asset_active',
                'profile_bindings',
                ['owner_id', 'asset_key'],
                unique=True,
                postgresql_where=sa.text('is_active IS TRUE'),
            )

    # 3. profile_preferences (one row per owned profile: bounded tags & public HTTPS bookmarks)
    if 'profile_preferences' not in existing:
        op.create_table(
            'profile_preferences',
            sa.Column('id', sa.String(36), primary_key=True),
            sa.Column('owner_id', sa.String(36), nullable=False, server_default='legacy'),
            sa.Column('profile_id', sa.String(36), nullable=False),
            sa.Column('tags', sa.JSON(), nullable=False),
            sa.Column('bookmarks', sa.JSON(), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint('owner_id', 'profile_id', name='uq_profile_preferences_owner_profile'),
            sa.ForeignKeyConstraint(
                ['owner_id', 'profile_id'],
                ['research_profiles.owner_id', 'research_profiles.id'],
                name='fk_profile_preferences_owner_profile',
                ondelete='CASCADE',
            ),
        )
        op.create_index('ix_profile_preferences_owner_id', 'profile_preferences', ['owner_id'])
    else:
        uq_names, uq_cols = _unique_names_and_cols(inspector, 'profile_preferences')
        if 'uq_profile_preferences_owner_profile' not in uq_names and ('owner_id', 'profile_id') not in uq_cols:
            op.create_unique_constraint(
                'uq_profile_preferences_owner_profile', 'profile_preferences', ['owner_id', 'profile_id']
            )
        fk_names, fk_sigs = _fk_names_and_sigs(inspector, 'profile_preferences')
        if (
            'fk_profile_preferences_owner_profile' not in fk_names
            and (('owner_id', 'profile_id'), 'research_profiles', ('owner_id', 'id')) not in fk_sigs
        ):
            op.create_foreign_key(
                'fk_profile_preferences_owner_profile',
                'profile_preferences',
                'research_profiles',
                ['owner_id', 'profile_id'],
                ['owner_id', 'id'],
                ondelete='CASCADE',
            )
        ix_names = _index_names(inspector, 'profile_preferences')
        if 'ix_profile_preferences_owner_id' not in ix_names:
            op.create_index('ix_profile_preferences_owner_id', 'profile_preferences', ['owner_id'])


def downgrade():
    raise RuntimeError('请使用升级前备份恢复；降级不会自动删除研究档案、绑定与偏好记录。')
