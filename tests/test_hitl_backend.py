"""Universal HITL contract: both backends, HMAC tamper, locked fields and timeouts."""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Self

import pytest

from tg_proxy import config, hitl
from tg_proxy.exceptions import TgProxyError
from tg_proxy.hitl_backend import (
    ALLOWED_STATUS,
    ApprovalError,
    ApprovalRequest,
    ApprovalResponse,
    ExternalBackend,
    HitlProvider,
    LocalWebBackend,
    LockedFieldError,
    build_request,
    canonical_json,
    provider_from_env,
    rejection_response,
    sign_response,
    validate_edited_payload,
    verify_response,
)
from tg_proxy.models import BotSendPayload

SECRET = "test-signing-secret"
TOKEN = "test-bearer-token"

REQUEST_KEYS = {
    "request_id",
    "service",
    "action",
    "actor",
    "rationale",
    "payload",
    "original_payload",
    "display_context",
    "locked_fields",
    "review_mode",
    "risk_level",
    "expires_at",
    "created_at",
    "callback_url",
}
RESPONSE_KEYS = {
    "request_id",
    "status",
    "payload",
    "comment",
    "edited",
    "reviewer",
    "signature",
    "nonce",
    "timestamp",
}


@pytest.fixture(autouse=True)
def clean_hitl_env(monkeypatch):
    """Keep HITL_* env vars and host .env isolated from the host for every test."""
    for key in (
        "HITL_BACKEND",
        "HITL_URL",
        "HITL_TOKEN",
        "HITL_SIGNING_SECRET",
        "HITL_TIMEOUT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, "load_env", dict)
    monkeypatch.setattr("webbrowser.open", lambda url: None)
    yield


def _signed_response(request: ApprovalRequest, **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "request_id": request.request_id,
        "status": "approved",
        "payload": dict(request.original_payload),
        "comment": "looks good",
        "edited": False,
        "reviewer": "reviewer-1",
    }
    fields.update(overrides)
    response = ApprovalResponse(**fields)
    sign_response(response, SECRET)
    return response.to_dict()


class _FakeHitlCore:
    """Local HTTP stand-in for hitl-core serving POST /approvals and GET polls."""

    def __init__(
        self,
        script: list[Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
        *,
        secret: str = SECRET,
        token: str = TOKEN,
    ) -> None:
        self.script = list(script or [])
        self.secret = secret
        self.token = token
        self.posted: list[dict[str, Any]] = []
        self.auth_headers: list[str | None] = []
        self.get_calls = 0
        core = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                core.auth_headers.append(self.headers.get("Authorization"))
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path != "/approvals":
                    self._json(404, {"error": "not found"})
                    return
                core.posted.append(body)
                self._json(201, {"request_id": body["request_id"], "status": "pending"})

            def do_GET(self) -> None:
                core.auth_headers.append(self.headers.get("Authorization"))
                core.get_calls += 1
                if not self.path.startswith("/approvals/"):
                    self._json(404, {"error": "not found"})
                    return
                if core.script:
                    step = core.script.pop(0)
                    self._json(200, step(core.posted[-1] if core.posted else {}))
                else:
                    self._json(200, {"status": "pending"})

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{int(self.server.server_address[1])}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _make_request(**overrides: Any) -> ApprovalRequest:
    payload = {
        "bot": "@demo_bot",
        "message": "Original message",
        "meta": {"thread": "t1"},
    }
    data: dict[str, Any] = {
        "service": "tg-proxy",
        "action": "bot-send",
        "actor": "agent-1",
        "rationale": "Send outbound bot message",
        "payload": payload,
        "locked_fields": ["bot", "meta.thread"],
        "review_mode": "card",
        "risk_level": "high",
    }
    data.update(overrides)
    return ApprovalRequest(**data)


# ── Contract shape, signing and locked fields ─────────────────────────────────


def test_contract_request_and_response_fields():
    request = _make_request()
    data = request.to_dict()
    assert REQUEST_KEYS <= set(data)
    assert ApprovalRequest.from_dict(data).to_dict() == data
    assert data["original_payload"] == data["payload"]
    assert data["original_payload"] is not data["payload"]
    request.validate()

    response = ApprovalResponse(
        request_id=request.request_id, status="adjusted", payload={"message": "Hi"}
    )
    assert RESPONSE_KEYS == set(response.to_dict())
    assert (
        ApprovalResponse.from_dict(response.to_dict()).to_dict() == response.to_dict()
    )
    assert response.status in ALLOWED_STATUS
    assert canonical_json({"b": 1, "a": 2}) == '{"a":2,"b":1}'
    assert canonical_json(request.to_dict()) == canonical_json(
        ApprovalRequest.from_dict(data).to_dict()
    )


def test_hmac_sign_and_verify_tamper():
    response = ApprovalResponse(
        request_id="req-12345678", status="adjusted", payload={"message": "Edited"}
    )
    sign_response(response, SECRET)
    assert verify_response(response, SECRET)
    assert not verify_response(response, "wrong-secret")

    for field in ("comment", "status", "payload", "reviewer", "nonce"):
        original = getattr(response, field)
        setattr(response, field, "tampered")
        assert not verify_response(response, SECRET), field
        setattr(response, field, original)
    assert verify_response(response, SECRET)


def test_locked_fields_top_level_and_dotted():
    original = {"bot": "@demo_bot", "meta": {"thread": "t1"}, "message": "hi"}
    validate_edited_payload(
        original, {**original, "message": "edited"}, ["bot", "meta.thread"]
    )
    with pytest.raises(LockedFieldError, match="locked field modified: bot"):
        validate_edited_payload(original, {**original, "bot": "@other_bot"}, ["bot"])
    with pytest.raises(LockedFieldError, match="meta.thread"):
        validate_edited_payload(
            original, {"bot": "@demo_bot", "meta": {"thread": "t2"}}, ["meta.thread"]
        )


def test_hitl_config_defaults_and_env(monkeypatch):
    cfg = config.hitl_config()
    assert cfg.backend == "local-web"
    assert cfg.timeout == 300.0
    assert isinstance(provider_from_env(), LocalWebBackend)

    monkeypatch.setenv("HITL_BACKEND", "external")
    monkeypatch.setenv("HITL_URL", "http://approval.example")
    monkeypatch.setenv("HITL_TOKEN", TOKEN)
    monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("HITL_TIMEOUT", "12.5")
    cfg = config.hitl_config()
    assert cfg == config.HitlConfig(
        backend="external",
        url="http://approval.example",
        token=TOKEN,
        signing_secret=SECRET,
        timeout=12.5,
    )
    assert isinstance(provider_from_env(), ExternalBackend)

    monkeypatch.setenv("HITL_BACKEND", "bogus")
    with pytest.raises(TgProxyError, match="Unknown HITL_BACKEND"):
        config.hitl_config()


def test_build_request_display_context_and_expiry():
    request = build_request(
        "bot-send",
        {"bot": "@demo_bot", "message": "Hi"},
        locked_fields=("bot",),
        actor="agent-1",
        rationale="Approve send",
        display_context={"rationale": "Approve send", "extra": "value"},
        timeout=30,
    )
    assert request.service == "tg-proxy"
    assert request.action == "bot-send"
    assert request.display_context == {
        "func_name": "bot-send",
        "rationale": "Approve send",
        "extra": "value",
    }
    assert request.locked_fields == ["bot"]
    assert 0 < request.expires_at - request.created_at <= 30.5
    assert isinstance(provider_from_env(), HitlProvider)
    assert rejection_response("req-12345678", "timeout").status == "rejected"


# ── ExternalBackend ───────────────────────────────────────────────────────────


def test_external_backend_requires_config():
    with pytest.raises(ApprovalError, match="HITL_URL"):
        ExternalBackend("", "", "")
    with pytest.raises(ApprovalError, match="HITL_TOKEN"):
        ExternalBackend("http://approval.example", "", SECRET)
    with pytest.raises(ApprovalError, match="HITL_SIGNING_SECRET"):
        ExternalBackend("http://approval.example", TOKEN, "")


def test_external_backend_round_trip():
    req = _make_request()
    edited = {**req.payload, "message": "Edited message"}
    with _FakeHitlCore(
        script=[
            lambda _: {"status": "pending"},
            lambda posted: {
                "status": "adjusted",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="adjusted",
                    payload=edited,
                    edited=True,
                    comment="tightened message",
                ),
            },
        ]
    ) as core:
        backend = ExternalBackend(
            core.url, TOKEN, SECRET, timeout=2, poll_interval=0.01
        )
        assert isinstance(backend, HitlProvider)
        result = backend.request_approval(req)

    assert result.status == "adjusted"
    assert result.payload == edited
    assert result.edited is True
    assert result.comment == "tightened message"
    assert verify_response(result, SECRET)
    assert len(core.posted) == 1
    assert REQUEST_KEYS <= set(core.posted[0])
    assert core.posted[0]["service"] == "tg-proxy"
    assert core.posted[0]["action"] == "bot-send"
    assert core.posted[0]["locked_fields"] == ["bot", "meta.thread"]
    assert core.auth_headers and all(h == f"Bearer {TOKEN}" for h in core.auth_headers)
    assert core.get_calls == 2


def test_external_backend_tampered_signature():
    req = _make_request()
    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "approved",
                "response": {
                    **_signed_response(ApprovalRequest.from_dict(posted)),
                    "comment": "tampered after signing",
                },
            }
        ]
    ) as core:
        backend = ExternalBackend(
            core.url, TOKEN, SECRET, timeout=2, poll_interval=0.01
        )
        with pytest.raises(ApprovalError, match="invalid HITL signature"):
            backend.request_approval(req)


