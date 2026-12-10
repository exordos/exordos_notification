# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import os
from unittest import mock
import uuid

from oslo_config import cfg
import psycopg
import pytest
import requests

from exordos_notification.clients import workspace
from exordos_notification.common import transports
from exordos_notification.dm import models
from exordos_notification.services.builders import agents as builder
from exordos_notification.services.providers import agents as provider


@pytest.fixture
def encryption_key():
    cfg.CONF.set_override("provider_encryption_key", "test-key", group="workspace")
    try:
        yield
    finally:
        cfg.CONF.clear_override("provider_encryption_key", group="workspace")


def workspace_protocol():
    return {
        "kind": "workspace",
        "endpoint": "https://workspace.example.com",
        "workspace_project_id": str(uuid.uuid4()),
        "topic_uuid": str(uuid.uuid4()),
        "access_token": "fixture-token",
    }


def create_provider(base, headers, protocol, **kwargs):
    return requests.post(
        base + "/v1/providers/",
        headers=headers,
        json={"name": "Workspace", "protocol": protocol, **kwargs},
        timeout=5,
    )


def create_template(base, headers, provider_id, event_type, **kwargs):
    return requests.post(
        base + "/v1/templates/",
        headers=headers,
        timeout=5,
        json={
            "name": "Workspace notification",
            "params": {},
            "event_type": f"/v1/event_types/{event_type.uuid}",
            "provider": f"/v1/providers/{provider_id}",
            "content": {"kind": "workspace_message", "content": "**{{ message }}**"},
            **kwargs,
        },
    )


def test_workspace_project_owner_manages_delivery_settings(http_server, encryption_key):
    base, driver = http_server
    project, another_project = uuid.uuid4(), uuid.uuid4()
    owner_permission = ["exordos_notification.workspace_configuration.manage"]
    owner = driver.headers(owner_permission, project_uuid=project)
    outsider = driver.headers(owner_permission, project_uuid=another_project)
    member = driver.headers(project_uuid=project)
    service = driver.headers(
        [
            "exordos_notification.provider.create",
            "exordos_notification.provider.read",
            "exordos_notification.template.create",
            "exordos_notification.event_type.read",
        ],
        project_scoped=False,
    )
    event_type = models.EventType(project_id=another_project)
    event_type.insert()

    protocol = workspace_protocol()
    denied = create_provider(base, member, protocol)
    assert denied.status_code == 403
    assert (
        create_provider(
            base, owner, protocol, project_id=str(another_project)
        ).status_code
        == 403
    )
    invalid = create_provider(base, owner, {**protocol, "topic_uuid": "invalid"})
    assert invalid.status_code == 400
    assert protocol["access_token"] not in invalid.text
    provider_result = create_provider(base, owner, protocol)
    assert provider_result.status_code == 201, provider_result.text
    created = provider_result.json()
    assert created["project_id"] == str(project)
    assert created["protocol"] == {
        key: value for key, value in protocol.items() if key != "access_token"
    }
    provider_url = f"{base}/v1/providers/{created['uuid']}"
    assert requests.get(provider_url, headers=owner, timeout=5).json() == created
    assert requests.get(provider_url, headers=outsider, timeout=5).status_code == 404
    assert requests.get(base + "/v1/providers/", headers=owner, timeout=5).json() == [
        created
    ]
    db_url = os.environ.get("NOTIFICATION_TEST_DB_URL") or os.environ["DATABASE_URI"]
    with psycopg.connect(db_url) as connection:
        (stored,) = connection.execute(
            "SELECT protocol FROM providers WHERE uuid = %s", (created["uuid"],)
        ).fetchone()
    assert "access_token" not in stored
    assert stored["encrypted_access_token"] != protocol["access_token"]
    assert (
        workspace._credential_cipher()
        .decrypt(stored["encrypted_access_token"].encode())
        .decode()
        == protocol["access_token"]
    )

    service_provider = create_provider(
        base, service, protocol, project_id=str(another_project)
    )
    assert service_provider.status_code == 201, service_provider.text
    published = create_template(
        base,
        service,
        service_provider.json()["uuid"],
        event_type,
        project_id=str(another_project),
        is_default=True,
    )
    assert published.status_code == 201, published.text
    assert (
        create_template(
            base, owner, created["uuid"], event_type, is_default=True
        ).status_code
        == 403
    )
    template_result = create_template(base, owner, created["uuid"], event_type)
    assert template_result.status_code == 201, template_result.text
    template = template_result.json()
    assert template["project_id"] == str(project)
    template_url = f"{base}/v1/templates/{template['uuid']}"
    assert requests.get(template_url, headers=owner, timeout=5).json() == template
    assert requests.get(template_url, headers=outsider, timeout=5).status_code == 404
    listed = requests.get(base + "/v1/templates/", headers=owner, timeout=5).json()
    assert {row["uuid"] for row in listed} >= {
        template["uuid"],
        published.json()["uuid"],
    }
    updated = requests.put(
        template_url, headers=owner, json={"name": "Updated"}, timeout=5
    )
    assert updated.status_code == 200, updated.text
    assert (
        requests.put(
            template_url, headers=outsider, json={"name": "Denied"}, timeout=5
        ).status_code
        == 404
    )
    assert (
        requests.put(
            provider_url, headers=outsider, json={"name": "Denied"}, timeout=5
        ).status_code
        == 404
    )


