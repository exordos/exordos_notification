# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import datetime
import json
from unittest import mock
import uuid

import pytest
import requests
from restalchemy.dm import filters

from exordos_notification.clients import workspace
from exordos_notification.dm import models
from exordos_notification.services.builders import agents as builder
from exordos_notification.services.providers import agents as provider


@pytest.mark.parametrize(
    "outcome",
    [
        "retry",
        "forbidden",
        "wrong_topic",
        "not_a_member",
        "no_binding",
        "dummy_binding",
    ],
)
def test_workspace_event_delivery(http_server, monkeypatch, tmp_path, outcome):
    base, driver = http_server
    project = uuid.uuid4()
    event_type = models.EventType(project_id=project)
    event_type.insert()
    destination = models.Provider(
        project_id=project,
        name="Workspace",
        protocol=models.Provider.properties.properties["protocol"]
        .get_property_type()
        .from_simple_type({"kind": "workspace"}),
    )
    destination.insert()
    template = models.Template(
        project_id=project,
        name="Workspace notification",
        params={},
        event_type=event_type,
        provider=destination,
        content=models.Template.properties.properties["content"]
        .get_property_type()
        .from_simple_type(
            {"kind": "workspace_message", "content": "**{{ message }}**"}
        ),
        is_default=True,
    )
    template.insert()

    monkeypatch.setattr(workspace, "CREDENTIALS_DIR", tmp_path)
    credentials = tmp_path / str(project) / f"{destination.uuid}.json"
    credentials.parent.mkdir()
    origin = "https://workspace.example.test"
    first_token = "synthetic-first"
    second_token = "synthetic-renewed"
    credentials.write_text(
        json.dumps({"endpoint": origin, "access_token": first_token}), encoding="utf-8"
    )

    stream_id, topic_id, recipient_id = [str(uuid.uuid4()) for _ in range(3)]
    event_type_ref = f"/v1/event_types/{event_type.uuid}"
    binding_headers = driver.headers(project_uuid=project, user_uuid=recipient_id)
    binding_url = f"{base}/v1/bindings/"
    binding_params = {
        "event_type": event_type_ref,
        "template": f"/v1/templates/{template.uuid}",
    }
    if outcome != "no_binding":
        expected_params = {"kind": "Dummy"}
        if outcome != "dummy_binding":
            expected_params = {"kind": "workspace", "topic_uuid": topic_id}
            binding_params["params"] = expected_params
        binding = requests.post(
            binding_url,
            json=binding_params,
            headers=binding_headers,
            timeout=5,
        )
        assert binding.status_code == 201, binding.text
        assert binding.json()["params"] == expected_params

    request = requests.Session.request
    messages, lookups = [], []

    def send(session, method, url, **kwargs):
        if not url.startswith(origin):
            return request(session, method, url, **kwargs)
        assert kwargs["allow_redirects"] is False
        response = requests.Response()
        if method.upper() == "GET":
            lookups.append(url)
            response.status_code = 200
            if url == f"{origin}/api/workspace/v1/messenger/stream_topics/{topic_id}":
                result = {
                    "uuid": topic_id,
                    "stream_uuid": stream_id,
                    "project_id": str(project),
                }
            else:
                assert url == f"{origin}/api/workspace/v1/messenger/stream_bindings/"
                assert kwargs["params"] == {
                    "stream_uuid": stream_id,
                    "user_uuid": recipient_id,
                }
                result = (
                    []
                    if outcome == "not_a_member"
                    else [
                        {
                            "project_id": str(project),
                            "stream_uuid": stream_id,
                            "user_uuid": recipient_id,
                        }
                    ]
                )
            response._content = json.dumps(result).encode()
            return response
        assert method.upper() == "POST"
        response.status_code = 201
        assert url == f"{origin}/api/workspace/v1/messenger/messages/"
        payload = kwargs["json"]
        assert (payload["stream_uuid"], payload["topic_uuid"]) == (stream_id, topic_id)
        messages.append((payload, kwargs["headers"]["Authorization"]))
        if outcome == "forbidden":
            response.status_code = 403
            response._content = first_token.encode()
            return response
        if outcome == "retry" and len(messages) == 1:
            # Workspace might have accepted the message before the connection failed.
            raise requests.Timeout(first_token)
        response._content = json.dumps(
            {
                "uuid": str(uuid.uuid4()),
                "stream_uuid": stream_id,
                "topic_uuid": str(uuid.uuid4())
                if outcome == "wrong_topic"
                else topic_id,
            }
        ).encode()
        return response

    monkeypatch.setattr(requests.Session, "request", send)
    event_id = str(uuid.uuid4())
    event_params = {"message": "Проверка"}
    if outcome != "retry":
        event_params.update(stream_uuid=str(uuid.uuid4()), topic_uuid=str(uuid.uuid4()))
    headers = driver.headers(
        [
            f"exordos_notification.event_type_{event_type.uuid}.create",
            f"exordos_notification.event_type_{event_type.uuid}.read",
        ],
        project_uuid=project,
    )
    response = requests.post(
        f"{base}/v1/events/",
        json={
            "uuid": event_id,
            "project_id": str(project),
            "event_type": event_type_ref,
            "exchange": {"kind": "User", "user_uuid": recipient_id},
            "event_params": event_params,
        },
        headers=headers,
        timeout=5,
    )
    assert response.status_code == 201, response.text

    iam = mock.Mock()
    event_builder = builder.EventBuilderAgent(iam_client=iam)
    event_builder._iteration()
    sender = provider.SMTPAgent()
    sender._iteration()
    event_builder._iteration()
    event_url = f"{base}/v1/events/{event_id}"
    result = requests.get(event_url, headers=headers, timeout=5).json()
    if outcome in {"no_binding", "dummy_binding"}:
        assert result["status"] == "ACTIVE"
        assert result["status_description"] == "skipped_no_destination"
        assert not (lookups or messages)
        assert (
            models.UnprocessedEvent.objects.get_one_or_none(
                filters={"uuid": filters.EQ(uuid.UUID(event_id))}
            )
            is None
        )
        return
    expected_error = {
        "forbidden": {"code": "workspace_http_403", "permanent": True},
        "retry": {"code": "workspace_transport_error", "permanent": False},
        "wrong_topic": {"code": "workspace_invalid_response", "permanent": False},
        "not_a_member": {
            "code": "workspace_recipient_not_in_stream",
            "permanent": True,
        },
    }[outcome]
    assert result["status"] == "ERROR"
    assert result["errors"] == [expected_error]
    assert first_token not in json.dumps(result)
    iam.get_user.assert_not_called()
    if outcome == "not_a_member":
        assert len(lookups) == 2
        assert not messages
        return
    if outcome == "wrong_topic":
        assert len(messages) == 1
        return

    rendered = models.RenderedEvent.objects.get_one(
        filters={"event_id": filters.EQ(uuid.UUID(event_id))}
    )
    if outcome == "forbidden":
        assert rendered.next_retry_at > rendered.last_retry_at
        assert len(messages) == 1
        return

    new_params = {"kind": "workspace", "topic_uuid": str(uuid.uuid4())}
    changed = requests.put(
        binding_url + binding.json()["uuid"],
        json={"params": new_params},
        headers=binding_headers,
        timeout=5,
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["params"] == new_params
    credentials.write_text(
        json.dumps({"endpoint": origin, "access_token": second_token}), encoding="utf-8"
    )
    rendered.next_retry_at = datetime.datetime.now(datetime.timezone.utc)
    rendered.update()
    sender._iteration()
    event_builder._iteration()
    result = requests.get(event_url, headers=headers, timeout=5).json()
    assert result["status"] == "ACTIVE"
    assert result["errors"] == []
    first, second = messages
    assert first[0] == second[0]
    message_uuid = uuid.uuid5(uuid.UUID(event_id), f"{template.uuid}:{topic_id}")
    assert first[0] == {
        "uuid": str(message_uuid),
        "stream_uuid": stream_id,
        "topic_uuid": topic_id,
        "payload": {"kind": "markdown", "content": "**Проверка**"},
    }
    assert first[1] == f"Bearer {first_token}"
    assert second[1] == f"Bearer {second_token}"


@pytest.mark.parametrize(
    "params",
    [
        [],
        {},
        {"kind": "workspace"},
        {"kind": "workspace", "topic_uuid": "invalid"},
        {"kind": "email", "address": "user@example.test"},
    ],
)
def test_workspace_binding_rejects_invalid_params(http_server, params):
    base, driver = http_server
    project = uuid.uuid4()
    event_type = models.EventType(project_id=project)
    event_type.insert()
    destination = models.Provider(
        name="Workspace", project_id=project, protocol=models.WorkspaceProtocol()
    )
    destination.insert()
    template = models.Template(
        name="Workspace notification",
        project_id=project,
        event_type=event_type,
        provider=destination,
        params={},
        content=models.WorkspaceMessageContent(),
        is_default=True,
    )
    template.insert()

    body = {
        "event_type": f"/v1/event_types/{event_type.uuid}",
        "template": f"/v1/templates/{template.uuid}",
        "params": params,
    }
    response = requests.post(
        f"{base}/v1/bindings/",
        json=body,
        headers=driver.headers(project_uuid=project),
        timeout=5,
    )
    assert response.status_code == 400, response.text
