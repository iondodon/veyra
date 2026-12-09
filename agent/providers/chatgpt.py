"""Sign in with ChatGPT: the documented public-client OAuth flow, tokens kept in the vault.

The sign-in link works in any browser, on any device. Its last page returns to a loopback address
on the computer running Veyra, so there the sign-in finishes on its own. On another device that
page doesn't load; the owner copies its address and pastes it into Veyra, which checks it belongs
to this sign-in. Either way, only this process holds the PKCE verifier the code needs.

Veyra registers its own client the first time the owner signs in (dynamic client registration)
and reuses it afterwards; it never borrows another application's tokens. Everything lives under
the vault name "chatgpt":

    {"host_id": "urn:uuid:…", "active_client_id": "…", "login_client_id": "…",
     "profiles": {client_id: {"client_id", "issuer", "subject", "email",
                              "access_token", "refresh_token", "id_token", "expires_at", "scopes"}}}
"""

import base64
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import secrets
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import uuid

from vault import VaultError

from . import ProviderError, http, safe_code

ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = ISSUER + "/api/accounts/authorize"
TOKEN_URL = ISSUER + "/api/accounts/oauth/token"
METADATA_URL = ISSUER + "/.well-known/openid-configuration"
RESOURCE = "https://api.openai.com/v1"
DIRECT_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = "openid profile email offline_access resource.invoke " + DIRECT_SCOPE
VAULT_NAME = "chatgpt"
LOGIN_HELP = "Choose Continue with ChatGPT to sign in."
SIGN_IN_SECONDS = 15 * 60  # time to sign in on another device and paste the last page's address
CALLBACK_PATH = "/auth/callback"
NOT_AN_ADDRESS = ("That isn't the address of ChatGPT's last sign-in page. Copy the whole address of the "
                  "page that didn't load, starting with http://127.0.0.1, and paste it here.")
REFRESH_MARGIN = 60
TOKEN_FIELDS = ("access_token", "refresh_token", "id_token", "expires_at", "scopes")
TERMINAL_REFRESH_ERRORS = {
    "invalid_grant", "invalid_refresh_token", "token_expired",
    "refresh_token_expired", "refresh_token_invalidated", "refresh_token_reused",
}


class OAuthError(ProviderError):
    def __init__(self, status, code):
        self.status = status
        self.code = safe_code(code)
        sign_in = status == 401 or self.code in TERMINAL_REFRESH_ERRORS
        super().__init__(f"ChatGPT authorization failed (HTTP {status}, {self.code}). "
                         + (LOGIN_HELP if sign_in else "Try again later."), sign_in_required=sign_in)


def error_code(data):
    error = data.get("error", data)
    if isinstance(error, dict):
        return error.get("code") or error.get("type")
    return error


def oauth_json(method, url, form=None):
    try:
        response = http.request(method, url, form=form, timeout=30)
    except http.Unreachable:
        raise ProviderError("Couldn't connect to ChatGPT. Try again later.") from None
    data = response.json()
    if not response.ok:
        raise OAuthError(response.status, error_code(data))
    return data


def plan_error(code, status=None, request_id=None):
    """A ChatGPT plan error with guidance for the plan-usage error codes."""
    code = safe_code(code)
    guidance = {
        "subscription_sharing_usage_limit_exceeded":
            "ChatGPT plan usage limit reached. Review Veyra's limit and credits in ChatGPT Settings → Usage.",
        "subscription_sharing_user_not_eligible":
            "ChatGPT plan usage is unavailable for this account or workspace.",
        "subscription_sharing_usage_unavailable":
            "ChatGPT usage could not be checked. Try again later.",
        "subscription_sharing_user_unavailable":
            "The ChatGPT account is temporarily unavailable. Try again later.",
        "subscription_sharing_unsupported_capability":
            "ChatGPT plan usage rejected a model or request feature. Check CHATGPT_MODEL. If it "
            "keeps happening, turn web search off in Settings and try again. API billing was not used.",
        "subscription_sharing_invalid_user":
            "ChatGPT could not validate this account. " + LOGIN_HELP,
    }.get(code, "ChatGPT request failed. " + (
        LOGIN_HELP if status == 401 else "Try again later or check the account's available models."))
    detail = f"code={code}" + (f", HTTP {status}" if status else "")
    if request_id:
        detail += f", request={safe_code(request_id)}"
    return ProviderError(f"{guidance} ({detail})",
                         sign_in_required=status == 401 or code == "subscription_sharing_invalid_user")


