# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import io
import json
import pathlib
import signal
import time
from unittest import mock
import uuid

import jinja2
import pytest
from restalchemy.common import exceptions
import urllib3
import yaml

from exordos_notification.common import transports
from exordos_notification.common import workspace
from exordos_notification.dm import models
from exordos_notification.user_api.api import app


@pytest.fixture
def provider(tmp_path, monkeypatch):
    key = tmp_path / "key"
    key.write_bytes(b"test" * 16)
    monkeypatch.setattr(workspace, "KEY_FILE", key)
    return models.WorkspaceProtocol(
        endpoint="https://workspace.example.org",
        project_id=uuid.uuid4(),
        topic_uuid=uuid.uuid4(),
        access_token="synthetic",
    )


def test_workspace_permissions_are_delegable():
    source = (
        pathlib.Path(__file__).parents[3]
        / "exordos/manifests/exordos_notification.yaml.j2"
    )
    resources = yaml.safe_load(
        jinja2.Template(source.read_text()).render(
            version="1.0", images={"exordos_notification": "image"}
        )
    )["resources"]
    permissions = resources["$core.iam.permissions"]
    bindings = resources["$core.iam.permissionbinding"].values()
    expected = {
        f"notification.{resource}.{action}"
        for resource in ("provider", "template")
        for action in ("create", "read", "delete")
    }
    names = {p["name"] for p in permissions.values()}
    assert {name for name in names if name.startswith("notification.")} == expected
    assert not any(name.startswith("exordos_notification.workspace") for name in names)
    for key, permission in permissions.items():
        if permission["name"] in expected:
            assert [
                b["role"]
                for b in bindings
                if b["permission"] == f"$core.iam.permissions.${key}:uuid"
            ] == ["726f6c65-0000-0000-0000-000000000002"]


@pytest.mark.parametrize(
    "ip", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "224.0.0.1"]
)
def test_private_addresses_are_rejected(monkeypatch, ip):
    monkeypatch.setattr(
        workspace.socket,
        "getaddrinfo",
        lambda *a, **kw: [(None, None, None, None, (ip, 443))],
    )
    with pytest.raises(transports.DeliveryError, match="workspace_address"):
        workspace.connection(workspace.origin("https://workspace.example.org"))


def test_public_address_is_pinned_and_tls_checks_the_name(monkeypatch):
    monkeypatch.setattr(
        workspace.socket,
        "getaddrinfo",
        lambda *a, **kw: [(None, None, None, None, ("1.1.1.1", 443))],
    )
    with workspace.connection(
        workspace.origin("https://workspace.example.org")
    ) as pool:
        assert pool.host == "1.1.1.1"
        assert pool.assert_hostname == "workspace.example.org"


@pytest.mark.parametrize(
    ("status", "permanent"), [(302, True), (403, True), (429, False), (503, False)]
)
def test_http_error_is_sanitized_and_does_not_redirect(status, permanent):
    pool = mock.Mock()
    pool.request.return_value = urllib3.HTTPResponse(
        status=status,
        headers={"Retry-After": "17"},
        body=io.BytesIO(b"private"),
        preload_content=False,
    )
    with pytest.raises(transports.DeliveryError) as caught:
        workspace.request(pool, {}, "/messages/", {"value": "test"})
    assert caught.value.permanent is permanent
    assert caught.value.retry_after == (None if permanent else 17)
    assert str(caught.value) == f"workspace_http_{status}"
    assert pool.request.call_args.kwargs["redirect"] is False
    assert pool.request.call_args.kwargs["retries"] is False


def test_wrong_workspace_project_stops_before_post(provider, monkeypatch):
    pool = mock.MagicMock()
    pool.__enter__.return_value = pool
    stream = str(uuid.uuid4())
    pool.request.side_effect = [
        urllib3.HTTPResponse(
            status=200,
            body=io.BytesIO(json.dumps(data).encode()),
            preload_content=False,
        )
        for data in [
            {
                "uuid": str(provider.topic_uuid),
                "stream_uuid": stream,
                "project_id": str(provider.project_id),
            },
            {"uuid": stream, "project_id": str(uuid.uuid4()), "encryption": False},
        ]
    ]
    monkeypatch.setattr(workspace, "connection", lambda url: pool)
    content = models.RenderedWorkspaceMessageContent(
        message_uuid=uuid.uuid4(),
        content="private",
        destination_id=provider.destination_id,
    )
    with pytest.raises(transports.DeliveryError, match="workspace_destination"):
        provider.send(content, {})
    assert [call.args[0] for call in pool.request.call_args_list] == ["GET", "GET"]


