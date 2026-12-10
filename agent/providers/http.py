"""Small JSON and server-sent-event helpers over urllib.

Every request the providers make goes through ``send``; tests replace it to answer without a
network. Redirects are never followed, error statuses come back as responses, and bodies are
parsed defensively so a bad reply never raises anything but ``Unreachable`` or ``Unreadable``.

Each connection's socket is registered with the request being handled (``cancellation``), so
when the owner stops the request, a wait for the reply or a stream ends at once and raises
``Cancelled`` instead.

A model's reply has no time or size limit here: ``timeout=None`` waits as long as the service
takes, and bodies and events are read whole. TCP keepalive still notices a connection that died
(the network went away), so a broken request fails instead of waiting forever.
"""

import http.client
from http.client import HTTPException
import json
import random
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request

from cancellation import Cancelled, current, shut_down

MAX_RETRY_AFTER = 60
KEEPALIVE = {"TCP_KEEPIDLE": 60, "TCP_KEEPALIVE": 60, "TCP_KEEPINTVL": 15, "TCP_KEEPCNT": 4}  # about 2 minutes


class Unreachable(Exception):
    """No complete response: DNS, connection, TLS or timeout failure, or a broken stream."""


class Unreadable(Exception):
    """A server-sent event whose data isn't a JSON object."""


def sleep(seconds):
    """Wait before a retry. A stopped request stops waiting: this raises ``Cancelled``."""
    current().wait(seconds)


def _broken():
    """What a failed connection means: the owner stopped the request, or the network failed."""
    return Cancelled() if current().cancelled else Unreachable()


def keep_alive(sock):
    """Probe an idle connection, so one whose network went away fails instead of hanging."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in KEEPALIVE.items():  # Linux names the idle time TCP_KEEPIDLE, macOS TCP_KEEPALIVE.
        if hasattr(socket, name):
            try:
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
            except OSError:
                pass


class _StoppableHTTP(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        keep_alive(self.sock)
        current().watch(shut_down(self.sock))


class _StoppableHTTPS(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        keep_alive(self.sock)
        current().watch(shut_down(self.sock))


class _HTTP(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_StoppableHTTP, req)


class _HTTPS(urllib.request.HTTPSHandler):
    tls = ssl.create_default_context()
    tls.set_alpn_protocols(["http/1.1"])

    def https_open(self, req):
        return self.do_open(_StoppableHTTPS, req, context=self.tls)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None  # urllib then returns the 3xx as an HTTPError, which ``send`` returns.


_opener = urllib.request.build_opener(_HTTP, _HTTPS, _NoRedirects)


def send(request, timeout):
    """Open one ``urllib.request.Request``. HTTP error statuses are returned, not raised."""
    try:
        return _opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        return error
    except (OSError, HTTPException, ValueError):
        raise _broken() from None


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
                body = self._raw.read()
            except (OSError, HTTPException, ValueError):
                raise _broken() from None
            finally:
                self.close()
            current().check()  # A body cut short by Stop is not a reply.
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
                    line = self._raw.readline()
                except (OSError, HTTPException, ValueError):
                    raise _broken() from None
                if not line:
                    current().check()  # A stream cut short by Stop is not a finished reply.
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

    def chunks(self, size=1024 * 1024):
        """Yield the body in pieces, for downloads too large to hold in memory."""
        try:
            while True:
                try:
                    chunk = self._raw.read(size)
                except (OSError, HTTPException, ValueError):
                    raise _broken() from None
                if not chunk:
                    current().check()  # A download cut short by Stop is not complete.
                    return
                yield chunk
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

    ``timeout`` is how long a connection may stay silent, in seconds; None waits as long as the
    service takes (a model's reply).
    ``retries`` repeats a request that got no response or a 408, 409, 429 or 5xx status, waiting
    as the server asks (up to a minute) or with exponential backoff. Raises ``Cancelled`` once the
    owner stops the request.
    """
    job = current()
    headers = {"Accept": "application/json", "User-Agent": "Veyra", **(headers or {})}
    body = None
    if json_body is not None:
        body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif form is not None:
        body = urllib.parse.urlencode(form).encode("ascii")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    for attempt in range(retries + 1):
        job.check()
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
