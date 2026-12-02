"""Small JSON and server-sent-event helpers over urllib.

Every request the providers make goes through ``send``; tests replace it to answer without a
network. Redirects are never followed, error statuses come back as responses, and bodies are
parsed defensively so a bad reply never raises anything but ``Unreachable`` or ``Unreadable``.
"""

from http.client import HTTPException
import json
import random
from time import sleep
import urllib.error
import urllib.parse
import urllib.request

MAX_BODY = 32 * 1024 * 1024
MAX_RETRY_AFTER = 60


class Unreachable(Exception):
    """No complete response: DNS, connection, TLS or timeout failure, or a broken stream."""


class Unreadable(Exception):
    """A server-sent event whose data isn't a JSON object."""


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None  # urllib then returns the 3xx as an HTTPError, which ``send`` returns.


_opener = urllib.request.build_opener(_NoRedirects)


def send(request, timeout):
    """Open one ``urllib.request.Request``. HTTP error statuses are returned, not raised."""
    try:
        return _opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        return error
    except (OSError, HTTPException, ValueError):
        raise Unreachable() from None


class Response:
    def __init__(self, raw):
        self.status = raw.status
        self.headers = {name.lower(): value for name, value in (raw.headers or {}).items()}
        self._raw = raw
        self._data = None

    @property
    def ok(self):
        return 200 <= self.status < 300

    @property
    def request_id(self):
        return self.headers.get("x-request-id") or self.headers.get("request-id")

    def json(self):
        """The body as a JSON object, or {} when it is anything else."""
        if self._data is None:
            try:
                body = self._raw.read(MAX_BODY)
            except (OSError, HTTPException, ValueError):
                raise Unreachable() from None
            finally:
                self.close()
            try:
                data = json.loads(body)
            except ValueError:
                data = None
            self._data = data if isinstance(data, dict) else {}
        return self._data

    def events(self):
        """Yield each server-sent event's data as a JSON object."""
        lines = []
        try:
            while True:
                try:
                    line = self._raw.readline(MAX_BODY)
                except (OSError, HTTPException, ValueError):
                    raise Unreachable() from None
                if not line:
                    break
                try:
                    line = line.decode("utf-8").rstrip("\r\n")
                except UnicodeDecodeError:
                    raise Unreadable() from None
                if line:
                    field, _, value = line.partition(":")
                    if field == "data":
                        lines.append(value[1:] if value.startswith(" ") else value)
                elif lines:
                    event = _event("\n".join(lines))
                    lines = []
                    if event is not None:
                        yield event
            if lines:
                event = _event("\n".join(lines))
                if event is not None:
                    yield event
        finally:
            self.close()

    def close(self):
        try:
            self._raw.close()
        except (OSError, HTTPException):
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def _event(data):
    if data == "[DONE]":
        return None
    try:
        event = json.loads(data)
    except ValueError:
        raise Unreadable() from None
    if not isinstance(event, dict):
        raise Unreadable()
    return event


def request(method, url, *, headers=None, json_body=None, form=None, timeout=30, retries=0):
    """Send one request and return its Response, whatever the status.

    ``retries`` repeats a request that got no response or a 408, 409, 429 or 5xx status, waiting
    as the server asks (up to a minute) or with exponential backoff.
    """
    headers = {"Accept": "application/json", "User-Agent": "Veyra", **(headers or {})}
    body = None
    if json_body is not None:
        body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif form is not None:
        body = urllib.parse.urlencode(form).encode("ascii")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    for attempt in range(retries + 1):
        prepared = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            response = Response(send(prepared, timeout))
        except Unreachable:
            if attempt == retries:
                raise
            sleep(_backoff(attempt))
            continue
        if attempt < retries and _retryable(response):
            response.close()
            sleep(_backoff(attempt, response.headers))
            continue
        return response


def _retryable(response):
    hint = response.headers.get("x-should-retry")
    if hint in ("true", "false"):
        return hint == "true"
    return response.status in (408, 409, 429) or response.status >= 500


def _backoff(attempt, headers=None):
    headers = headers or {}
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1)):
        try:
            delay = float(headers[name]) * scale
        except (KeyError, ValueError):
            continue
        if 0 <= delay <= MAX_RETRY_AFTER:
            return delay
    return min(0.5 * 2 ** attempt, 8) * (1 - 0.25 * random.random())
