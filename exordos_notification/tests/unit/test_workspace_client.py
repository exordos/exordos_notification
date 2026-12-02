# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import json
import uuid

import pytest

from exordos_notification.clients import workspace
from exordos_notification.common import transports


def test_workspace_client_requires_project_id(monkeypatch, tmp_path):
    provider_uuid = uuid.uuid4()
    global_credentials = tmp_path / "global"
    global_credentials.mkdir()
    (global_credentials / f"{provider_uuid}.json").write_text(
        json.dumps(
            {
                "endpoint": "https://workspace.example.test",
                "access_token": "synthetic-token",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(workspace, "CREDENTIALS_DIR", tmp_path)

    with pytest.raises(
        transports.DeliveryError, match="^workspace_project_id_required$"
    ) as error:
        workspace.WorkspaceClient(None, provider_uuid)

    assert error.value.permanent
