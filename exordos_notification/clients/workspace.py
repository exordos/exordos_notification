# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import base64
from collections import abc
import hashlib
import ipaddress
import json
import re
import socket
from urllib import parse
import uuid

from cryptography import fernet
import httpcore
from oslo_config import cfg

from exordos_notification.common import transports


MESSENGER_PATH = "/api/workspace/v1/messenger"
MAX_RESPONSE_BYTES = 1024 * 1024
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9._~+/-]+=*")
CONF = cfg.CONF
CONF.register_opt(cfg.StrOpt("provider_encryption_key", secret=True), "workspace")


def https_origin(value: str) -> str:
    if not value.isascii() or any(
        ord(char) <= 32 or ord(char) == 127 for char in value
    ):
        raise ValueError("Invalid Workspace URL")
    url = parse.urlsplit(value)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.port not in {None, 443}
        or url.username is not None
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
        or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*[a-z0-9]", url.hostname)
    ):
        raise ValueError("Invalid Workspace URL")
    return f"https://{url.hostname}"


def _credential_cipher() -> fernet.Fernet:
    key = CONF.workspace.provider_encryption_key
    if not key:
        raise transports.DeliveryError("workspace_credentials_unavailable")
    return fernet.Fernet(
        base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest())
    )


def encrypt_token(token: str) -> str:
    return _credential_cipher().encrypt(token.encode("ascii")).decode("ascii")


class PublicWorkspaceNetwork(httpcore.SyncBackend):
    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: abc.Iterable[
            tuple[int, int, int]
            | tuple[int, int, bytes | bytearray]
            | tuple[int, int, None, int]
        ]
        | None = None,
    ) -> httpcore.NetworkStream:
        # Connect to the checked numeric address. TLS still verifies the URL host.
        try:
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            raise httpcore.ConnectError("Workspace DNS lookup failed") from None
        last_error = None
        for address in dict.fromkeys(info[4][0] for info in addresses):
            ip = ipaddress.ip_address(address)
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if (
                not ip.is_global
                or ip.is_multicast
                or ip.is_reserved
                or (
                    isinstance(ip, ipaddress.IPv6Address)
                    and (ip.sixtofour is not None or ip.teredo is not None)
                )
            ):
                continue
            try:
                return super().connect_tcp(
                    str(ip), port, timeout, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
                last_error = error
        if last_error is not None:
            raise last_error
        raise transports.DeliveryError("workspace_endpoint_not_public", permanent=True)


class WorkspaceClient:
    def __init__(
        self, endpoint: str, project_id: uuid.UUID, encrypted_access_token: str
    ):
        try:
            self._endpoint = https_origin(endpoint) + MESSENGER_PATH
            token = _credential_cipher().decrypt(encrypted_access_token.encode("ascii"))
        except (ValueError, fernet.InvalidToken):
            raise transports.DeliveryError(
                "workspace_credentials_unavailable"
            ) from None
        self._project = project_id
        self._headers = {"Authorization": f"Bearer {token.decode('ascii')}"}

    def _request(self, method: str, path: str, payload: dict | None = None) -> object:
        headers = self._headers
        body = None
        if payload is not None:
            headers = {**headers, "Content-Type": "application/json"}
            body = json.dumps(payload).encode()
        try:
            with (
                httpcore.ConnectionPool(
                    network_backend=PublicWorkspaceNetwork()
                ) as pool,
                pool.stream(
                    method,
                    self._endpoint + path,
                    headers=list(headers.items()),
                    content=body,
                    extensions={
                        "timeout": dict.fromkeys(("connect", "read", "write"), 10)
                    },
                ) as response,
            ):
                status = response.status
                if status not in {200, 201}:
                    retry = status in {401, 408, 429} or 500 <= status < 600
                    retry_after = next(
                        (
                            value
                            for name, value in response.headers
                            if name.lower() == b"retry-after"
                        ),
                        b"",
                    )
                    raise transports.DeliveryError(
                        f"workspace_http_{status}",
                        permanent=not retry,
                        retry_after=transports.parse_retry_after(
                            retry_after.decode("latin1")
                        )
                        if retry
                        else None,
                    )
                data = bytearray()
                for chunk in response.iter_stream():
                    data.extend(chunk)
                    if len(data) > MAX_RESPONSE_BYTES:
                        raise transports.DeliveryError("workspace_invalid_response")
            return json.loads(data)
        except ValueError:
            raise transports.DeliveryError("workspace_invalid_response") from None
        except (
            httpcore.NetworkError,
            httpcore.TimeoutException,
            httpcore.ProtocolError,
        ):
            raise transports.DeliveryError("workspace_transport_error") from None

    def send_message(
        self, message_uuid: uuid.UUID, topic_uuid: uuid.UUID, content: str
    ) -> None:
        topic = str(topic_uuid)
        target = self._request("GET", f"/stream_topics/{topic}")
        if not isinstance(target, dict) or target.get("uuid") != topic:
            raise transports.DeliveryError("workspace_invalid_response")
        try:
            stream = str(uuid.UUID(target["stream_uuid"]))
            project = uuid.UUID(target["project_id"])
        except (AttributeError, KeyError, TypeError, ValueError):
            raise transports.DeliveryError("workspace_invalid_response") from None
        if project != self._project:
            raise transports.DeliveryError(
                "workspace_topic_project_mismatch", permanent=True
            )

        try:
            result = self._request(
                "POST",
                "/messages/",
                {
                    "uuid": str(message_uuid),
                    "stream_uuid": stream,
                    "topic_uuid": topic,
                    "payload": {"kind": "markdown", "content": content},
                },
            )
        except transports.DeliveryError as error:
            if error.code != "workspace_http_409":
                raise
            self._confirm_message(str(message_uuid), stream, topic, content)
            return
        if isinstance(result, dict):
            result = result.get("message", result)
        if (
            not isinstance(result, dict)
            or result.get("stream_uuid") != stream
            or result.get("topic_uuid") != topic
            or result.get("project_id", str(self._project)) != str(self._project)
        ):
            raise transports.DeliveryError("workspace_invalid_response")
        try:
            # Workspace can assign the canonical message UUID itself.
            delivered_uuid = str(uuid.UUID(result["uuid"]))
        except (AttributeError, KeyError, TypeError, ValueError):
            raise transports.DeliveryError("workspace_invalid_response") from None
        if delivered_uuid != str(message_uuid):
            self._confirm_message(delivered_uuid, stream, topic, content)

    def _confirm_message(
        self, message: str, stream: str, topic: str, content: str
    ) -> None:
        existing = self._request("GET", f"/messages/{message}")
        if (
            not isinstance(existing, dict)
            or existing.get("uuid") != message
            or existing.get("stream_uuid") != stream
            or existing.get("topic_uuid") != topic
            or existing.get("project_id", str(self._project)) != str(self._project)
            or not isinstance(existing.get("payload"), dict)
            or existing["payload"].get("content") != content
        ):
            raise transports.DeliveryError("workspace_invalid_response")