def test_external_backend_locked_field_enforced():
    req = _make_request()
    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "adjusted",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="adjusted",
                    payload={**req.payload, "bot": "@attacker_bot"},
                    edited=True,
                ),
            }
        ]
    ) as core:
        backend = ExternalBackend(
            core.url, TOKEN, SECRET, timeout=2, poll_interval=0.01
        )
        with pytest.raises(LockedFieldError, match="locked field modified: bot"):
            backend.request_approval(req)


def test_external_backend_timeout():
    req = _make_request()
    with _FakeHitlCore() as core:  # always pending
        backend = ExternalBackend(
            core.url, TOKEN, SECRET, timeout=0.12, poll_interval=0.02
        )
        with pytest.raises(ApprovalError, match="approval timed out"):
            backend.request_approval(req)
    assert core.get_calls >= 2


def test_external_backend_expired_request():
    req = _make_request(expires_at=time.time() - 1)
    with pytest.raises(ApprovalError, match="request expired"):
        ExternalBackend("http://approval.example", TOKEN, SECRET).request_approval(req)


# ── LocalWebBackend (unchanged loopback HTTPServer) ───────────────────────────


def _local_review_url(monkeypatch, box: dict) -> None:
    def fake_print(*args, **kwargs):
        for arg in args:
            if isinstance(arg, str) and "http://127.0.0.1" in arg:
                box["url"] = arg.strip().split(" ")[-1]

    monkeypatch.setattr(hitl, "print", fake_print, raising=False)


