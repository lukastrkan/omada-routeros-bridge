"""Zero-dependency RouterOS 7 REST API client (HTTP / HTTPS)."""
from __future__ import annotations

import base64
import json
import ssl
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from ..config import RouterOSConnectionConfig


class RouterOSError(RuntimeError):
    """Raised when a RouterOS REST API request fails."""

    def __init__(self, message: str, *, status_code: int | None = None, path: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.path = path


class RouterOSClient:
    """Thin HTTP/HTTPS client for MikroTik RouterOS 7 `/rest/...` endpoints."""

    def __init__(
        self,
        config: RouterOSConnectionConfig,
        *,
        opener: urllib_request.OpenerDirector | None = None,
    ) -> None:
        self._config = config
        token = base64.b64encode(f"{config.username}:{config.password}".encode("utf-8")).decode("ascii")
        self._auth_header = f"Basic {token}"
        self._ssl_context: ssl.SSLContext | None = None
        if config.scheme == "https":
            ctx = ssl.create_default_context()
            if not config.tls_verify:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            self._ssl_context = ctx
        self._opener = opener

    @property
    def host(self) -> str:
        return self._config.host

    def _url(self, path: str) -> str:
        clean = path.lstrip("/")
        if clean.startswith("rest/"):
            clean = clean[5:]
        return f"{self._config.base_url}/{clean}"

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        url = self._url(path)
        body: bytes | None = None
        headers = {
            "Authorization": self._auth_header,
            "Accept": "application/json",
        }
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib_request.Request(url, data=body, headers=headers, method=method)
        try:
            if self._opener is not None:
                resp_cm = self._opener.open(req, timeout=self._config.timeout)
            else:
                resp_cm = urllib_request.urlopen(
                    req,
                    timeout=self._config.timeout,
                    context=self._ssl_context,
                )
            with resp_cm as response:
                raw = response.read()
                if not raw:
                    return None
                return json.loads(raw.decode("utf-8"))
        except urllib_error.HTTPError as exc:
            detail = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace").strip()
                if err_body:
                    parsed = json.loads(err_body)
                    if isinstance(parsed, dict):
                        detail = parsed.get("detail") or parsed.get("message") or err_body
                    else:
                        detail = err_body
            except Exception:
                pass
            msg = f"RouterOS {method} {path} failed with HTTP {exc.code}"
            if detail:
                msg = f"{msg}: {detail}"
            raise RouterOSError(msg, status_code=exc.code, path=path) from exc
        except urllib_error.URLError as exc:
            raise RouterOSError(
                f"RouterOS {method} {path} unreachable ({self._config.host}): {exc.reason}",
                path=path,
            ) from exc
        except (TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise RouterOSError(
                f"RouterOS {method} {path} error ({self._config.host}): {exc}",
                path=path,
            ) from exc

    def get_list(self, path: str) -> list[dict[str, Any]]:
        clean = path.rstrip("/")
        print_path = clean if clean.endswith("/print") else f"{clean}/print"
        data = self._request("POST", print_path, {})
        if data is None:
            return []
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            return [data]
        return []

    def get_object(self, path: str) -> dict[str, Any]:
        items = self.get_list(path)
        return items[0] if items else {}

    def post(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        return self._request("POST", path, payload or {})

    def put(self, path: str, payload: dict[str, Any]) -> Any:
        return self._request("PUT", path, payload)

    def patch(self, path: str, item_id: str, payload: dict[str, Any]) -> Any:
        clean_id = item_id.lstrip("/")
        return self._request("PATCH", f"{path.rstrip('/')}/{clean_id}", payload)

    def delete(self, path: str, item_id: str) -> None:
        clean_id = item_id.lstrip("/")
        self._request("DELETE", f"{path.rstrip('/')}/{clean_id}")
