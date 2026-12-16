# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

from unittest import mock
import uuid

import pytest
import requests
from restalchemy.dm import filters

from exordos_notification.common import workspace
from exordos_notification.dm import models
from exordos_notification.services.builders import agents


@pytest.fixture
def protocol(monkeypatch, tmp_path):
    key = tmp_path / "provider.key"
    key.write_bytes(b"test" * 16)
    monkeypatch.setattr(workspace, "KEY_FILE", key)
    return {
        "kind": "workspace",
        "endpoint": "https://workspace.example.org",
        "project_id": str(uuid.uuid4()),
        "topic_uuid": str(uuid.uuid4()),
        "access_token": "private-test-value",
    }


def project_headers(driver, project, user):
    return driver.headers(
        [
            f"notification.{resource}.{action}"
            for resource in ("provider", "template")
            for action in ("create", "read", "delete")
        ],
        project_uuid=project,
        user_uuid=user,
    )


def test_project_permissions_are_independent(http_server, protocol):
    base, driver = http_server
    project = uuid.uuid4()

    def grant(*permissions):
        return driver.headers(list(permissions), project_uuid=project)

    providers = base + "/v1/providers/"
    templates = base + "/v1/templates/"
    provider = {"name": "Alerts", "protocol": protocol}
    creator = grant("notification.provider.create")
    reader = grant("notification.provider.read")
    writer = grant("notification.template.create")
    assert (
        requests.post(providers, json=provider, headers=writer, timeout=5).status_code
        == 403
    )
    result = requests.post(providers, json=provider, headers=creator, timeout=5)
    assert result.status_code == 201
    url = providers + result.json()["uuid"]
    assert requests.get(url, headers=creator, timeout=5).status_code == 403
    assert requests.get(url, headers=reader, timeout=5).status_code == 200
    assert requests.delete(url, headers=reader, timeout=5).status_code == 403
    assert (
        requests.put(
            url,
            json={"name": "Changed"},
            headers=grant("notification.provider.*"),
            timeout=5,
        ).status_code
        == 403
    )

    event_type = models.EventType(project_id=project)
    event_type.insert()
    template = {
        "name": "Alert",
        "event_type": f"/v1/event_types/{event_type.uuid}",
        "provider": "/v1/providers/" + result.json()["uuid"],
        "params": {},
        "content": {"kind": "workspace_message"},
    }
    assert (
        requests.post(templates, json=template, headers=creator, timeout=5).status_code
        == 403
    )
    # Resolving the provider reference also requires read access.
    assert (
        requests.post(templates, json=template, headers=writer, timeout=5).status_code
        == 403
    )
    assert (
        requests.post(templates, json=template, headers=reader, timeout=5).status_code
        == 403
    )
    created = requests.post(
        templates,
        json=template,
        headers=grant("notification.provider.read", "notification.template.create"),
        timeout=5,
    )
    assert created.status_code == 201
    item = templates + created.json()["uuid"]
    assert requests.get(item, headers=reader, timeout=5).status_code == 404
    assert (
        requests.get(
            item, headers=grant("notification.template.read"), timeout=5
        ).status_code
        == 200
    )
    assert requests.delete(item, headers=writer, timeout=5).status_code == 403
    assert (
        requests.delete(
            item, headers=grant("notification.template.delete"), timeout=5
        ).status_code
        == 204
    )
    assert (
        requests.delete(
            url, headers=grant("notification.provider.delete"), timeout=5
        ).status_code
        == 204
    )


