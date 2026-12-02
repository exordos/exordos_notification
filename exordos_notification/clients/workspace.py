# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import json
import pathlib
from urllib import parse
import uuid

import requests

from exordos_notification.common import transports


CREDENTIALS_DIR = pathlib.Path("/etc/exordos_notification/workspace")
MESSAGES_PATH = "/api/workspace/v1/messenger/messages/"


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
        self._endpoint = endpoint.geturl().rstrip("/") + MESSAGES_PATH
        self._headers = {"Authorization": f"Bearer {token}"}

    def send_message(
        self,
        message_uuid: uuid.UUID,
        stream_uuid: uuid.UUID,
        topic_uuid: uuid.UUID,
        content: str,
    ) -> None:
        stream, topic = str(stream_uuid), str(topic_uuid)
        try:
            response = requests.post(
                self._endpoint,
                headers=self._headers,
                json={
                    "uuid": str(message_uuid),
                    "stream_uuid": stream,
                    "topic_uuid": topic,
                    "payload": {"kind": "markdown", "content": content},
                },
                timeout=10,
                allow_redirects=False,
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
            result = response.json()
            uuid.UUID(result["uuid"])
        except (AttributeError, KeyError, TypeError, ValueError):
            raise transports.DeliveryError("workspace_invalid_response") from None
        if result.get("stream_uuid") != stream or result.get("topic_uuid") != topic:
            raise transports.DeliveryError("workspace_invalid_response")
