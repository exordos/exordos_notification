# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

from restalchemy.storage.sql import migrations


class MigrationStep(migrations.AbstractMigrationStep):
    def __init__(self):
        self._depends = ["0003-Remove-legacy-mobile-push-rows-a01606.py"]

    @property
    def migration_id(self):
        return "7d81e58c-0257-4b13-bb55-623f02f581a0"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            CREATE OR REPLACE VIEW unprocessed_events AS
            SELECT e.uuid, e.uuid AS event, e.next_retry_at, e.last_retry_at
              FROM events e
             WHERE e.status <> 'ACTIVE'
               AND NOT EXISTS (SELECT FROM rendered_events r WHERE r.event_id = e.uuid)
        """)
        # A success cannot hide another pending or failed delivery. Pick one
        # representative deterministically so the parent converges on every pass.
        session.execute("""
            CREATE OR REPLACE VIEW incorrect_statuses AS
            SELECT e.uuid, e.uuid AS event, e.status AS user_status,
                   e.status_description AS user_status_description,
                   r.status AS system_status, r.status_description AS system_status_description,
                   r.errors AS system_errors, e.errors AS user_errors
              FROM events e
              JOIN (
                  SELECT DISTINCT ON (event_id) event_id, status, status_description, errors
                    FROM rendered_events
                   ORDER BY event_id, (status = 'ERROR') DESC, (status = 'ACTIVE'), uuid
              ) r ON r.event_id = e.uuid
             WHERE (e.status, e.status_description, e.errors)
                   IS DISTINCT FROM (r.status, r.status_description, r.errors)
        """)

    def downgrade(self, session):
        session.execute("""
            CREATE OR REPLACE VIEW unprocessed_events AS
            SELECT e.uuid, e.uuid AS event, e.next_retry_at, e.last_retry_at
              FROM events e LEFT JOIN rendered_events r ON r.event_id = e.uuid
             WHERE r.uuid IS NULL
        """)
        session.execute("""
            CREATE OR REPLACE VIEW incorrect_statuses AS
            SELECT e.uuid, e.uuid AS event, e.status AS user_status,
                   e.status_description AS user_status_description,
                   r.status AS system_status, r.status_description AS system_status_description,
                   r.errors AS system_errors, e.errors AS user_errors
              FROM events e JOIN rendered_events r ON r.event_id = e.uuid
             WHERE e.status != r.status OR e.status_description != r.status_description
                OR e.errors != r.errors
        """)


migration_step = MigrationStep()
