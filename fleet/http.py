"""Small HTTP helpers on urllib, so the fleet has no HTTP dependency.

Every function returns (status, body) and never raises for an HTTP or network error:
status 0 means the request never got an answer, and body is then the error text.
"""
from __future__ import annotations

import json
import mimetypes
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
import uuid

USER_AGENT = "agency-agent-fleet/0.1"
_context = None


def _ssl_context() -> ssl.SSLContext:
    """The default verifying context. Some Python installs (python.org on macOS) ship with
    no CA certificates until a post-install step is run; then certifi or the system bundle
    is loaded instead. Verification is never switched off."""
    global _context
    if _context is None:
        ctx = ssl.create_default_context()
        if not ctx.cert_store_stats().get("x509_ca"):
            try:
                import certifi
                ctx.load_verify_locations(certifi.where())
            except Exception:
                for bundle in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
                    if os.path.exists(bundle):
                        ctx.load_verify_locations(bundle)
                        break
        _context = ctx
    return _context


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(method: str, url: str, *, params: dict = None, json_body=None, data: bytes = None,
            headers: dict = None, timeout: float = 20, follow: bool = True) -> tuple:
    """(status, body bytes, response headers). Status 0: no answer, body is the error.
    follow=False returns a redirect (301, 302...) as it is, so the caller can check where
    it leads before going there."""
    from . import config
    if config.offline():                        # FLEET_OFFLINE: no network, by construction
        return 0, b"offline (FLEET_OFFLINE is set)", {}
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    headers = {"User-Agent": USER_AGENT, **(headers or {})}
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        if follow:
            opened = urllib.request.urlopen(req, timeout=timeout, context=_ssl_context())
        else:
            opened = urllib.request.build_opener(
                urllib.request.HTTPSHandler(context=_ssl_context()), _NoRedirect).open(req, timeout=timeout)
        with opened as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read() or b"", dict(e.headers or {})
    except Exception as e:                      # DNS, refused, timeout, TLS
        return 0, str(e).encode("utf-8", "replace"), {}


def _decode(body: bytes):
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return body.decode("utf-8", "replace")


def get_json(url: str, params: dict = None, headers: dict = None, timeout: float = 20) -> tuple:
    status, body, _ = request("GET", url, params=params, headers=headers, timeout=timeout)
    return status, _decode(body)


def post_json(url: str, payload, params: dict = None, headers: dict = None, timeout: float = 20) -> tuple:
    status, body, _ = request("POST", url, params=params, json_body=payload, headers=headers, timeout=timeout)
    return status, _decode(body)


def post_multipart(url: str, fields: dict, files: dict, timeout: float = 60) -> tuple:
    """files: {field: (filename, bytes)}."""
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    for name, (filename, content) in files.items():
        kind = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                     f'filename="{filename}"\r\nContent-Type: {kind}\r\n\r\n'.encode() + content + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    status, body, _ = request("POST", url, data=b"".join(parts), timeout=timeout,
                              headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    return status, _decode(body)