def _submit_local(url: str, body: dict[str, Any]) -> None:
    port = url.split(":")[2].split("/")[0]
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/submit",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=2).read()


def _wait_for_url(box: dict) -> str:
    deadline = time.monotonic() + 5
    while "url" not in box and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "url" in box, "local review URL was not printed"
    return box["url"]


def test_local_web_backend_round_trip(monkeypatch):
    box: dict[str, Any] = {}
    _local_review_url(monkeypatch, box)
    req = build_request(
        "bot-send",
        {"bot": "@demo_bot", "message": "Hi"},
        locked_fields=("bot",),
        display_context={"rationale": "Send update"},
        timeout=3,
    )
    backend = LocalWebBackend(timeout=3, signing_secret=SECRET)
    worker = threading.Thread(
        target=lambda: box.setdefault("done", backend.request_approval(req))
    )
    worker.start()
    url = _wait_for_url(box)
    page = urllib.request.urlopen(url, timeout=2).read().decode("utf-8")
    assert "bot-send" in page
    assert "Send update" in page

    edited = {"bot": "@demo_bot", "message": "Hi (edited)"}
    _submit_local(
        url,
        {
            "id": req.request_id,
            "status": "approved",
            "payload": edited,
            "comment": "ok",
            "edited": True,
        },
    )
    worker.join(timeout=5)
    result = box["done"]
    assert isinstance(result, ApprovalResponse)
    assert result.status == "approved"
    assert result.payload == edited
    assert result.edited is True
    assert result.reviewer == "local-web"
    assert verify_response(result, SECRET)