def plan_models(token):
    """The plan's listed models (dicts with a "slug"), best first."""
    try:
        response = http.request("GET", RESOURCE + "/models",
                                headers={"Authorization": "Bearer " + token}, timeout=30)
    except http.Unreachable:
        raise ProviderError("Couldn't connect to ChatGPT. Try again later.") from None
    data = response.json()
    if not response.ok:
        raise plan_error(error_code(data), response.status, response.request_id)
    models = [model for model in data.get("models") or []
              if isinstance(model, dict) and model.get("visibility") == "list"
              and isinstance(model.get("slug"), str) and model["slug"]]
    if not models:
        raise ProviderError("No models are available for this ChatGPT account.")
    return models


def token_record(tokens, old=None):
    """Validate a token response before it replaces anything saved.

    A refresh response may leave out the refresh token (keep the old one) and the scope.
    """
    old = old or {}
    access, expires = tokens.get("access_token"), tokens.get("expires_in")
    refresh = tokens.get("refresh_token")
    if refresh is None:
        refresh = old.get("refresh_token")
    if (not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh
            or isinstance(expires, bool) or not isinstance(expires, (int, float)) or expires <= 0
            or not isinstance(tokens.get("token_type"), str) or tokens["token_type"].lower() != "bearer"):
        raise ProviderError("ChatGPT returned an incomplete token set. " + LOGIN_HELP)
    scope = tokens.get("scope")
    if scope is not None and not isinstance(scope, str):
        raise ProviderError("ChatGPT returned invalid permissions. " + LOGIN_HELP)
    return {
        "access_token": access, "refresh_token": refresh,
        "id_token": tokens.get("id_token") or old.get("id_token"),
        "expires_at": time.time() + expires,
        "scopes": scope.split() if scope is not None else old.get("scopes", []),
    }


def verify_identity(id_token, client_id, nonce):
    """Check the ID token's signature against the issuer's published keys, and its claims."""
    import jwt

    metadata = oauth_json("GET", METADATA_URL)
    jwks_uri = metadata.get("jwks_uri")
    if metadata.get("issuer") != ISSUER or not isinstance(jwks_uri, str) or not jwks_uri.startswith(ISSUER + "/"):
        raise ProviderError("ChatGPT returned invalid identity metadata.")
    keys = oauth_json("GET", jwks_uri)
    try:
        signing = [key for key in keys.get("keys", []) if isinstance(key, dict) and key.get("use", "sig") == "sig"]
        key_set = jwt.PyJWKSet.from_dict({"keys": signing})
        kid = jwt.get_unverified_header(id_token).get("kid")
        if kid is not None:
            key = key_set[kid]
        elif len(key_set.keys) == 1:
            key = key_set.keys[0]
        else:
            raise ValueError("no key id")
        claims = jwt.decode(id_token, key.key, algorithms=["RS256"], audience=client_id, issuer=ISSUER,
                            options={"require": ["exp", "iss", "aud", "sub", "nonce"]})
        if not secrets.compare_digest(str(claims["nonce"]), nonce) or not claims["sub"]:
            raise ValueError("identity mismatch")
    except (jwt.PyJWTError, ValueError, TypeError, KeyError, AttributeError):
        raise ProviderError("ChatGPT identity verification failed. " + LOGIN_HELP) from None
    return {"issuer": claims["iss"], "subject": claims["sub"], "email": claims.get("email", "")}


class Damaged(ProviderError):
    """The saved record isn't in the expected shape."""


def checked(record):
    if (not isinstance(record, dict) or not isinstance(record.get("profiles"), dict)
            or any(not isinstance(profile, dict) or profile.get("client_id") != key
                   for key, profile in record["profiles"].items())):
        raise Damaged("Veyra's saved ChatGPT sign-in has an invalid format. "
                      "Sign out of ChatGPT, then sign in again.")
    return record


