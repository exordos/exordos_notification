# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

from restalchemy.storage.sql import migrations


class MigrationStep(migrations.AbstractMigrationStep):
    def __init__(self):
        self._depends = ["0003-Remove-legacy-mobile-push-rows-a01606.py"]

    @property
    def migration_id(self):
        return "dcf490db-b9a2-4c7b-8da4-836e728b6e8f"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            ALTER TABLE bindings
            ADD COLUMN params JSONB NOT NULL DEFAULT '{"kind":"Dummy"}'::jsonb
        """)
        session.execute("""
            CREATE OR REPLACE VIEW unprocessed_events AS
            SELECT e.uuid, e.uuid AS event, e.next_retry_at, e.last_retry_at
            FROM events e LEFT JOIN rendered_events re ON re.event_id = e.uuid
            WHERE re.uuid IS NULL AND e.status <> 'ACTIVE'
        """)

    def downgrade(self, session):
        session.execute("""
            CREATE OR REPLACE VIEW unprocessed_events AS
            SELECT e.uuid, e.uuid AS event, e.next_retry_at, e.last_retry_at
            FROM events e LEFT JOIN rendered_events re ON re.event_id = e.uuid
            WHERE re.uuid IS NULL
        """)
        session.execute("ALTER TABLE bindings DROP COLUMN params")


migration_step = MigrationStep()