def test_workspace_project_delivery(http_server, protocol, monkeypatch, database):
    base, driver = http_server
    project, user = uuid.uuid4(), uuid.uuid4()
    token = protocol["access_token"]
    headers = project_headers(driver, project, user)
    member = driver.headers(project_uuid=project)
    outsider = project_headers(driver, uuid.uuid4(), user)
    providers = base + "/v1/providers/"
    templates = base + "/v1/templates/"
    body = {"name": "Alerts", "protocol": protocol}

    def create(data, auth=headers):
        response = requests.post(providers, json=data, headers=auth, timeout=5)
        assert token not in response.text
        return response

    for auth in (
        member,
        driver.headers(["notification.provider.create"], project_scoped=False),
    ):
        assert create(body, auth).status_code == 403
    assert create({**body, "project_id": str(uuid.uuid4())}).status_code == 403
    created = create(body)
    assert created.status_code == 201, created.text
    provider = created.json()
    assert provider["project_id"] == str(project)
    assert provider["protocol"] == {
        k: v for k, v in protocol.items() if k != "access_token"
    }
    url = providers + provider["uuid"]
    assert requests.get(url, headers=headers, timeout=5).json() == provider
    assert requests.get(providers, headers=headers, timeout=5).json() == [provider]
    assert requests.get(url, headers=outsider, timeout=5).status_code == 404
    assert (
        requests.put(url, json={"name": "bad"}, headers=outsider, timeout=5).status_code
        == 403
    )
    assert requests.delete(url, headers=outsider, timeout=5).status_code == 404
    assert (
        requests.put(url, json={"name": "New"}, headers=headers, timeout=5).status_code
        == 403
    )
    event_type = models.EventType(project_id=uuid.uuid4())
    event_type.insert()
    ref = f"/v1/event_types/{event_type.uuid}"
    template = {
        "name": "Alert",
        "event_type": ref,
        "provider": "/v1/providers/" + provider["uuid"],
        "params": {},
        "content": {"kind": "workspace_message", "content": "Alert {{ issue }}"},
    }
    published = requests.post(
        templates, json={**template, "is_default": True}, headers=headers, timeout=5
    )
    assert published.status_code == 403
    result = requests.post(templates, json=template, headers=headers, timeout=5)
    assert result.status_code == 201, result.text
    template_path = "/v1/templates/" + result.json()["uuid"]
    assert (
        requests.get(base + template_path, headers=outsider, timeout=5).status_code
        == 404
    )
    assert result.json() in requests.get(templates, headers=headers, timeout=5).json()
    binding = requests.post(
        base + "/v1/bindings/",
        headers=headers,
        json={"template": template_path, "event_type": ref},
        timeout=5,
    )
    assert binding.status_code == 201, binding.text
    assert "params" not in binding.json()
    service = driver.headers(
        [
            f"exordos_notification.event_type_{event_type.uuid}.create",
            "exordos_notification.event_type.read",
        ],
        project_scoped=False,
    )
    event = requests.post(
        base + "/v1/events/",
        headers=service,
        timeout=5,
        json={
            "event_type": ref,
            "project_id": str(project),
            "exchange": {"kind": "User", "user_uuid": str(user)},
            "event_params": {"issue": "disk full", "topic_uuid": str(uuid.uuid4())},
        },
    )
    assert event.status_code == 201, event.text
    with database.session_manager() as session:
        saved = session.execute(
            "SELECT protocol FROM providers WHERE uuid = %s", (provider["uuid"],)
        ).fetchone()
        assert token not in str(saved)
    event_id = uuid.UUID(event.json()["uuid"])
    pending = models.UnprocessedEvent.objects.get_one(
        filters={"uuid": filters.EQ(event_id)}
    )
    pending.process_event(iam_client=None)
    rendered = models.RenderedEvent.objects.get_one(
        filters={"event_id": filters.EQ(event_id)}
    )
    assert rendered.content.content == "Alert disk full"
    assert rendered.content.message_uuid == uuid.uuid5(event_id, result.json()["uuid"])
    assert rendered.user_context == {}
    stream = str(uuid.uuid4())
    topic = uuid.UUID(protocol["topic_uuid"])
    message = str(rendered.content.message_uuid)
    connection = mock.MagicMock()
    monkeypatch.setattr(workspace, "connection", lambda url: connection)
    responses = mock.Mock(
        side_effect=[
            {
                "uuid": str(topic),
                "stream_uuid": stream,
                "project_id": protocol["project_id"],
            },
            {"uuid": stream, "project_id": protocol["project_id"], "encryption": False},
            {"message": {"uuid": str(uuid.uuid5(topic, message))}},
            {
                "uuid": str(uuid.uuid5(topic, message)),
                "project_id": protocol["project_id"],
                "payload": {"kind": "markdown", "content": "Alert disk full"},
                "stream_uuid": stream,
                "topic_uuid": str(topic),
            },
        ]
    )
    monkeypatch.setattr(workspace, "request", responses)
    rendered.send()
    assert rendered.status == "ACTIVE"
    assert responses.call_count == 4
    _, outgoing, path, payload = responses.call_args_list[2].args
    assert outgoing["Authorization"] == "Bearer " + token
    assert path == "/messages/"
    assert payload == {
        "uuid": message,
        "stream_uuid": stream,
        "topic_uuid": str(topic),
        "payload": {"kind": "markdown", "content": "Alert disk full"},
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "unknown"},
        {"access_token": "sealed:private-test-value"},
        {"topic_uuid": "bad"},
        {"project_id": None},
        {"endpoint": "http://workspace.example.org"},
        {"unexpected": "bad"},
        {"endpoint": "https://user@workspace.example.org"},
    ],
)
def test_invalid_provider_does_not_return_token(http_server, protocol, changes):
    base, driver = http_server
    result = requests.post(
        base + "/v1/providers/",
        headers=project_headers(driver, uuid.uuid4(), uuid.uuid4()),
        json={"name": "Invalid", "protocol": {**protocol, **changes}},
        timeout=5,
    )
    assert result.status_code == 400
    assert protocol["access_token"] not in result.text