class ChatGPTAccount:
    # Sign-in works from any device. No page shows a code: on another device the owner pastes the
    # address of the last page instead (see Inbox).
    code_shown_by = None
    pastes = "address"

    def __init__(self, vault):
        self.vault = vault
        self._lock = threading.Lock()
        self._waiting = None  # the Inbox of the sign-in waiting for its callback

    # Saved state ---------------------------------------------------------------------------

    def _record(self):
        try:
            return checked(self.vault.get(VAULT_NAME, {"profiles": {}}))
        except VaultError as error:
            raise ProviderError(str(error)) from None

    @contextmanager
    def _editing(self):
        """The saved record for changing; saved when the block succeeds, untouched otherwise.

        Holds the vault's write lock, so token refreshes in any process are serialized.
        """
        try:
            with self.vault.edit(VAULT_NAME, {"profiles": {}}) as record:
                yield checked(record)
        except VaultError as error:
            raise ProviderError(str(error)) from None

    @staticmethod
    def _profile(record, client_id=None):
        active = record.get("active_client_id")
        if client_id is not None and client_id != active:
            raise ProviderError("The ChatGPT account changed. Choose your ChatGPT subscription again.")
        profile = record["profiles"].get(active, {})
        if not profile.get("access_token"):
            raise ProviderError("ChatGPT is not signed in. " + LOGIN_HELP, sign_in_required=True)
        if DIRECT_SCOPE not in profile.get("scopes", []):
            raise ProviderError("ChatGPT plan usage is disabled. " + LOGIN_HELP, sign_in_required=True)
        return profile

    # Using the sign-in ---------------------------------------------------------------------

    def account(self):
        """The signed-in account's ids, never its tokens."""
        profile = self._profile(self._record())
        return {key: profile.get(key) for key in ("client_id", "email", "issuer", "subject")}

    def signed_in(self):
        try:
            self.account()
        except ProviderError:
            return False
        return True

    def access_token(self, client_id=None):
        """A token valid for at least a minute, refreshed when needed.

        ``client_id`` pins the account a provider was created for.
        """
        profile = self._profile(self._record(), client_id)
        if profile.get("expires_at", 0) > time.time() + REFRESH_MARGIN:
            return profile["access_token"]
        failure = None
        with self._editing() as record:
            # Another process may have refreshed while this one waited for the lock.
            profile = self._profile(record, client_id)
            if profile.get("expires_at", 0) <= time.time() + REFRESH_MARGIN:
                try:
                    tokens = oauth_json("POST", TOKEN_URL, {
                        "grant_type": "refresh_token", "client_id": record["active_client_id"],
                        "refresh_token": profile.get("refresh_token", ""), "resource": RESOURCE,
                    })
                except OAuthError as error:
                    if error.code not in TERMINAL_REFRESH_ERRORS:
                        raise
                    # The refresh token is dead: forget the tokens, keep the registration.
                    for field in TOKEN_FIELDS:
                        profile.pop(field, None)
                    failure = error
                else:
                    profile.update(token_record(tokens, profile))
            token, scopes = profile.get("access_token"), profile.get("scopes", [])
        if failure is not None:
            raise failure
        if DIRECT_SCOPE not in scopes:
            raise ProviderError("ChatGPT plan permission was removed. " + LOGIN_HELP, sign_in_required=True)
        return token

    def models(self):
        """The slugs of the models this plan lists, best first."""
        return [model["slug"] for model in plan_models(self.access_token())]

    def status(self):
        """One line per registered account: who it is and whether plan usage works."""
        record = self._record()
        lines = []
        for key, profile in record["profiles"].items():
            state = "signed out"
            if profile.get("access_token"):
                enabled = DIRECT_SCOPE in profile.get("scopes", [])
                state = "plan usage enabled" if enabled else "plan usage disabled"
            marker = " (selected)" if key == record.get("active_client_id") else ""
            who = profile.get("email") or profile.get("subject") or "registration pending"
            lines.append(f"{key}{marker}: {who}; {state}")
        return "\n".join(lines) or "ChatGPT is not signed in."

    # Signing in and out --------------------------------------------------------------------

    def enter_code(self, text):
        """Finish the waiting sign-in with the address its last page had on another device.

        Raises ProviderError saying what's wrong. The address never enters the chat or a log.
        """
        with self._lock:
            inbox = self._waiting
        if inbox is None:
            raise ProviderError("No ChatGPT sign-in is waiting for an address. Choose Continue with ChatGPT "
                                "to start one.")
        inbox.paste(text)

    def login(self, on_url, cancelled, timeout=SIGN_IN_SECONDS, on_step=None):
        """Sign in through any browser. Blocks until done; raises ProviderError otherwise.

        ``on_url`` gets the sign-in link once. The sign-in finishes when its last page reaches the
        loopback listener, or when ``enter_code`` receives that page's address. Setting
        ``cancelled`` stops within a second and guarantees nothing is saved afterwards. ``on_step``
        is unused: there is no client to download.
        """
        def check():
            if cancelled.is_set():
                raise ProviderError("ChatGPT sign-in cancelled.")

        check()
        with self._editing() as record:
            record.setdefault("host_id", "urn:uuid:" + str(uuid.uuid4()))
            selected = record.get("active_client_id") or record.get("login_client_id")
            profile = dict(record["profiles"].get(selected, {}))
            host_id = record["host_id"]

        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")

        def authorize_url(redirect):
            params = {
                "client_id": selected or "dynamic_agent_client", "ext_agent_host_id": host_id,
                "response_type": "code", "redirect_uri": redirect, "scope": SCOPES,
                "resource": RESOURCE, "state": state, "nonce": nonce,
                "code_challenge_method": "S256", "code_challenge": challenge,
            }
            if not selected:
                params["agent_name_hint"] = "Veyra"
            elif profile.get("access_token") and DIRECT_SCOPE not in profile.get("scopes", []):
                params["prompt"] = "consent"
            # No ID-token hint, so the link never contains a token.
            return AUTHORIZE_URL + "?" + urlencode(params)

        inbox = Inbox(state)
        with self._lock:
            self._waiting = inbox
        try:
            redirect = wait_for_callback(inbox, authorize_url, on_url, check, timeout)
        finally:
            with self._lock:
                if self._waiting is inbox:
                    self._waiting = None
        result = inbox.result if inbox.arrived.is_set() else None
        if result is None:
            raise ProviderError("ChatGPT sign-in timed out. " + LOGIN_HELP)
        if result.get("error"):
            raise ProviderError("ChatGPT sign-in was declined or failed. " + LOGIN_HELP)
        issued = result.get("client_id", selected)
        if not issued or issued == "dynamic_agent_client" or (selected and issued != selected):
            raise ProviderError("ChatGPT returned an invalid client registration.")
        if not result.get("code"):
            raise ProviderError("ChatGPT did not return an authorization code.")
        # Keep an issued registration even if its single-use code fails below.
        with self._editing() as record:
            check()
            record["profiles"].setdefault(issued, {"client_id": issued})
            record["login_client_id"] = issued
        tokens = oauth_json("POST", TOKEN_URL, {
            "grant_type": "authorization_code", "client_id": issued, "code": result["code"],
            "code_verifier": verifier, "redirect_uri": redirect, "resource": RESOURCE,
        })
        check()
        identity = verify_identity(tokens.get("id_token"), issued, nonce)
        if profile.get("subject") and any(identity[key] != profile.get(key) for key in ("issuer", "subject")):
            registered = profile.get("email") or "the account Veyra is registered to"
            raise ProviderError(f"A different ChatGPT account signed in. Sign in with {registered} instead.")
        saved = {"client_id": issued, **identity, **token_record(tokens)}
        with self._editing() as record:
            check()
            record["profiles"][issued] = saved
            record["active_client_id"] = issued
        if DIRECT_SCOPE not in saved["scopes"]:
            raise ProviderError("ChatGPT sign-in finished, but plan usage wasn't allowed. " + LOGIN_HELP)

    def logout(self):
        """Forget the tokens (keeping the registration) and revoke the refresh token."""
        try:
            with self._editing() as record:
                active = record.get("active_client_id")
                profile = record["profiles"].get(active, {})
                refresh = profile.get("refresh_token")
                for field in TOKEN_FIELDS:
                    profile.pop(field, None)
        except Damaged:
            # A damaged record can't be repaired; dropping it is the only way to sign in again.
            try:
                self.vault.delete(VAULT_NAME)
            except VaultError as error:
                raise ProviderError(str(error)) from None
            return "Signed out of ChatGPT."
        if refresh and not revoke(refresh, active):
            return ("Signed out of ChatGPT. Remote revocation was not confirmed. "
                    "Disconnect Veyra in ChatGPT Settings → Usage.")
        return "Signed out of ChatGPT."


