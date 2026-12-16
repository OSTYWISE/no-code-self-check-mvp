"""External ntfy.sh notification client (Python standard library only)."""

from __future__ import annotations

import json
import re
import socket
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

TOPIC_RE = re.compile(r"^[-_A-Za-z0-9]{1,64}$")
SEQUENCE_RE = re.compile(r"^[-_A-Za-z0-9]{1,64}$")


@dataclass
class IntegrationResult:
    external_id: str
    http_status: int
    response_time: int | None


class IntegrationError(Exception):
    def __init__(self, code: str, message: str, *, http_status: int | None = None, uncertain: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.uncertain = uncertain


def validate_target(base_url: str, topic: str, sequence_id: str) -> tuple[str, str]:
    """Return a safe publish URL; never send credentials or answer text."""
    base = base_url.strip().rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.path not in ("", "/"):
        raise IntegrationError("invalid_configuration", "Некорректный адрес ntfy")
    # Plain HTTP is intended only for a loopback test double, never a public target.
    if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise IntegrationError("invalid_configuration", "Для внешнего ntfy требуется HTTPS")
    if not TOPIC_RE.fullmatch(topic):
        raise IntegrationError("invalid_configuration", "Некорректный ntfy topic")
    if not SEQUENCE_RE.fullmatch(sequence_id):
        raise IntegrationError("invalid_configuration", "Некорректный sequence_id")
    return f"{base}/{topic}", topic


def publish_ntfy(
    *,
    base_url: str,
    topic: str,
    sequence_id: str,
    message: str,
    timeout: float = 5.0,
) -> IntegrationResult:
    """Publish once and return ntfy's verifiable message id.

    A repeated logical message uses the same sequence id. ntfy clients replace the
    visible notification, while the server cache remains append-only; this is not
    presented as server-side exactly-once delivery.
    """
    url, _ = validate_target(base_url, topic, sequence_id)
    if not message.strip() or len(message.encode("utf-8")) > 4096:
        raise IntegrationError("invalid_message", "Пустое или слишком длинное уведомление")
    request = Request(
        url,
        data=message.encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "text/plain; charset=utf-8",
            "Accept": "application/json",
            # ASCII avoids platform-dependent non-Latin-1 HTTP header encoding.
            "X-Title": "Pereskaz: self-check saved",
            "Tags": "white_check_mark,books",
            "X-Sequence-ID": sequence_id,
            "User-Agent": "Pereskaz-HSE-MVP/1.0",
        },
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(65_536)
            status = response.status
    except HTTPError as exc:
        # A non-2xx response is a confirmed rejection, not an unknown delivery.
        raise IntegrationError(
            f"http_{exc.code}", f"ntfy отклонил запрос: HTTP {exc.code}", http_status=exc.code,
        ) from exc
    except (URLError, TimeoutError, socket.timeout, OSError) as exc:
        # The request may have reached the service; the UI must not claim failure.
        raise IntegrationError(
            "network_unconfirmed", "Статус доставки не подтверждён: сеть или таймаут", uncertain=True,
        ) from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
        external_id = str(payload["id"])
        if not external_id:
            raise KeyError("id")
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise IntegrationError(
            "response_unconfirmed", "ntfy ответил без проверяемого id сообщения", http_status=status, uncertain=True,
        ) from exc
    return IntegrationResult(
        external_id=external_id,
        http_status=status,
        response_time=payload.get("time") if isinstance(payload.get("time"), int) else None,
    )
