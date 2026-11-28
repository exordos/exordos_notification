# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import json
import pathlib
from urllib import parse
import uuid

import requests

from exordos_notification.common import transports


CREDENTIALS_DIR = pathlib.Path("/etc/exordos_notification/workspace")
MESSENGER_PATH = "/api/workspace/v1/messenger"


class WorkspaceClient:
    def __init__(self, project_id: uuid.UUID, provider_uuid: uuid.UUID):
        if not isinstance(project_id, uuid.UUID):
            raise transports.DeliveryError(
                "workspace_project_id_required", permanent=True
            )

        # Keep the destination and its secret together in operator-managed files.
        # Provider and template API fields cannot change either of them.
        path = CREDENTIALS_DIR / str(project_id) / f"{provider_uuid}.json"
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            endpoint = parse.urlsplit(config["endpoint"])
            token = config["access_token"]
            if (
                endpoint.scheme != "https"
                or not endpoint.hostname
                or endpoint.username is not None
                or endpoint.path not in {"", "/"}
                or endpoint.query
                or endpoint.fragment
                or not isinstance(token, str)
                or not token
                or any(character.isspace() for character in token)
            ):
                raise ValueError("Invalid Workspace connection")
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            raise transports.DeliveryError("workspace_configuration_error") from None
        self._endpoint = endpoint.geturl().rstrip("/") + MESSENGER_PATH
        self._headers = {"Authorization": f"Bearer {token}"}

    def _request(self, method: str, path: str, **kwargs: object) -> object:
        try:
            response = requests.request(
                method,
                self._endpoint + path,
                headers=self._headers,
                timeout=10,
                allow_redirects=False,
                **kwargs,
            )
        except requests.RequestException:
            raise transports.DeliveryError("workspace_transport_error") from None

        status = response.status_code
        if status not in {200, 201}:
            retry = status in {401, 408, 429} or 500 <= status < 600
            raise transports.DeliveryError(
                f"workspace_http_{status}",
                permanent=not retry,
                retry_after=transports.retry_after_seconds(response) if retry else None,
            )
        try:
            return response.json()
        except ValueError:
            raise transports.DeliveryError("workspace_invalid_response") from None

    def _stream_for_recipient(self, topic: str, recipient: str) -> str:
        target = self._request("GET", f"/stream_topics/{topic}")
        if not isinstance(target, dict) or target.get("uuid") != topic:
            raise transports.DeliveryError("workspace_invalid_response")
        try:
            stream = str(uuid.UUID(target["stream_uuid"]))
            project = str(uuid.UUID(target["project_id"]))
        except (AttributeError, KeyError, TypeError, ValueError):
            raise transports.DeliveryError("workspace_invalid_response") from None

        # The provider authenticates the request. Confirm the recipient's
        # membership separately so it cannot route their event into another chat.
        bindings = self._request(
            "GET",
            "/stream_bindings/",
            params={"stream_uuid": stream, "user_uuid": recipient},
        )
        if not isinstance(bindings, list):
            raise transports.DeliveryError("workspace_invalid_response")
        if not any(
            isinstance(binding, dict)
            and binding.get("project_id") == project
            and binding.get("stream_uuid") == stream
            and binding.get("user_uuid") == recipient
            for binding in bindings
        ):
            raise transports.DeliveryError(
                "workspace_recipient_not_in_stream", permanent=True
            )
        return stream

    def send_message(
        self,
        message_uuid: uuid.UUID,
        topic_uuid: uuid.UUID,
        user_uuid: uuid.UUID,
        content: str,
    ) -> None:
        topic = str(topic_uuid)
        stream = self._stream_for_recipient(topic, str(user_uuid))
        result = self._request(
            "POST",
            "/messages/",
            json={
                "uuid": str(message_uuid),
                "stream_uuid": stream,
                "topic_uuid": topic,
                "payload": {"kind": "markdown", "content": content},
            },
        )
        if (
            not isinstance(result, dict)
            or result.get("stream_uuid") != stream
            or result.get("topic_uuid") != topic
        ):
            raise transports.DeliveryError("workspace_invalid_response")
        try:
            uuid.UUID(result["uuid"])
        except (AttributeError, KeyError, TypeError, ValueError):
            raise transports.DeliveryError("workspace_invalid_response") from None