def revoke(token, client_id):
    """Revoke a refresh token, retrying a little. True when the server confirmed it."""
    try:
        endpoint = oauth_json("GET", METADATA_URL).get("revocation_endpoint")
        if not isinstance(endpoint, str) or not endpoint.startswith(ISSUER + "/"):
            return False
        for attempt in range(3):
            try:
                oauth_json("POST", endpoint, {"token": token, "token_type_hint": "refresh_token",
                                              "client_id": client_id})
                return True
            except ProviderError:
                if attempt < 2:
                    time.sleep(0.5 * 2 ** attempt)
    except ProviderError:
        pass
    return False


class Inbox:
    """Where one sign-in's callback arrives: through the loopback listener, from a browser on this
    computer, or as the address the owner pastes from another device. The first valid one counts.
    """

    def __init__(self, state):
        self.state = state
        self.redirect = None  # set once the listener has its port
        self.result = {}
        self.arrived = threading.Event()
        self._lock = threading.Lock()

    def deliver(self, path, query):
        """Accept a callback when it belongs to this sign-in. True if it did."""
        returned = query.get("state", "")
        with self._lock:
            if (self.arrived.is_set() or path != CALLBACK_PATH or not returned.isascii()
                    or not secrets.compare_digest(returned, self.state)):
                return False
            self.result.update(query)
            self.arrived.set()
            return True

    def paste(self, text):
        """Accept the address of the last sign-in page, pasted from another device."""
        address = text.strip()
        if "://" not in address:
            address = "http://" + address  # Some address bars copy it without the scheme.
        try:
            parts = urlsplit(address)
            port = parts.port
        except ValueError:
            raise ProviderError(NOT_AN_ADDRESS) from None
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        if (parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost")
                or parts.path != CALLBACK_PATH or not query.get("state")
                or not (query.get("code") or query.get("error"))):
            raise ProviderError(NOT_AN_ADDRESS)
        if self.arrived.is_set():
            raise ProviderError("ChatGPT sign-in already has its answer. Wait a moment for it to finish.")
        if self.redirect is None or port != urlsplit(self.redirect).port or not self.deliver(parts.path, query):
            raise ProviderError("That address belongs to a different ChatGPT sign-in. Open the newest Continue "
                                "with ChatGPT link, sign in, and paste the address its last page had.")


class _CallbackServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False  # Don't wait for a slow client when sign-in ends.


def wait_for_callback(inbox, authorize_url, on_url, check, timeout):
    """Serve the loopback redirect until ``inbox`` has a callback, or until ``timeout``.

    Returns the redirect URI that was used.
    """
    class Callback(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(5)
            super().setup()

        def log_message(self, *_args):
            pass  # The callback URL contains an authorization code.

        def do_GET(self):
            parsed = urlsplit(self.path)
            query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
            valid = inbox.deliver(parsed.path, query)
            self.send_response(200 if valid else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b"Return to Veyra to finish sign-in." if valid else b"Invalid sign-in callback.")

    with _CallbackServer(("127.0.0.1", 0), Callback) as server:
        server.timeout = 0.25
        redirect = inbox.redirect = f"http://127.0.0.1:{server.server_port}{CALLBACK_PATH}"
        url = authorize_url(redirect)
        check()
        on_url(url)
        deadline = time.monotonic() + timeout
        while not inbox.arrived.is_set() and time.monotonic() < deadline:
            check()
            server.handle_request()
    check()
    return redirect