def test_retry_keeps_id_and_changing_destination_invalidates_credentials(provider):
    event = mock.Mock(uuid=uuid.uuid4())
    template = mock.Mock(uuid=uuid.uuid4())
    template.provider.protocol = provider
    content = models.WorkspaceMessageContent()
    first = content.render({"message": "alert"}, event=event, template=template)
    second = content.render({"message": "alert"}, event=event, template=template)
    assert first.message_uuid == second.message_uuid
    assert first.content == second.content == "alert"
    assert "synthetic" not in provider.access_token
    provider.topic_uuid = uuid.uuid4()
    with pytest.raises(transports.DeliveryError, match="workspace_credentials"):
        workspace.unseal(
            provider.access_token.removeprefix("sealed:"), provider.destination
        )


def test_user_template_cannot_access_internal_attributes():
    content = models.WorkspaceMessageContent(content="{{ message.__class__ }}")
    with pytest.raises(jinja2.exceptions.SecurityError):
        content.render(
            {"message": "alert"},
            event=mock.Mock(uuid=uuid.uuid4()),
            template=mock.Mock(uuid=uuid.uuid4()),
        )


def test_published_workspace_is_scoped_to_its_project(provider):
    project, another = uuid.uuid4(), uuid.uuid4()
    event_type = models.EventType(project_id=project)
    target = models.Provider(project_id=project, name="Project", protocol=provider)
    template = models.Template(
        project_id=project,
        name="Default",
        provider=target,
        content=models.WorkspaceMessageContent(),
        event_type=event_type,
        params={},
        is_default=True,
    )
    event = models.Event(
        project_id=another, event_type=event_type, event_params={"message": "hidden"}
    )
    with mock.patch.object(models.Template, "objects") as templates:
        templates.get_all.return_value = [template]
        assert event.render(None) == []
    with pytest.raises(exceptions.ValidationErrorException):
        models.Binding(
            project_id=another,
            user=uuid.uuid4(),
            template=template,
            event_type=event_type,
        )


def test_destination_change_cannot_redirect_queued_notification(provider, monkeypatch):
    project = uuid.uuid4()
    event_type = models.EventType(project_id=project)
    target = models.Provider(project_id=project, name="Alerts", protocol=provider)
    template = models.Template(
        project_id=project,
        name="Monitor",
        provider=target,
        content=models.WorkspaceMessageContent(),
        event_type=event_type,
        params={},
    )
    event = models.Event(
        project_id=project, event_type=event_type, event_params={"message": "alert"}
    )
    ready = template.render(event, {})
    target.protocol = models.WorkspaceProtocol(
        endpoint=provider.endpoint,
        project_id=provider.project_id,
        topic_uuid=uuid.uuid4(),
        access_token="replacement",
    )
    connection = mock.Mock(side_effect=AssertionError("Message redirected"))
    monkeypatch.setattr(workspace, "connection", connection)
    with pytest.raises(transports.DeliveryError, match="workspace_destination_changed"):
        target.send(ready.content, {})
    connection.assert_not_called()


