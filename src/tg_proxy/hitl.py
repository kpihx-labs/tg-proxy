"""
Human-in-the-Loop review for tg-proxy.

The loopback web UI launches a local web server on an OS-assigned free port
(see `_find_free_port()`) that shows the action payload for review. The user can
edit the payload, add a comment, then approve or reject. The chosen port is
printed with the review URL on every invocation, so it is never guessed by the
caller.

A fixed port is deliberately NOT used: two concurrent `tg-proxy do` invocations
would collide on it, and the second HITL server would fail to bind. Binding to
port 0 lets the kernel hand out a guaranteed-free port instead.

Approval delivery is delegated to a `HitlProvider` selected via `HITL_BACKEND`
(`local-web` by default, `external` for the universal approval service). Both
backends share the canonical request/response contract and fail closed.

100% Web UI — no TUI fallback. If no browser, the URL is printed for SSH/GUI access.
"""

import asyncio
import json
import logging
import os
import socket
import threading
from collections.abc import Callable, Coroutine
from functools import wraps
from html import escape as html_escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, ClassVar

from . import config
from .exceptions import TgProxyError
from .hitl_backend import (
    ApprovalError,
    ApprovalRequest,
    ApprovalResponse,
    HitlProvider,
    build_request,
    provider_from_env,
    rejection_response,
    validate_edited_payload,
)

logger = logging.getLogger(__name__)

HITL_TIMEOUT: int | None = 300  # seconds (None = no timeout)