def test_service_keeps_its_provider_and_published_template(http_server, protocol):
    base, driver = http_server
    project, user = uuid.uuid4(), uuid.uuid4()
    service = driver.headers(
        [
            "exordos_notification.provider.*",
            "exordos_notification.template.*",
            "exordos_notification.event_type.read",
        ],
        project_scoped=False,
    )
    owner = project_headers(driver, project, user)
    provision = {"project_id": str(project), "name": "Service", "protocol": protocol}
    response = requests.post(
        base + "/v1/providers/", json=provision, headers=service, timeout=5
    )
    assert response.status_code == 201
    updated = requests.put(
        base + "/v1/providers/" + response.json()["uuid"],
        json={"name": "Service update"},
        headers=service,
        timeout=5,
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "Service update"
    event_type = models.EventType(project_id=project)
    event_type.insert()
    template = {
        "project_id": str(project),
        "name": "Published",
        "is_default": True,
        "params": {},
        "event_type": f"/v1/event_types/{event_type.uuid}",
        "provider": "/v1/providers/" + response.json()["uuid"],
        "content": {"kind": "workspace_message"},
    }
    created = requests.post(
        base + "/v1/templates/", json=template, headers=service, timeout=5
    )
    assert created.status_code == 201, created.text
    url = base + "/v1/templates/" + created.json()["uuid"]
    assert requests.get(url, headers=owner, timeout=5).json() == created.json()
    assert (
        requests.put(
            url, headers=owner, json={"name": "Changed"}, timeout=5
        ).status_code
        == 403
    )
    assert requests.delete(url, headers=owner, timeout=5).status_code == 404
    for headers in [owner, driver.headers(project_uuid=uuid.uuid4())]:
        assert (
            created.json()
            in requests.get(base + "/v1/templates/", headers=headers, timeout=5).json()
        )
    smtp = {
        **provision,
        "protocol": {
            "kind": "SimpleSMTP",
            "host": "mail.example.org",
            "port": 25,
            "noreply_email_address": "noreply@example.org",
        },
    }
    assert (
        requests.post(
            base + "/v1/providers/", headers=owner, json=smtp, timeout=5
        ).status_code
        == 403
    )
    legacy = requests.post(
        base + "/v1/providers/", headers=service, json=smtp, timeout=5
    )
    assert legacy.status_code == 201
    assert (
        legacy.json()
        not in requests.get(base + "/v1/providers/", headers=owner, timeout=5).json()
    )
    assert (
        requests.put(
            base + "/v1/providers/" + legacy.json()["uuid"],
            headers=owner,
            json={"protocol": protocol},
            timeout=5,
        ).status_code
        == 403
    )


def test_event_without_a_template_is_not_delivered_later(database):
    event_type = models.EventType(project_id=uuid.uuid4())
    event_type.insert()
    event = models.Event(
        project_id=event_type.project_id, event_type=event_type, event_params={}
    )
    event.insert()
    by_id = {"uuid": filters.EQ(event.uuid)}
    pending = models.UnprocessedEvent.objects.get_one(filters=by_id)
    pending.process_event(iam_client=None)
    assert models.Event.objects.get_one(filters=by_id).status == "ACTIVE"
    assert not models.UnprocessedEvent.objects.get_all(filters=by_id)


def test_partial_failure_does_not_flip_parent_status(database, protocol):
    project = uuid.uuid4()
    event_type = models.EventType(project_id=project)
    event_type.insert()
    event = models.Event(project_id=project, event_type=event_type, event_params={})
    event.insert()
    provider = models.Provider(
        project_id=project,
        name="Alerts",
        protocol=models.Provider.properties.properties["protocol"]
        .get_property_type()
        .from_simple_type(protocol),
    )
    provider.insert()
    for status in ("ERROR", "ACTIVE"):
        models.RenderedEvent(
            event_id=event.uuid,
            provider=provider,
            user_context={},
            status=status,
            content=models.RenderedWorkspaceMessageContent(
                destination_id=provider.protocol.destination_id,
                content="Alert",
                message_uuid=uuid.uuid4(),
            ),
        ).insert()
    builder = agents.EventBuilderAgent(iam_client=None)
    by_id = {"uuid": filters.EQ(event.uuid)}
    for _ in range(3):
        builder._sync_event_statuses()
        assert models.Event.objects.get_one(filters=by_id).status == "ERROR"


def test_delete_skipped_event_returns_no_content(http_server):
    base, driver = http_server
    event_type = models.EventType(project_id=uuid.uuid4())
    event_type.insert()
    event = models.Event(
        project_id=event_type.project_id, event_type=event_type, event_params={}
    )
    event.insert()
    models.UnprocessedEvent.objects.get_one(
        filters={"uuid": filters.EQ(event.uuid)}
    ).process_event(iam_client=None)
    headers = driver.headers(
        [
            f"exordos_notification.event_type_{event_type.uuid}.{action}"
            for action in ("read", "delete")
        ],
        project_scoped=False,
    )
    url = f"{base}/v1/events/{event.uuid}"
    assert requests.delete(url, headers=headers, timeout=5).status_code == 204
    assert requests.get(url, headers=headers, timeout=5).status_code == 404