@pytest.mark.parametrize("same_message", [True, False])
def test_conflict_requires_matching_placement(provider, monkeypatch, same_message):
    stream = str(uuid.uuid4())
    topic = str(provider.topic_uuid)
    project = str(provider.project_id)
    content = models.RenderedWorkspaceMessageContent(
        message_uuid=uuid.uuid4(),
        content="alert",
        destination_id=provider.destination_id,
    )
    placement = str(uuid.uuid5(provider.topic_uuid, str(content.message_uuid)))
    request = mock.Mock(
        side_effect=[
            {"uuid": topic, "stream_uuid": stream, "project_id": project},
            {"uuid": stream, "project_id": project, "encryption": False},
            transports.DeliveryError("workspace_http_409", permanent=True),
            {
                "uuid": placement,
                "project_id": project,
                "stream_uuid": stream,
                "topic_uuid": topic,
                "payload": {
                    "kind": "markdown",
                    "content": "alert" if same_message else "other",
                },
            },
        ]
    )
    monkeypatch.setattr(workspace, "connection", mock.MagicMock())
    monkeypatch.setattr(workspace, "request", request)
    if same_message:
        provider.send(content, {})
    else:
        with pytest.raises(
            transports.DeliveryError, match="workspace_message_mismatch"
        ):
            provider.send(content, {})
    assert request.call_args.args[2] == f"/messages/{placement}"


def test_api_can_seal_after_worker_loses_access_to_root_key(tmp_path, monkeypatch):
    key = tmp_path / "provider.key"
    key.write_bytes(b"test" * 16)
    monkeypatch.setattr(workspace, "KEY_FILE", key)
    app.build_wsgi_application(mock.Mock())
    # The worker no longer has access to the root-only file after setuid.
    key.unlink()
    protocol = models.WorkspaceProtocol(
        endpoint="https://workspace.example.org",
        project_id=uuid.uuid4(),
        topic_uuid=uuid.uuid4(),
        access_token="synthetic",
    )
    assert "synthetic" not in protocol.access_token


@pytest.mark.parametrize(
    "source",
    [
        "{{ message * 2 }}",
        "{% for n in values %}x{% endfor %}",
        "{{ message.upper() }}",
    ],
)
def test_workspace_only_accepts_interpolation(source):
    with pytest.raises(exceptions.ValidationErrorException):
        models.WorkspaceMessageContent(content=source)


def test_workspace_limits_output_while_streaming():
    template = mock.Mock(uuid=uuid.uuid4())
    template.provider.protocol.destination_id = "0" * 64
    content = models.WorkspaceMessageContent(
        content="{{ info.a }}{{ info.a }}{{ missing }}"
    )
    with pytest.raises(exceptions.ValidationErrorException):
        content.render(
            {"info": {"a": "x" * 21000}},
            event=mock.Mock(uuid=uuid.uuid4()),
            template=template,
        )


def test_slow_delivery_is_interrupted_and_timer_disarmed(provider, monkeypatch):
    def slow(*args):
        time.sleep(0.2)
        return {}

    monkeypatch.setattr(workspace, "DELIVERY_TIMEOUT", 0.02, raising=False)
    monkeypatch.setattr(workspace, "connection", mock.MagicMock())
    monkeypatch.setattr(workspace, "request", slow)
    content = models.RenderedWorkspaceMessageContent(
        message_uuid=uuid.uuid4(),
        content="test",
        destination_id=provider.destination_id,
    )
    handler = signal.getsignal(signal.SIGALRM)
    with pytest.raises(transports.DeliveryError, match="workspace_timeout"):
        provider.send(content, {})
    assert signal.getsignal(signal.SIGALRM) == handler
    assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)


def test_success_response_cannot_substitute_an_unrelated_message(provider, monkeypatch):
    stream = str(uuid.uuid4())
    topic = str(provider.topic_uuid)
    project = str(provider.project_id)
    content = models.RenderedWorkspaceMessageContent(
        message_uuid=uuid.uuid4(),
        content="test",
        destination_id=provider.destination_id,
    )
    other = {
        "uuid": str(uuid.uuid4()),
        "project_id": project,
        "stream_uuid": stream,
        "topic_uuid": topic,
        "payload": {"kind": "markdown", "content": "test"},
    }
    request = mock.Mock(
        side_effect=[
            {"uuid": topic, "stream_uuid": stream, "project_id": project},
            {"uuid": stream, "project_id": project, "encryption": False},
            other,
            other,
        ]
    )
    monkeypatch.setattr(workspace, "connection", mock.MagicMock())
    monkeypatch.setattr(workspace, "request", request)
    with pytest.raises(transports.DeliveryError, match="workspace_message_mismatch"):
        provider.send(content, {})
