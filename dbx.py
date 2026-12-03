"""Minimal Databricks REST helper (stdlib only), used in Databricks App mode.

Two identities:
- the app's service principal (sp_token): saves in the UC volume, calls to the served model.
  Its credentials (DATABRICKS_CLIENT_ID/SECRET) are injected by Databricks Apps.
- the signed-in user (their token arrives in the x-forwarded-access-token header):
  quest checks, so they see exactly what that player can see.

Tokens are never logged or written anywhere.
"""
import base64
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


class DbxError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def host():
    h = os.environ.get("DATABRICKS_HOST", "").strip().rstrip("/")
    if not h:
        raise DbxError("DATABRICKS_HOST is not set (are we running as a Databricks App?)")
    return h if h.startswith("http") else "https://" + h


# ---------------------------------------------------------------- service-principal token

_sp = {"token": None, "exp": 0}
_sp_lock = threading.Lock()


def sp_token():
    """OAuth client-credentials (M2M) token for the app's service principal, cached until expiry."""
    with _sp_lock:
        if _sp["token"] and _sp["exp"] > time.time() + 60:
            return _sp["token"]
        cid = os.environ.get("DATABRICKS_CLIENT_ID")
        secret = os.environ.get("DATABRICKS_CLIENT_SECRET")
        if not cid or not secret:
            raise DbxError("App service-principal credentials (DATABRICKS_CLIENT_ID/SECRET) are missing.")
        basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
        body = urllib.parse.urlencode({"grant_type": "client_credentials", "scope": "all-apis"}).encode()
        req = urllib.request.Request(host() + "/oidc/v1/token", data=body, method="POST", headers={
            "Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"})
        payload = _send(req)
        _sp["token"] = payload["access_token"]
        _sp["exp"] = time.time() + int(payload.get("expires_in", 3600))
        return _sp["token"]


# ---------------------------------------------------------------- HTTP

def _send(req, raw=False, timeout=60):
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
            if raw:
                return data
            return json.loads(data) if data.strip() else {}
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            body = json.loads(e.read() or b"{}")
            detail = body.get("message") or body.get("error_description") or body.get("error_code") or ""
        except Exception:
            pass
        raise DbxError(f"HTTP {e.code} on {req.get_method()} {urllib.parse.urlsplit(req.full_url).path}"
                       + (f": {detail}" if detail else ""), status=e.code)
    except urllib.error.URLError as e:
        raise DbxError(f"Cannot reach Databricks: {e.reason}")


def request(method, path, token, query=None, body=None, raw=False, headers=None, timeout=60):
    url = host() + path + ("?" + urllib.parse.urlencode(query) if query else "")
    data = None
    h = {"Authorization": f"Bearer {token}"}
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
            h["Content-Type"] = "application/octet-stream"
        else:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
    h.update(headers or {})
    return _send(urllib.request.Request(url, data=data, method=method, headers=h), raw=raw, timeout=timeout)


def get_all(path, token, query=None, max_pages=10):
    """GET with simple pagination: follows next_page_token and merges list fields."""
    query = dict(query or {})
    merged = None
    for _ in range(max_pages):
        page = request("GET", path, token, query=query)
        if merged is None:
            merged = page
        else:
            for k, v in page.items():
                if isinstance(v, list) and isinstance(merged.get(k), list):
                    merged[k].extend(v)
        tok = page.get("next_page_token") if isinstance(page, dict) else None
        if not tok:
            break
        query["page_token"] = tok
    return merged


# ---------------------------------------------------------------- Files API (UC volumes)

def _file_path(path):
    return "/api/2.0/fs/files" + urllib.parse.quote(path)


def files_download(path):
    """Return file bytes, or None if it doesn't exist."""
    try:
        return request("GET", _file_path(path), sp_token(), raw=True)
    except DbxError as e:
        if e.status == 404:
            return None
        raise


def files_upload(path, data):
    request("PUT", _file_path(path), sp_token(), query={"overwrite": "true"}, body=data, raw=True)