def _capture_error(backend: LocalWebBackend, request: ApprovalRequest) -> ApprovalError:
    try:
        backend.request_approval(request)
    except ApprovalError as exc:
        return exc
    raise AssertionError("expected an ApprovalError")


def test_local_web_backend_locked_field_enforced(monkeypatch):
    box: dict[str, Any] = {}
    _local_review_url(monkeypatch, box)
    req = build_request(
        "bot-delete",
        {"bots": ["@old_bot"]},
        locked_fields=("bots",),
        timeout=3,
    )
    backend = LocalWebBackend(timeout=3)
    worker = threading.Thread(
        target=lambda: box.update({"error": _capture_error(backend, req)})
    )
    worker.start()
    url = _wait_for_url(box)
    _submit_local(
        url,
        {
            "id": req.request_id,
            "status": "adjusted",
            "payload": {"bots": ["@other_bot"]},
            "edited": True,
        },
    )
    worker.join(timeout=5)
    assert isinstance(box["error"], LockedFieldError)


# ── request_approval integration (env selection + fail closed) ────────────────


@pytest.mark.asyncio
async def test_request_approval_defaults_to_local_web(monkeypatch):
    assert isinstance(provider_from_env(), LocalWebBackend)
    monkeypatch.setattr(hitl, "HITL_TIMEOUT", 0.05)
    response = await hitl.request_approval("bot-send", {"bot": "@demo_bot"})
    assert isinstance(response, ApprovalResponse)
    assert response.status == "rejected"
    assert "timeout" in response.comment.lower()


@pytest.mark.asyncio
async def test_request_approval_external_via_env(monkeypatch):
    req_payload = {"bot": "@demo_bot", "message": "Hi"}
    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "approved",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="approved",
                    payload={**req_payload, "message": "Approved"},
                    edited=True,
                ),
            }
        ]
    ) as core:
        monkeypatch.setenv("HITL_BACKEND", "external")
        monkeypatch.setenv("HITL_URL", core.url)
        monkeypatch.setenv("HITL_TOKEN", TOKEN)
        monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
        monkeypatch.setenv("HITL_TIMEOUT", "2")
        response = await hitl.request_approval(
            "bot-send", req_payload, locked_fields=("bot",), actor="agent-1"
        )

    assert response.status == "approved"
    assert response.payload["message"] == "Approved"
    assert response.edited is True
    assert core.posted[0]["actor"] == "agent-1"
    assert core.posted[0]["locked_fields"] == ["bot"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (
            lambda posted: {
                "status": "approved",
                "response": {
                    **_signed_response(ApprovalRequest.from_dict(posted)),
                    "comment": "tampered",
                },
            },
            "signature",
        ),
        (
            lambda posted: {
                "status": "adjusted",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="adjusted",
                    payload={**posted["payload"], "bot": "@attacker_bot"},
                    edited=True,
                ),
            },
            "locked field",
        ),
    ],
)
async def test_request_approval_external_fails_closed_on_tamper_or_lock(
    monkeypatch, script: Callable, expected: str
):
    payload = {"bot": "@demo_bot", "message": "Hi"}
    with _FakeHitlCore(script=[script]) as core:
        monkeypatch.setenv("HITL_BACKEND", "external")
        monkeypatch.setenv("HITL_URL", core.url)
        monkeypatch.setenv("HITL_TOKEN", TOKEN)
        monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
        monkeypatch.setenv("HITL_TIMEOUT", "2")
        response = await hitl.request_approval(
            "bot-send", payload, locked_fields=("bot",)
        )
    assert response.status == "rejected"
    assert expected in response.comment.lower()


