# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import socket
from unittest import mock
import uuid

import httpcore
from oslo_config import cfg
import pytest

from exordos_notification.clients import workspace
from exordos_notification.common import transports


@pytest.fixture
def client():
    cfg.CONF.set_override("provider_encryption_key", "test-key", group="workspace")
    try:
        project = uuid.uuid4()
        yield (
            workspace.WorkspaceClient(
                "https://workspace.example.com",
                project,
                workspace.encrypt_token("fixture"),
            ),
            project,
        )
    finally:
        cfg.CONF.clear_override("provider_encryption_key", group="workspace")


def test_workspace_requires_topic_in_configured_project(client, monkeypatch):
    sender, _ = client
    topic, stream = str(uuid.uuid4()), str(uuid.uuid4())
    request = mock.Mock(
        return_value={
            "uuid": topic,
            "stream_uuid": stream,
            "project_id": str(uuid.uuid4()),
        }
    )
    monkeypatch.setattr(sender, "_request", request)
    with pytest.raises(
        transports.DeliveryError, match="workspace_topic_project_mismatch"
    ):
        sender.send_message(uuid.uuid4(), uuid.UUID(topic), "Test")
    request.assert_called_once_with("GET", f"/stream_topics/{topic}")


@pytest.mark.parametrize("persisted_text", ["Test", "Different"])
def test_workspace_reads_back_server_assigned_uuid(client, monkeypatch, persisted_text):
    sender, project = client
    topic, stream, requested, canonical = (uuid.uuid4() for _ in range(4))
    target = {
        "uuid": str(topic),
        "stream_uuid": str(stream),
        "project_id": str(project),
    }
    response = {**target, "uuid": str(canonical), "topic_uuid": str(topic)}
    verified = {**response, "payload": {"kind": "markdown", "content": persisted_text}}
    request = mock.Mock(side_effect=[target, response, verified])
    monkeypatch.setattr(sender, "_request", request)
    if persisted_text == "Test":
        sender.send_message(requested, topic, "Test")
    else:
        with pytest.raises(
            transports.DeliveryError, match="workspace_invalid_response"
        ):
            sender.send_message(requested, topic, "Test")
    assert request.call_args_list[1].args[2]["uuid"] == str(requested)
    request.assert_called_with("GET", f"/messages/{canonical}")


def test_workspace_network_connects_to_validated_numeric_address(monkeypatch):
    resolved = mock.Mock(
        return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
        ]
    )
    monkeypatch.setattr(socket, "getaddrinfo", resolved)
    with mock.patch.object(httpcore.SyncBackend, "connect_tcp") as connect:
        workspace.PublicWorkspaceNetwork().connect_tcp("workspace.example.com", 443)
    connect.assert_called_once_with("8.8.8.8", 443, None, None, None)


def test_workspace_network_does_not_connect_to_local_addresses(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        mock.Mock(
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
            ]
        ),
    )
    with (
        mock.patch.object(httpcore.SyncBackend, "connect_tcp") as connect,
        pytest.raises(transports.DeliveryError, match="workspace_endpoint_not_public"),
    ):
        workspace.PublicWorkspaceNetwork().connect_tcp("workspace.example.com", 443)
    connect.assert_not_called()


def test_workspace_confirms_an_existing_message_after_conflict(client, monkeypatch):
    sender, project = client
    topic, stream, requested = (str(uuid.uuid4()) for _ in range(3))
    target = {"uuid": topic, "stream_uuid": stream, "project_id": str(project)}
    existing = {
        **target,
        "uuid": requested,
        "topic_uuid": topic,
        "payload": {"kind": "markdown", "content": "Test"},
    }
    request = mock.Mock(
        side_effect=[
            target,
            transports.DeliveryError("workspace_http_409", permanent=True),
            existing,
        ]
    )
    monkeypatch.setattr(sender, "_request", request)

    sender.send_message(uuid.UUID(requested), uuid.UUID(topic), "Test")

    request.assert_called_with("GET", f"/messages/{requested}")
