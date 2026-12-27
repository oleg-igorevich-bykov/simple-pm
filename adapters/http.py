"""Origin-bound JSON transport."""
import json
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class ApiError(ValueError):
    def __init__(self, status, retry_after=None):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"Service returned HTTP {status}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def origin(value):
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.path not in {"", "/"} or parts.query or parts.fragment):
        raise ValueError("A plain HTTPS origin is required")
    return value.rstrip("/")


def segment(value):
    if value in {"", ".", ".."} or "/" in value or "\\" in value:
        raise ValueError("Invalid URL segment")
    return quote(value, safe="")


class JsonApi:
    def __init__(self, base, headers):
        self.base = origin(base)
        self.headers = dict(headers)
        self.opener = build_opener(NoRedirect())

    def request(self, method, path, body=None):
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Invalid API path")
        payload = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = Request(self.base + path, data=payload, method=method,
                          headers={"Accept": "application/json", "Content-Type": "application/json", **self.headers})
        try:
            with self.opener.open(request, timeout=30) as response:
                data = response.read()
            return json.loads(data) if data else None
        except HTTPError as error:
            raise ApiError(error.code, (error.headers or {}).get("Retry-After")) from None
