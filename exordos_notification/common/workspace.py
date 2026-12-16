# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import base64
import contextlib
import functools
import hashlib
import ipaddress
import json
import os
import pathlib
import signal
import socket
import ssl
import typing
from urllib import parse
import uuid

from cryptography import exceptions
from cryptography.hazmat.primitives.ciphers import aead
import urllib3

from exordos_notification.common import transports


if typing.TYPE_CHECKING:
    from exordos_notification.dm import models


KEY_FILE = pathlib.Path("/etc/exordos_notification/provider.key")
API = "/api/workspace/v1/messenger"
MAX_CONTENT = 40_000
DELIVERY_TIMEOUT = 30


@functools.lru_cache(maxsize=1)
def cipher(path: pathlib.Path) -> aead.AESGCM:
    key = path.read_bytes().strip()
    if len(key) < 32:
        raise ValueError("Invalid provider encryption key")
    return aead.AESGCM(hashlib.sha256(key).digest())


def seal(token: str, destination: bytes) -> str:
    nonce = os.urandom(12)
    encrypted = cipher(KEY_FILE).encrypt(nonce, token.encode(), destination)
    return base64.urlsafe_b64encode(nonce + encrypted).decode()


def unseal(value: str, destination: bytes) -> str:
    try:
        raw = base64.urlsafe_b64decode(value)
        return cipher(KEY_FILE).decrypt(raw[:12], raw[12:], destination).decode()
    except (exceptions.InvalidTag, OSError, ValueError):
        raise transports.DeliveryError("workspace_credentials") from None


def origin(endpoint: str) -> parse.SplitResult:
    url = parse.urlsplit(endpoint)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or url.port == 0
        or "\\" in endpoint
        or any(c.isspace() for c in endpoint)
    ):
        raise ValueError("Invalid Workspace origin")
    return url


def connection(url: parse.SplitResult) -> urllib3.HTTPSConnectionPool:
    # Connect to the checked address, keeping the original name for TLS and Host.
    port = url.port or 443
    addresses = socket.getaddrinfo(url.hostname, port, type=socket.SOCK_STREAM)
    for _, _, _, _, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if ip.is_global and not ip.is_multicast and not ip.is_reserved:
            return urllib3.HTTPSConnectionPool(
                str(ip),
                port=port,
                server_hostname=url.hostname,
                assert_hostname=url.hostname,
                ssl_context=ssl.create_default_context(),
                timeout=urllib3.Timeout(connect=5, read=10),
                retries=False,
            )
    raise transports.DeliveryError("workspace_address", permanent=True)


def request(
    pool: urllib3.HTTPSConnectionPool,
    headers: dict[str, str],
    path: str,
    body: dict | None = None,
) -> dict:
    with pool.request(
        "GET" if body is None else "POST",
        API + path,
        headers=headers,
        json=body,
        redirect=False,
        retries=False,
        preload_content=False,
    ) as response:
        if not 200 <= response.status < 300:
            temporary = response.status in (401, 408, 429) or response.status >= 500
            raise transports.DeliveryError(
                f"workspace_http_{response.status}",
                permanent=not temporary,
                retry_after=transports.retry_after_seconds(response)
                if temporary
                else None,
            )
        return json.loads(response.read(1024 * 1024, decode_content=False))


@contextlib.contextmanager
def delivery_deadline() -> typing.Iterator[None]:
    # The dedicated synchronous sender runs on the main thread. Socket read
    # timeouts alone reset after every chunk and do not bound a whole delivery.
    def expired(signum: int, frame: typing.Any) -> typing.NoReturn:
        raise transports.DeliveryError("workspace_timeout")

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, DELIVERY_TIMEOUT)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def send(
    protocol: "models.WorkspaceProtocol",
    content: "models.RenderedWorkspaceMessageContent",
) -> None:
    url = origin(protocol.endpoint)
    headers = {
        "Host": url.netloc,
        "Authorization": "Bearer "
        + unseal(protocol.access_token.removeprefix("sealed:"), protocol.destination),
        "Accept-Encoding": "identity",
    }
    try:
        with delivery_deadline(), connection(url) as pool:
            topic = request(pool, headers, f"/stream_topics/{protocol.topic_uuid}")
            stream_uuid = uuid.UUID(topic["stream_uuid"])
            stream = request(pool, headers, f"/streams/{stream_uuid}")
            if (
                topic["uuid"] != str(protocol.topic_uuid)
                or topic["project_id"] != str(protocol.project_id)
                or stream["uuid"] != str(stream_uuid)
                or stream["project_id"] != str(protocol.project_id)
                or stream["encryption"]
            ):
                raise transports.DeliveryError("workspace_destination", permanent=True)
            data = {
                "uuid": str(content.message_uuid),
                "stream_uuid": str(stream_uuid),
                "topic_uuid": str(protocol.topic_uuid),
                "payload": {"kind": "markdown", "content": content.content},
            }
            placement = uuid.uuid5(protocol.topic_uuid, str(content.message_uuid))
            try:
                result = request(pool, headers, "/messages/", data)
                row = result.get("message", result)
                message_id = uuid.UUID(row["uuid"])
            except transports.DeliveryError as error:
                if error.code != "workspace_http_409":
                    raise
                # Workspace identifies a placement by the topic and client UUID.
                message_id = placement
            if message_id not in (content.message_uuid, placement):
                raise transports.DeliveryError(
                    "workspace_message_mismatch", permanent=True
                )
            saved = request(pool, headers, f"/messages/{message_id}")
            if (
                saved["uuid"] != str(message_id)
                or saved["project_id"] != str(protocol.project_id)
                or saved["stream_uuid"] != str(stream_uuid)
                or saved["topic_uuid"] != str(protocol.topic_uuid)
                or saved["payload"]["kind"] != "markdown"
                or saved["payload"]["content"] != content.content
            ):
                raise transports.DeliveryError(
                    "workspace_message_mismatch", permanent=True
                )
    except (OSError, urllib3.exceptions.HTTPError):
        raise transports.DeliveryError("workspace_unavailable") from None
    except (KeyError, ValueError, TypeError, AttributeError):
        raise transports.DeliveryError("workspace_invalid_response") from None
