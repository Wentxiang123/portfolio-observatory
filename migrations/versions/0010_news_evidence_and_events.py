"""N1 additive news evidence, research events, and owner-scoped match/refresh state tables (migration 0010).

Explicit Alembic DDL only (no metadata.create_all, never alters or drops existing tables).
- Public evidence (`news_items`), normalized events (`research_events`), and event-evidence
  links (`research_event_evidences`) contain NO owner-private fields.
- Private matches (`profile_event_matches`) and refresh watermarks (`profile_refresh_states`)
  enforce composite foreign keys `(owner_id, profile_id) -> research_profiles(owner_id, id)`
  to guarantee strict owner isolation at the database level.
"""
from alembic import op
import sqlalchemy as sa

revision = '0010'
down_revision = '0009'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    # 1. Public raw evidence items (news_items)
    if 'news_items' not in existing_tables:
        op.create_table(
            'news_items',
            sa.Column('id', sa.String(length=36), nullable=False),
            sa.Column('source', sa.String(length=48), nullable=False),
            sa.Column('external_id', sa.String(length=160), nullable=False),
            sa.Column('content_version', sa.Integer(), nullable=False),
            sa.Column('canonical_url', sa.String(length=450), nullable=False),
            sa.Column('title', sa.String(length=300), nullable=False),
            sa.Column('summary', sa.Text(), nullable=False),
            sa.Column('published_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('fetched_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('evidence_locator', sa.JSON(), nullable=False),
            sa.Column('parser_version', sa.String(length=32), nullable=False),
            sa.Column('content_sha256', sa.String(length=64), nullable=False),
            sa.Column('entity_key', sa.String(length=160), nullable=False),
            sa.Column('entity_name', sa.String(length=160), nullable=False),
            sa.Column('correction_status', sa.String(length=24), nullable=False),
            sa.Column('supersedes_item_id', sa.String(length=36), nullable=True),
            sa.Column('quality_status', sa.String(length=24), nullable=False),
            sa.Column('quality_issues', sa.JSON(), nullable=False),
            sa.Column('is_official', sa.Boolean(), nullable=False),
            sa.Column('payload', sa.JSON(), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint('content_version >= 1', name='ck_news_items_content_version'),
            sa.CheckConstraint(
                "correction_status IN ('original', 'amended', 'retracted')",
                name='ck_news_items_correction_status',
            ),
            sa.CheckConstraint(
                "quality_status IN ('passed', 'degraded', 'rejected')",
                name='ck_news_items_quality_status',
            ),
            sa.ForeignKeyConstraint(
                ['supersedes_item_id'],
                ['news_items.id'],
                name='fk_news_items_supersedes',
                ondelete='SET NULL',
            ),
            sa.PrimaryKeyConstraint('id'),
        )

    ni_indexes = {idx['name'] for idx in sa.inspect(bind).get_indexes('news_items')}
    if 'uq_news_items_source_ext_ver' not in ni_indexes:
        op.create_index(
            'uq_news_items_source_ext_ver',
            'news_items',
            ['source', 'external_id', 'content_version'],
            unique=True,
        )
    if 'ix_news_items_source_ext' not in ni_indexes:
        op.create_index('ix_news_items_source_ext', 'news_items', ['source', 'external_id'], unique=False)
    if 'ix_news_items_published' not in ni_indexes:
        op.create_index('ix_news_items_published', 'news_items', ['published_at', 'id'], unique=False)
    if 'ix_news_items_entity' not in ni_indexes:
        op.create_index('ix_news_items_entity', 'news_items', ['entity_key', 'published_at'], unique=False)

    # 2. Public normalized events (research_events)
    if 'research_events' not in existing_tables:
        op.create_table(
            'research_events',
            sa.Column('id', sa.String(length=36), nullable=False),
            sa.Column('event_key', sa.String(length=200), nullable=False),
            sa.Column('subject_key', sa.String(length=160), nullable=False),
            sa.Column('subject_name', sa.String(length=160), nullable=False),
            sa.Column('market', sa.String(length=30), nullable=False),
            sa.Column('currency', sa.String(length=20), nullable=False),
            sa.Column('event_type', sa.String(length=48), nullable=False),
            sa.Column('title', sa.String(length=300), nullable=False),
            sa.Column('summary', sa.Text(), nullable=False),
            sa.Column('scheduled_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('status', sa.String(length=24), nullable=False),
            sa.Column('quality_status', sa.String(length=24), nullable=False),
            sa.Column('quality_issues', sa.JSON(), nullable=False),
            sa.Column('revision_count', sa.Integer(), nullable=False),
            sa.Column('latest_evidence_id', sa.String(length=36), nullable=True),
            sa.Column('tags', sa.JSON(), nullable=False),
            sa.Column('payload', sa.JSON(), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint(
                "status IN ('scheduled', 'published', 'revised', 'retracted')",
                name='ck_research_events_status',
            ),
            sa.CheckConstraint(
                "quality_status IN ('passed', 'degraded', 'rejected')",
                name='ck_research_events_quality_status',
            ),
            sa.CheckConstraint('revision_count >= 0', name='ck_research_events_revision_count'),
            sa.ForeignKeyConstraint(
                ['latest_evidence_id'],
                ['news_items.id'],
                name='fk_research_events_latest_evidence',
                ondelete='SET NULL',
            ),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('event_key', name='uq_research_events_event_key'),
        )

    re_indexes = {idx['name'] for idx in sa.inspect(bind).get_indexes('research_events')}
    if 'ix_research_events_occurred' not in re_indexes:
        op.create_index('ix_research_events_occurred', 'research_events', ['occurred_at', 'id'], unique=False)
    if 'ix_research_events_scheduled' not in re_indexes:
        op.create_index('ix_research_events_scheduled', 'research_events', ['scheduled_at', 'id'], unique=False)
    if 'ix_research_events_subject' not in re_indexes:
        op.create_index('ix_research_events_subject', 'research_events', ['subject_key', 'status'], unique=False)
    if 'ix_research_events_status_quality' not in re_indexes:
        op.create_index('ix_research_events_status_quality', 'research_events', ['status', 'quality_status'], unique=False)

    # 3. Public event-to-evidence links (research_event_evidences)
    if 'research_event_evidences' not in existing_tables:
        op.create_table(
            'research_event_evidences',
            sa.Column('id', sa.String(length=36), nullable=False),
            sa.Column('event_id', sa.String(length=36), nullable=False),
            sa.Column('news_item_id', sa.String(length=36), nullable=False),
            sa.Column('relation_type', sa.String(length=24), nullable=False),
            sa.Column('is_primary', sa.Boolean(), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint(
                "relation_type IN ('primary', 'corroborating', 'amendment', 'retraction', 'schedule_source')",
                name='ck_event_evidence_relation_type',
            ),
            sa.ForeignKeyConstraint(
                ['event_id'],
                ['research_events.id'],
                name='fk_event_evidence_event',
                ondelete='CASCADE',
            ),
            sa.ForeignKeyConstraint(
                ['news_item_id'],
                ['news_items.id'],
                name='fk_event_evidence_item',
                ondelete='CASCADE',
            ),
            sa.PrimaryKeyConstraint('id'),
        )

    ee_indexes = {idx['name'] for idx in sa.inspect(bind).get_indexes('research_event_evidences')}
    if 'uq_event_evidence_pair' not in ee_indexes:
        op.create_index(
            'uq_event_evidence_pair',
            'research_event_evidences',
            ['event_id', 'news_item_id'],
            unique=True,
        )
    if 'ix_event_evidence_event' not in ee_indexes:
        op.create_index('ix_event_evidence_event', 'research_event_evidences', ['event_id', 'created_at'], unique=False)
    if 'ix_event_evidence_item' not in ee_indexes:
        op.create_index('ix_event_evidence_item', 'research_event_evidences', ['news_item_id'], unique=False)

    # 4. Private owner-scoped profile-to-event matches (profile_event_matches)
    if 'profile_event_matches' not in existing_tables:
        op.create_table(
            'profile_event_matches',
            sa.Column('id', sa.String(length=36), nullable=False),
            sa.Column('owner_id', sa.String(length=36), nullable=False),
            sa.Column('profile_id', sa.String(length=36), nullable=False),
            sa.Column('event_id', sa.String(length=36), nullable=False),
            sa.Column('match_path', sa.String(length=32), nullable=False),
            sa.Column('match_reason', sa.String(length=200), nullable=False),
            sa.Column('relevance_score', sa.Integer(), nullable=False),
            sa.Column('binding_version', sa.Integer(), nullable=False),
            sa.Column('matched_asset_key', sa.String(length=160), nullable=True),
            sa.Column('holding_snapshot', sa.JSON(), nullable=False),
            sa.Column('computed_at', sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint(
                "match_path IN ('direct_asset_key', 'external_id', 'canonical_code', 'tag_match')",
                name='ck_profile_event_matches_path',
            ),
            sa.CheckConstraint(
                'relevance_score >= 0 AND relevance_score <= 1000',
                name='ck_profile_event_matches_score',
            ),
            sa.CheckConstraint('binding_version >= 1', name='ck_profile_event_matches_binding_ver'),
            sa.ForeignKeyConstraint(
                ['owner_id', 'profile_id'],
                ['research_profiles.owner_id', 'research_profiles.id'],
                name='fk_profile_event_matches_owner_profile',
                ondelete='CASCADE',
            ),
            sa.ForeignKeyConstraint(
                ['event_id'],
                ['research_events.id'],
                name='fk_profile_event_matches_event',
                ondelete='CASCADE',
            ),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint(
                'owner_id',
                'profile_id',
                'event_id',
                name='uq_profile_event_matches_owner_prof_ev',
            ),
        )

    pm_indexes = {idx['name'] for idx in sa.inspect(bind).get_indexes('profile_event_matches')}
    if 'ix_profile_event_matches_owner_id' not in pm_indexes:
        op.create_index('ix_profile_event_matches_owner_id', 'profile_event_matches', ['owner_id'], unique=False)
    if 'ix_profile_event_matches_owner_ev' not in pm_indexes:
        op.create_index('ix_profile_event_matches_owner_ev', 'profile_event_matches', ['owner_id', 'event_id'], unique=False)
    if 'ix_profile_event_matches_owner_prof' not in pm_indexes:
        op.create_index('ix_profile_event_matches_owner_prof', 'profile_event_matches', ['owner_id', 'profile_id'], unique=False)

    # 5. Private owner-scoped profile refresh watermarks (profile_refresh_states)
    if 'profile_refresh_states' not in existing_tables:
        op.create_table(
            'profile_refresh_states',
            sa.Column('id', sa.String(length=36), nullable=False),
            sa.Column('owner_id', sa.String(length=36), nullable=False),
            sa.Column('profile_id', sa.String(length=36), nullable=False),
            sa.Column('source', sa.String(length=48), nullable=False),
            sa.Column('status', sa.String(length=24), nullable=False),
            sa.Column('last_success_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('last_attempt_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('coverage_from', sa.DateTime(timezone=True), nullable=True),
            sa.Column('coverage_to', sa.DateTime(timezone=True), nullable=True),
            sa.Column('failure_reason', sa.String(length=300), nullable=True),
            sa.Column('watermark_payload', sa.JSON(), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint(
                "status IN ('ok_no_new', 'ok_with_events', 'never_refreshed', 'failed', 'stale')",
                name='ck_profile_refresh_states_status',
            ),
            sa.ForeignKeyConstraint(
                ['owner_id', 'profile_id'],
                ['research_profiles.owner_id', 'research_profiles.id'],
                name='fk_profile_refresh_states_owner_profile',
                ondelete='CASCADE',
            ),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint(
                'owner_id',
                'profile_id',
                'source',
                name='uq_profile_refresh_states_owner_prof_src',
            ),
        )

    pr_indexes = {idx['name'] for idx in sa.inspect(bind).get_indexes('profile_refresh_states')}
    if 'ix_profile_refresh_states_owner_id' not in pr_indexes:
        op.create_index('ix_profile_refresh_states_owner_id', 'profile_refresh_states', ['owner_id'], unique=False)
    if 'ix_profile_refresh_states_owner_prof' not in pr_indexes:
        op.create_index('ix_profile_refresh_states_owner_prof', 'profile_refresh_states', ['owner_id', 'profile_id'], unique=False)


def downgrade():
    raise RuntimeError('请使用升级前备份恢复；降级不会自动删除消息证据与事件记录。')