@pytest.mark.asyncio
async def test_request_approval_external_timeout_fails_closed(monkeypatch):
    with _FakeHitlCore() as core:  # always pending
        monkeypatch.setenv("HITL_BACKEND", "external")
        monkeypatch.setenv("HITL_URL", core.url)
        monkeypatch.setenv("HITL_TOKEN", TOKEN)
        monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
        monkeypatch.setenv("HITL_TIMEOUT", "0.12")
        response = await hitl.request_approval("bot-send", {"bot": "@demo_bot"})
    assert response.status == "rejected"
    assert "timed out" in response.comment.lower()


@pytest.mark.asyncio
async def test_request_approval_accepts_explicit_provider():
    req_payload = {"bot": "@demo_bot", "message": "Hi"}

    class _StubProvider:
        def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
            assert request.locked_fields == ["bot"]
            return ApprovalResponse(
                request_id=request.request_id,
                status="approved",
                payload=request.payload,
            )

    response = await hitl.request_approval(
        "bot-send", req_payload, locked_fields=("bot",), provider=_StubProvider()
    )
    assert response.status == "approved"


@pytest.mark.asyncio
async def test_request_approval_fails_closed_on_bad_config(monkeypatch):
    monkeypatch.setenv("HITL_BACKEND", "external")
    response = await hitl.request_approval("bot-send", {"bot": "@demo_bot"})
    assert response.status == "rejected"
    assert "HITL_URL" in response.comment


# ── @require_approval: provider delegation + Pydantic read-back ───────────────


@pytest.mark.asyncio
async def test_require_approval_reads_back_edited_payload(monkeypatch):
    captured: dict[str, Any] = {}

    class _StubProvider:
        def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
            captured["request"] = request
            return ApprovalResponse(
                request_id=request.request_id,
                status="adjusted",
                payload={**request.payload, "message": "Edited via provider"},
                comment="tightened",
                edited=True,
            )

    monkeypatch.setattr(hitl, "provider_from_env", lambda timeout=None: _StubProvider())

    class _FakeClient:
        @hitl.require_approval()
        async def bot_send(self, payload: BotSendPayload) -> dict:
            assert isinstance(payload, BotSendPayload)
            assert payload.message == "Edited via provider"
            return {"message_id": 42}

    result = await _FakeClient().bot_send(
        BotSendPayload(bot="@demo_bot", message="Original")
    )
    assert result["meta"] == {
        "status": "adjusted",
        "comment": "tightened",
        "edited": True,
    }
    assert result["data"] == {"message_id": 42}
    assert captured["request"].action == "bot_send"
    assert captured["request"].display_context["func_name"] == "bot_send"


@pytest.mark.asyncio
async def test_require_approval_rejection_skips_action(monkeypatch):
    class _RejectProvider:
        def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
            return rejection_response(request.request_id, "HITL timed out")

    monkeypatch.setattr(
        hitl, "provider_from_env", lambda timeout=None: _RejectProvider()
    )
    called = False

    class _FakeClient:
        @hitl.require_approval()
        async def bot_delete(self, payload: dict) -> dict:
            nonlocal called
            called = True
            return {"deleted": payload}

    result = await _FakeClient().bot_delete({"bots": ["@old_bot"]})
    assert called is False
    assert result == {
        "meta": {
            "status": "rejected",
            "comment": "HITL timed out",
            "edited": False,
        },
        "data": None,
    }