def _find_free_port() -> int:
    """Bind to port 0 to get a random free port from the OS."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        return s.getsockname()[1]


TEMPLATE_PATH = Path(__file__).parent / "templates" / "hitl.html"


class HITLResponse:
    def __init__(
        self, status: str, payload: Any = None, comment: str = "", edited: bool = False
    ):
        self.status = status
        self.payload = payload
        self.comment = comment
        self.edited = edited


class HITLServer(BaseHTTPRequestHandler):
    active_requests: ClassVar[dict[str, dict[str, Any]]] = {}

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/review"):
            query = self.path.split("?")[-1]
            req_id = query.split("id=")[-1] if "id=" in query else ""
            if req_id not in self.active_requests:
                self.send_error(404, "Review request not found.")
                return
            req = self.active_requests[req_id]
            self.send_response(200)
            self.send_header("Content-type", "text/html")
            self.end_headers()
            self.wfile.write(self._render(req_id, req).encode("utf-8"))
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path == "/submit":
            length = int(self.headers.get("Content-Length", 0))
            post = json.loads(self.rfile.read(length).decode("utf-8"))
            req_id = post.get("id", "")
            if req_id in self.active_requests:
                req = self.active_requests[req_id]
                status = post.get("status", "rejected")
                comment = post.get("comment", "")
                edited = post.get("edited", False)
                payload_raw = post.get("payload")
                if isinstance(payload_raw, str):
                    try:
                        payload = json.loads(payload_raw)
                    except (json.JSONDecodeError, ValueError):
                        payload = payload_raw
                else:
                    payload = (
                        payload_raw if payload_raw is not None else req.get("payload")
                    )
                req["result"] = HITLResponse(status, payload, comment, edited)
                req["event"].set()
                self.send_response(200)
                self.send_header("Content-type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True}).encode("utf-8"))
            else:
                self.send_error(404)

    def _render(self, req_id: str, req: dict) -> str:
        try:
            payload_display = json.dumps(req["payload"], indent=2)
            payload_safe = (
                json.dumps(req["payload"]).replace("\\", "\\\\").replace("'", "\\'")
            )
        except (TypeError, ValueError):
            safe = str(req.get("payload", {}))
            payload_display = safe
            payload_safe = safe[:100]
        try:
            html = TEMPLATE_PATH.read_text()
        except FileNotFoundError:
            return f"<html><body><h2>Template not found: {TEMPLATE_PATH}</h2></body></html>"
        display_context = req.get("display_context") or {}
        func_name = display_context.get("func_name", req.get("func_name", "unknown"))
        html = html.replace("{{FUNC_NAME}}", str(func_name))
        html = html.replace("{{PAYLOAD_JSON}}", payload_display)
        html = html.replace("{{PAYLOAD_JSON_SAFE}}", payload_safe)
        html = html.replace("{{REQUEST_ID}}", req_id)
        for key, value in display_context.items():
            if isinstance(value, (str, int, float, bool)):
                html = html.replace("{{" + str(key).upper() + "}}", str(value))
        extras = {
            key: value
            for key, value in display_context.items()
            if key != "func_name" and isinstance(value, (str, int, float, bool))
        }
        if extras:
            lines = "".join(
                f"<p><strong>{html_escape(str(key))}:</strong> "
                f"{html_escape(str(value))}</p>"
                for key, value in extras.items()
            )
            html = html.replace("</body>", lines + "\n</body>")
        return html


def _serve_local_review(
    request: ApprovalRequest, timeout: float | None
) -> HITLResponse:
    """Serve the unchanged loopback review page for one canonical request."""
    req_id = request.request_id
    action = request.action
    event = threading.Event()
    req_context: dict[str, Any] = {
        "func_name": action,
        "payload": request.payload,
        "display_context": request.display_context,
        "event": event,
        "result": None,
    }
    HITLServer.active_requests[req_id] = req_context

    server = HTTPServer(("127.0.0.1", 0), HITLServer)
    port = int(server.server_address[1])
    url = f"http://127.0.0.1:{port}/review?id={req_id}"
    print("\n🚀 [HITL] ACTION REVIEW REQUIRED")
    print(f"🔗 {url}")
    print(f"📝 Action: {action}")
    print("If the browser doesn't open, connect from a machine with GUI:")
    print(f"   ssh -L {port}:localhost:{port} your-host")

    import webbrowser

    try:
        webbrowser.open(url)
    except OSError:
        logger.warning("Failed to open browser for HITL URL: %s", url)

    def serve():
        while not event.is_set():
            server.handle_request()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    try:
        if not event.wait(timeout=timeout):
            logger.warning("HITL timeout expired for %s (id=%s)", action, req_id)
            return HITLResponse(
                status="rejected",
                payload=None,
                comment="HITL timeout expired (no response received)",
                edited=False,
            )
        return req_context["result"]
    finally:
        HITLServer.active_requests.pop(req_id, None)
        server.server_close()


def _configured_timeout() -> float | None:
    """Resolve HITL_TIMEOUT (env wins; module constant stays an override hook)."""
    raw = os.environ.get(config.ENV_HITL_TIMEOUT)
    if raw is not None and raw.strip():
        try:
            return float(raw)
        except ValueError:
            return HITL_TIMEOUT
    return HITL_TIMEOUT


def require_approval():
    """Decorator that wraps a function with HITL approval via the active provider."""

    def decorator(func: Callable[..., Coroutine[Any, Any, Any]]):
        @wraps(func)
        async def wrapper(self, *args, **kwargs):
            payload_dict = kwargs.get("payload") or (args[0] if args else None)
            if payload_dict and hasattr(payload_dict, "model_dump"):
                payload_dict = payload_dict.model_dump()
            rationale = kwargs.get("rationale", "")
            display_context = {"func_name": func.__name__}
            if rationale:
                display_context["rationale"] = rationale
            response = await request_approval(
                func.__name__,
                payload_dict,
                rationale=rationale,
                display_context=display_context,
            )
            if response.status == "rejected":
                return {
                    "meta": {
                        "status": "rejected",
                        "comment": response.comment,
                        "edited": response.edited,
                    },
                    "data": None,
                }
            payload = response.payload or payload_dict
            # Re-validate payload dict back into the correct Pydantic model
            model_candidate = args[1] if len(args) > 1 else (args[0] if args else None)
            if (
                payload
                and isinstance(payload, dict)
                and model_candidate is not None
                and hasattr(model_candidate, "model_validate")
            ):
                try:
                    kwargs["payload"] = model_candidate.model_validate(payload)
                except (ValueError, TypeError) as exc:
                    logger.warning("Failed to validate payload model: %s", exc)
                else:
                    payload = kwargs["payload"]
            result = await func(
                self, payload, **{k: v for k, v in kwargs.items() if k != "payload"}
            )
            if isinstance(result, dict):
                result = {
                    "meta": {
                        "status": response.status,
                        "comment": response.comment or "",
                        "edited": response.edited,
                    },
                    "data": result,
                }
            return result

        return wrapper

    return decorator


async def request_approval(
    func_name: str,
    payload: Any,
    rationale: str = "",
    *,
    locked_fields: tuple[str, ...] | list[str] = (),
    actor: str = "",
    review_mode: str = "card",
    risk_level: str = "medium",
    display_context: dict[str, Any] | None = None,
    provider: HitlProvider | None = None,
) -> ApprovalResponse:
    """Build a canonical approval request and delegate to the configured provider.

    Any provider failure, signature mismatch, locked-field violation or timeout
    fails closed with a rejected ``ApprovalResponse``.
    """
    config.load_env()
    timeout = _configured_timeout()
    request_payload = payload if isinstance(payload, dict) else {"value": payload}
    request = build_request(
        func_name,
        request_payload,
        locked_fields=locked_fields,
        actor=actor,
        rationale=rationale,
        review_mode=review_mode,
        risk_level=risk_level,
        display_context=display_context,
        timeout=timeout,
    )
    try:
        active = (
            provider if provider is not None else provider_from_env(timeout=timeout)
        )
        response = await asyncio.to_thread(active.request_approval, request)
        response.request_id = request.request_id
        if response.status != "rejected":
            validate_edited_payload(
                request.original_payload, response.payload, request.locked_fields
            )
        return response
    except ApprovalError as exc:
        logger.warning(
            "HITL approval failed for %s (id=%s): %s",
            func_name,
            request.request_id,
            exc,
        )
        return rejection_response(request.request_id, f"HITL {exc}")
    except TgProxyError as exc:
        logger.warning("HITL configuration error for %s: %s", func_name, exc)
        return rejection_response(
            request.request_id, f"HITL configuration error: {exc}"
        )