@pytest.mark.parametrize("outcome", ["retry", "changed_destination", "no_binding"])
def test_workspace_event_delivery(http_server, encryption_key, monkeypatch, outcome):
    base, driver = http_server
    project, recipient = uuid.uuid4(), uuid.uuid4()
    event_type = models.EventType(project_id=project)
    event_type.insert()
    headers = driver.headers(
        ["exordos_notification.workspace_configuration.manage"],
        user_uuid=recipient,
        project_uuid=project,
    )
    protocol = workspace_protocol()
    created = create_provider(base, headers, protocol)
    assert created.status_code == 201, created.text
    provider_id = created.json()["uuid"]
    template = create_template(base, headers, provider_id, event_type)
    assert template.status_code == 201, template.text
    binding_data = {
        "event_type": f"/v1/event_types/{event_type.uuid}",
        "template": f"/v1/templates/{template.json()['uuid']}",
    }
    if outcome != "no_binding":
        binding = requests.post(
            base + "/v1/bindings/", json=binding_data, headers=headers, timeout=5
        )
        assert binding.status_code == 201, binding.text
        assert "params" not in binding.json()

    event_id = str(uuid.uuid4())
    event_headers = driver.headers(
        [
            f"exordos_notification.event_type_{event_type.uuid}.create",
            f"exordos_notification.event_type_{event_type.uuid}.read",
        ],
        project_uuid=project,
    )
    created = requests.post(
        base + "/v1/events/",
        headers=event_headers,
        timeout=5,
        json={
            "uuid": event_id,
            "project_id": str(project),
            "event_type": binding_data["event_type"],
            "exchange": {"kind": "User", "user_uuid": str(recipient)},
            "event_params": {"message": "Test", "topic_uuid": str(uuid.uuid4())},
        },
    )
    assert created.status_code == 201, created.text

    messages = []
    observed_tokens = []
    stream = str(uuid.uuid4())

    def request(client, method, path, payload=None):
        observed_tokens.append(client._headers["Authorization"])
        if method == "GET":
            assert path == f"/stream_topics/{protocol['topic_uuid']}"
            return {
                "uuid": protocol["topic_uuid"],
                "stream_uuid": stream,
                "project_id": protocol["workspace_project_id"],
            }
        assert method == "POST"
        assert path == "/messages/"
        messages.append(payload)
        if len(messages) == 1:
            raise transports.DeliveryError("workspace_transport_error")
        return {
            "uuid": payload["uuid"],
            "stream_uuid": stream,
            "topic_uuid": payload["topic_uuid"],
        }

    monkeypatch.setattr(workspace.WorkspaceClient, "_request", request)
    iam = mock.Mock()
    event_builder, sender = (
        builder.EventBuilderAgent(iam_client=iam),
        provider.SMTPAgent(),
    )
    event_builder._iteration()
    sender._iteration()
    event_builder._iteration()
    event_url = f"{base}/v1/events/{event_id}"
    event = requests.get(event_url, headers=event_headers, timeout=5).json()
    if outcome == "no_binding":
        assert event["status_description"] == "skipped_no_destination"
        assert not messages
        return

    assert event["status"] == "ERROR"
    assert event["errors"] == [
        {"code": "workspace_transport_error", "permanent": False}
    ]
    replacement = {**protocol, "access_token": "rotated-token"}
    if outcome == "changed_destination":
        replacement["topic_uuid"] = str(uuid.uuid4())
    changed = requests.put(
        f"{base}/v1/providers/{provider_id}",
        headers=headers,
        json={"protocol": replacement},
        timeout=5,
    )
    assert changed.status_code == 200, changed.text

    db_url = os.environ.get("NOTIFICATION_TEST_DB_URL") or os.environ["DATABASE_URI"]
    with psycopg.connect(db_url) as connection:
        connection.execute(
            "UPDATE rendered_events SET next_retry_at = (now() AT TIME ZONE 'UTC') "
            "- interval '1 minute' WHERE event_id = %s",
            (event_id,),
        )
    sender._iteration()
    event_builder._iteration()
    event = requests.get(event_url, headers=event_headers, timeout=5).json()
    iam.get_user.assert_not_called()
    if outcome == "changed_destination":
        assert event["errors"] == [
            {"code": "workspace_destination_changed", "permanent": True}
        ]
        assert len(messages) == 1
        return

    assert event["status"] == "ACTIVE", event
    assert messages == [messages[0], messages[0]]
    assert messages[0]["topic_uuid"] == protocol["topic_uuid"]
    assert messages[0]["payload"] == {"kind": "markdown", "content": "**Test**"}
    assert (
        observed_tokens == ["Bearer fixture-token"] * 2 + ["Bearer rotated-token"] * 2
    )
