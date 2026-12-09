import base64
import hashlib
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
import urllib.request

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt

from test_provider_support import Network, context, temp_vault

import providers
from providers import ProviderError, http
from providers import chatgpt
from providers.chatgpt import ChatGPTAccount, DIRECT_SCOPE, ISSUER, METADATA_URL, RESOURCE, SCOPES, TOKEN_URL

JWKS_URL = ISSUER + "/.well-known/jwks.json"
REVOKE_URL = ISSUER + "/oauth/revoke"
LOOPBACK = urllib.request.build_opener(urllib.request.ProxyHandler({}))
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwks(key=KEY, kid="test-key"):
    public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    return {"keys": [{**public, "kid": kid, "use": "sig", "alg": "RS256"}]}


def id_token(nonce="nonce", key=KEY, kid="test-key", **changes):
    claims = {"iss": ISSUER, "aud": "oaiapp_test", "sub": "u1", "email": "owner@example.test",
              "exp": int(time.time()) + 60, "nonce": nonce, **changes}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid} if kid else None)


def token_set(**changes):
    return {"access_token": "access-secret", "refresh_token": "refresh-secret",
            "id_token": "id-secret", "expires_in": 3600, "token_type": "Bearer",
            "scope": SCOPES, **changes}


METADATA = {"issuer": ISSUER, "jwks_uri": JWKS_URL, "revocation_endpoint": REVOKE_URL}


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.vault = temp_vault(self, env={"OPENAI_API_KEY": "sk-paid-api-key"})
        self.account = ChatGPTAccount(self.vault)

    def seed(self, **changes):
        profile = {"client_id": "oaiapp_test", "issuer": ISSUER, "subject": "u1",
                   "email": "owner@example.test", **chatgpt.token_record(token_set()), **changes}
        self.vault.put("chatgpt", {"host_id": "urn:uuid:host", "active_client_id": "oaiapp_test",
                                   "profiles": {"oaiapp_test": profile}})
        return profile

    def saved(self):
        return self.vault.get("chatgpt")["profiles"]["oaiapp_test"]

    def test_status_names_accounts_and_never_exposes_tokens(self):
        self.assertEqual(self.account.status(), "ChatGPT is not signed in.")
        self.seed()
        status = self.account.status()
        self.assertIn("owner@example.test", status)
        self.assertIn("plan usage enabled", status)
        self.assertIn("(selected)", status)
        for secret in ("access-secret", "refresh-secret", "id-secret"):
            self.assertNotIn(secret, status)

    def test_missing_sign_in_or_plan_scope_needs_sign_in_and_never_uses_api_key(self):
        network = Network().install(self)
        with self.assertRaisesRegex(ProviderError, "not signed in") as raised:
            providers.create("chatgpt", context(self.vault))
        self.assertTrue(raised.exception.sign_in_required)
        self.seed(scopes=["openid"])
        with self.assertRaisesRegex(ProviderError, "disabled") as raised:
            providers.create("chatgpt", context(self.vault))
        self.assertTrue(raised.exception.sign_in_required)
        self.assertFalse(providers.signed_in("chatgpt", context(self.vault)))
        self.assertIn("plan usage disabled", self.account.status())
        self.assertEqual(network.seen, [])

    def test_signed_in_account_is_usable(self):
        self.seed()
        self.assertTrue(self.account.signed_in())
        self.assertTrue(providers.signed_in("chatgpt", context(self.vault)))
        self.assertEqual(self.account.account(), {"client_id": "oaiapp_test", "email": "owner@example.test",
                                                  "issuer": ISSUER, "subject": "u1"})

    def test_live_token_does_not_refresh(self):
        self.seed()
        network = Network().install(self)
        self.assertEqual(self.account.access_token("oaiapp_test"), "access-secret")
        self.assertEqual(network.seen, [])

    def test_damaged_record_is_reported_and_sign_out_clears_it(self):
        self.vault.put("chatgpt", {"profiles": {"oaiapp_test": "invalid"}})
        with self.assertRaisesRegex(ProviderError, "invalid format"):
            self.account.account()
        self.assertFalse(self.account.signed_in())
        self.assertEqual(self.account.logout(), "Signed out of ChatGPT.")
        self.assertEqual(self.account.status(), "ChatGPT is not signed in.")

    def test_refresh_replaces_tokens_and_keeps_registration_and_scopes(self):
        self.seed(expires_at=0)
        replacement = token_set(access_token="new-access", refresh_token="new-refresh")
        replacement.pop("scope")
        network = Network(routes={f"POST {TOKEN_URL}": (200, replacement)}).install(self)
        self.assertEqual(self.account.access_token(), "new-access")
        form = network.seen[0].form()
        self.assertEqual(form, {"grant_type": "refresh_token", "client_id": "oaiapp_test",
                                "refresh_token": "refresh-secret", "resource": RESOURCE})
        saved = self.saved()
        self.assertEqual(saved["refresh_token"], "new-refresh")
        self.assertIn(DIRECT_SCOPE, saved["scopes"])
        self.assertEqual(saved["subject"], "u1")
        self.assertGreater(saved["expires_at"], time.time() + 3000)

    def test_refresh_response_may_omit_the_refresh_token(self):
        self.seed(expires_at=0)
        replacement = token_set(access_token="new-access")
        replacement.pop("refresh_token")
        Network(routes={f"POST {TOKEN_URL}": (200, replacement)}).install(self)
        self.assertEqual(self.account.access_token(), "new-access")
        self.assertEqual(self.saved()["refresh_token"], "refresh-secret")

    def test_refresh_is_serialized_between_processes(self):
        self.seed(expires_at=0)

        def slow_refresh(_seen):
            time.sleep(0.2)
            return 200, token_set(access_token="new")

        network = Network(routes={f"POST {TOKEN_URL}": slow_refresh}).install(self)
        accounts = [ChatGPTAccount(type(self.vault)(self.vault.directory, env={})) for _ in range(2)]
        results, errors = [], []

        def read(account):
            try:
                results.append(account.access_token())
            except Exception as error:  # noqa: BLE001 - reported below
                errors.append(error)

        threads = [threading.Thread(target=read, args=(account,)) for account in accounts]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(results, ["new", "new"])
        self.assertEqual(len(network.seen), 1)

    def test_terminal_refresh_error_clears_tokens_but_keeps_registration(self):
        self.seed(expires_at=0)
        Network(routes={f"POST {TOKEN_URL}": (400, {"error": "invalid_grant"})}).install(self)
        with self.assertRaises(ProviderError) as raised:
            self.account.access_token()
        self.assertTrue(raised.exception.sign_in_required)
        profile = self.saved()
        self.assertEqual(profile["subject"], "u1")
        self.assertFalse(any(key in profile for key in chatgpt.TOKEN_FIELDS))
        self.assertFalse(self.account.signed_in())

    def test_temporary_refresh_error_preserves_credentials(self):
        self.seed(expires_at=0)
        before = self.vault.get("chatgpt")
        Network(routes={f"POST {TOKEN_URL}": (503, {"error": {"code": "unavailable"}})}).install(self)
        with self.assertRaisesRegex(ProviderError, "HTTP 503") as raised:
            self.account.access_token()
        self.assertFalse(raised.exception.sign_in_required)
        self.assertEqual(self.vault.get("chatgpt"), before)

    def test_unauthorized_refresh_asks_for_sign_in(self):
        self.seed(expires_at=0)
        Network(routes={f"POST {TOKEN_URL}": (401, {"error": "unauthorized_client"})}).install(self)
        with self.assertRaises(ProviderError) as raised:
            self.account.access_token()
        self.assertTrue(raised.exception.sign_in_required)

    def test_unreachable_refresh_preserves_credentials(self):
        self.seed(expires_at=0)
        before = self.vault.get("chatgpt")
        Network(routes={f"POST {TOKEN_URL}": http.Unreachable()}).install(self)
        with self.assertRaisesRegex(ProviderError, "connect"):
            self.account.access_token()
        self.assertEqual(self.vault.get("chatgpt"), before)

    def test_invalid_replacement_does_not_destroy_existing_tokens(self):
        for invalid in (token_set(refresh_token=""), token_set(access_token=None), token_set(expires_in=0),
                        token_set(token_type="mac"), token_set(scope=7)):
            with self.subTest(invalid=invalid):
                self.seed(expires_at=0)
                before = self.vault.get("chatgpt")
                Network(routes={f"POST {TOKEN_URL}": (200, invalid)}).install(self)
                with self.assertRaises(ProviderError):
                    self.account.access_token()
                self.assertEqual(self.vault.get("chatgpt"), before)

    def test_refresh_that_drops_the_plan_scope_stops_plan_usage(self):
        self.seed(expires_at=0)
        Network(routes={f"POST {TOKEN_URL}": (200, token_set(scope="openid"))}).install(self)
        with self.assertRaisesRegex(ProviderError, "permission was removed") as raised:
            self.account.access_token()
        self.assertTrue(raised.exception.sign_in_required)

    def test_switched_account_cannot_continue_old_provider(self):
        self.seed()
        with self.assertRaisesRegex(ProviderError, "account changed"):
            self.account.access_token("oaiapp_another")

    def test_logout_revokes_and_preserves_account_mapping(self):
        self.seed()
        network = Network(routes={f"GET {METADATA_URL}": (200, METADATA),
                                  f"POST {REVOKE_URL}": (200, {})}).install(self)
        self.assertEqual(self.account.logout(), "Signed out of ChatGPT.")
        self.assertEqual(network.requests("POST", REVOKE_URL)[0].form(), {
            "token": "refresh-secret", "token_type_hint": "refresh_token", "client_id": "oaiapp_test"})
        self.assertIn("oaiapp_test", self.vault.get("chatgpt")["profiles"])
        with self.assertRaisesRegex(ProviderError, "not signed in"):
            self.account.access_token()

    def test_logout_retries_revocation_then_reports_it_unconfirmed(self):
        self.seed()
        network = Network(routes={f"GET {METADATA_URL}": (200, METADATA),
                                  f"POST {REVOKE_URL}": (503, {})}).install(self)
        with patch.object(chatgpt.time, "sleep") as sleep:
            self.assertIn("not confirmed", self.account.logout())
        self.assertEqual(len(network.requests("POST", REVOKE_URL)), 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertNotIn("refresh-secret", str(self.vault.get("chatgpt")))

    def test_offline_logout_clears_tokens_and_reports_unconfirmed_revocation(self):
        self.seed()
        Network(routes={f"GET {METADATA_URL}": http.Unreachable()}).install(self)
        self.assertIn("not confirmed", self.account.logout())
        self.assertNotIn("refresh-secret", str(self.vault.get("chatgpt")))
        self.assertFalse(self.account.signed_in())

    def test_models_lists_the_plans_listed_slugs(self):
        self.seed()
        Network(routes={f"GET {RESOURCE}/models": (200, {"models": [
            {"slug": "plan-model", "visibility": "list"}, {"slug": "hidden", "visibility": "hide"},
            {"slug": "other-model", "visibility": "list"}, "junk"]})}).install(self)
        self.assertEqual(self.account.models(), ["plan-model", "other-model"])

    def test_model_catalog_errors_keep_status_and_request_id(self):
        self.seed()
        Network(routes={f"GET {RESOURCE}/models": (
            403, {"error": {"code": "subscription_sharing_user_not_eligible"}}, {"x-request-id": "req_test"})}).install(self)
        with self.assertRaisesRegex(ProviderError, "unavailable for this account.*HTTP 403.*req_test"):
            self.account.models()

    # Signing in ------------------------------------------------------------------------------

    def browser(self, queries=None):
        """An on_url that answers on the loopback listener, as the browser would after sign-in."""
        captured = []

        def on_url(url):
            params = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
            captured.append(params)
            answers = queries(params) if queries else [
                {"state": "wrong-state", "code": "ignored"},
                {"state": params["state"], "code": "test-code", "client_id": "oaiapp_test"},
            ]
            thread = threading.Thread(target=self.call_back, args=(params["redirect_uri"], answers))
            thread.start()
            self.addCleanup(thread.join, 5)

        return on_url, captured

    @staticmethod
    def call_back(redirect, answers):
        for answer in answers:
            try:
                LOOPBACK.open(redirect + "?" + urlencode(answer), timeout=3).read()
            except HTTPError as error:
                error.close()
                continue
            except (URLError, OSError):
                break

    def sign_in_network(self, captured, *, subject="u1", key=KEY, tokens=None, on_exchange=None):
        def exchange(seen):
            if on_exchange:
                on_exchange()
            form = seen.form()
            token = id_token(nonce=captured[-1]["nonce"], aud=form["client_id"], sub=subject, key=key)
            return 200, token_set(id_token=token, **(tokens or {}))

        return Network(routes={f"POST {TOKEN_URL}": exchange, f"GET {METADATA_URL}": (200, METADATA),
                               f"GET {JWKS_URL}": (200, jwks())}).install(self)

    def test_login_validates_callback_pkce_and_identity_and_stores_issued_client(self):
        on_url, captured = self.browser()
        network = self.sign_in_network(captured)
        self.account.login(on_url, threading.Event(), timeout=5)
        self.assertEqual(len(captured), 1)
        params = captured[0]
        self.assertTrue(params["redirect_uri"].startswith("http://127.0.0.1:"))
        self.assertTrue(params["redirect_uri"].endswith("/auth/callback"))
        self.assertEqual((params["client_id"], params["agent_name_hint"]), ("dynamic_agent_client", "Veyra"))
        self.assertEqual((params["scope"], params["resource"]), (SCOPES, RESOURCE))
        self.assertEqual(params["code_challenge_method"], "S256")
        self.assertTrue(params["ext_agent_host_id"].startswith("urn:uuid:"))
        body = network.requests("POST", TOKEN_URL)[0].form()
        digest = hashlib.sha256(body["code_verifier"].encode()).digest()
        self.assertEqual(params["code_challenge"], base64.urlsafe_b64encode(digest).decode().rstrip("="))
        self.assertEqual((body["grant_type"], body["code"], body["client_id"]),
                         ("authorization_code", "test-code", "oaiapp_test"))
        self.assertEqual((body["redirect_uri"], body["resource"]), (params["redirect_uri"], RESOURCE))
        self.assertEqual(self.account.account()["subject"], "u1")
        self.assertEqual(self.account.access_token(), "access-secret")
        self.assertEqual(self.vault.get("chatgpt")["active_client_id"], "oaiapp_test")

    def test_login_link_never_contains_a_token(self):
        self.seed()
        on_url, captured = self.browser(lambda p: [{"state": p["state"], "code": "code"}])
        self.sign_in_network(captured)
        links = []
        self.account.login(lambda url: (links.append(url), on_url(url)), threading.Event(), timeout=5)
        self.assertEqual(len(links), 1)
        for secret in ("access-secret", "refresh-secret", "id-secret"):
            self.assertNotIn(secret, links[0])

    def test_cancelled_login_never_exchanges_or_saves_tokens(self):
        cancelled = threading.Event()
        network = Network().install(self)
        with self.assertRaisesRegex(ProviderError, "cancelled"):
            self.account.login(lambda _url: cancelled.set(), cancelled, timeout=3)
        self.assertEqual(network.seen, [])
        self.assertFalse(self.account.signed_in())

    def test_login_stops_promptly_when_cancelled_while_waiting(self):
        cancelled, errors = threading.Event(), []
        shown = threading.Event()

        def login():
            try:
                self.account.login(lambda _url: shown.set(), cancelled, timeout=30)
            except ProviderError as error:
                errors.append(str(error))

        thread = threading.Thread(target=login)
        thread.start()
        self.assertTrue(shown.wait(5))
        started = time.monotonic()
        cancelled.set()
        thread.join(5)
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(errors, ["ChatGPT sign-in cancelled."])

    def test_cancel_during_code_exchange_prevents_late_credentials_from_being_saved(self):
        cancelled = threading.Event()
        on_url, captured = self.browser()
        self.sign_in_network(captured, on_exchange=cancelled.set)
        with self.assertRaisesRegex(ProviderError, "cancelled"):
            self.account.login(on_url, cancelled, timeout=5)
        self.assertFalse(self.account.signed_in())

    def test_returning_login_reuses_host_client(self):
        self.seed()
        on_url, captured = self.browser(lambda p: [{"state": p["state"], "code": "code"}])
        self.sign_in_network(captured)
        self.account.login(on_url, threading.Event(), timeout=5)
        params = captured[0]
        self.assertEqual(params["client_id"], "oaiapp_test")
        self.assertEqual(params["ext_agent_host_id"], "urn:uuid:host")
        self.assertNotIn("agent_name_hint", params)
        self.assertNotIn("prompt", params)

    def test_login_after_sign_out_reuses_the_registration(self):
        self.seed()
        Network(routes={f"GET {METADATA_URL}": (200, METADATA), f"POST {REVOKE_URL}": (200, {})}).install(self)
        self.account.logout()
        self.assertFalse(self.account.signed_in())
        on_url, captured = self.browser(lambda p: [{"state": p["state"], "code": "code"}])
        self.sign_in_network(captured)
        self.account.login(on_url, threading.Event(), timeout=5)
        self.assertEqual(captured[0]["client_id"], "oaiapp_test")
        self.assertTrue(self.account.signed_in())

    def test_login_without_plan_permission_fails_and_next_login_asks_for_consent(self):
        on_url, captured = self.browser()
        self.sign_in_network(captured, tokens={"scope": "openid profile email offline_access"})
        with self.assertRaisesRegex(ProviderError, "plan usage wasn't allowed"):
            self.account.login(on_url, threading.Event(), timeout=5)
        self.assertFalse(self.account.signed_in())
        on_url, captured = self.browser(lambda p: [{"state": p["state"], "code": "code"}])
        self.sign_in_network(captured)
        self.account.login(on_url, threading.Event(), timeout=5)
        self.assertEqual(captured[0]["prompt"], "consent")
        self.assertTrue(self.account.signed_in())

    def test_failed_identity_does_not_replace_the_active_account(self):
        self.seed()
        on_url, captured = self.browser(lambda p: [{"state": p["state"], "code": "code"}])
        self.sign_in_network(captured, key=OTHER_KEY, tokens={"access_token": "new-access"})
        with self.assertRaisesRegex(ProviderError, "verification failed"):
            self.account.login(on_url, threading.Event(), timeout=5)
        self.assertEqual(self.account.access_token(), "access-secret")
        self.assertEqual(self.vault.get("chatgpt")["login_client_id"], "oaiapp_test")

    def test_different_callback_client_or_account_is_rejected(self):
        self.seed()
        for client, subject in (("other", "u1"), ("oaiapp_test", "someone-else")):
            with self.subTest(client=client, subject=subject):
                on_url, captured = self.browser(lambda p: [{"state": p["state"], "code": "code", "client_id": client}])
                self.sign_in_network(captured, subject=subject, tokens={"access_token": "intruder"})
                with self.assertRaises(ProviderError):
                    self.account.login(on_url, threading.Event(), timeout=5)
                self.assertEqual(self.account.account()["subject"], "u1")
                self.assertEqual(self.account.access_token(), "access-secret")

    def test_declined_oauth_does_not_exchange_or_replace_tokens(self):
        self.seed()
        on_url, _ = self.browser(lambda p: [{"state": p["state"], "error": "access_denied"}])
        network = Network().install(self)
        with self.assertRaisesRegex(ProviderError, "declined"):
            self.account.login(on_url, threading.Event(), timeout=5)
        self.assertEqual(network.seen, [])
        self.assertEqual(self.account.access_token(), "access-secret")

    def phone(self, pastes):
        """An on_url that signs in on another device: there the last page doesn't load, so the owner
        pastes its address. ``pastes(redirect, params)`` lists the texts pasted, in order; what
        each paste raised (or None) is recorded."""
        captured, outcomes = [], []

        def paste_all(redirect, params):
            for text in pastes(redirect, params):
                try:
                    self.account.enter_code(text)
                    outcomes.append(None)
                except ProviderError as error:
                    outcomes.append(str(error))

        def on_url(url):
            params = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
            captured.append(params)
            thread = threading.Thread(target=paste_all, args=(params["redirect_uri"], params))
            thread.start()
            self.addCleanup(thread.join, 5)

        return on_url, captured, outcomes

    def test_the_last_pages_address_pasted_from_another_device_finishes_sign_in(self):
        def pastes(redirect, params):
            address = redirect + "?" + urlencode({"code": "test-code", "state": params["state"],
                                                  "client_id": "oaiapp_test"})
            return ["  " + address.removeprefix("http://") + "\n"]  # Some address bars drop the scheme.

        on_url, captured, outcomes = self.phone(pastes)
        network = self.sign_in_network(captured)
        self.account.login(on_url, threading.Event(), timeout=5)
        self.assertEqual(outcomes, [None])
        body = network.requests("POST", TOKEN_URL)[0].form()
        self.assertEqual((body["code"], body["redirect_uri"]), ("test-code", captured[0]["redirect_uri"]))
        self.assertEqual(self.account.access_token(), "access-secret")
        with self.assertRaisesRegex(ProviderError, "No ChatGPT sign-in is waiting"):
            self.account.enter_code(captured[0]["redirect_uri"] + "?code=again&state=" + captured[0]["state"])

    def test_only_this_sign_ins_address_is_accepted(self):
        def pastes(redirect, params):
            port = urlsplit(redirect).port
            good = {"code": "test-code", "state": params["state"], "client_id": "oaiapp_test"}
            return [
                "nonsense",
                "https://chatgpt.com/",
                redirect.replace("/auth/callback", "/elsewhere") + "?" + urlencode(good),
                f"http://example.test:{port}/auth/callback?" + urlencode(good),
                redirect + "?" + urlencode({"state": params["state"]}),
                redirect + "?" + urlencode({**good, "state": "earlier-sign-in"}),
                redirect.replace(str(port), str(port + 1 if port < 65535 else port - 1)) + "?" + urlencode(good),
                redirect + "?" + urlencode(good),
            ]

        on_url, captured, outcomes = self.phone(pastes)
        network = self.sign_in_network(captured)
        self.account.login(on_url, threading.Event(), timeout=5)
        self.assertEqual(outcomes[:5], [chatgpt.NOT_AN_ADDRESS] * 5)
        for outcome in outcomes[5:7]:
            self.assertIn("belongs to a different ChatGPT sign-in", outcome)
        self.assertEqual(outcomes[7], None)
        self.assertEqual(len(network.requests("POST", TOKEN_URL)), 1)

    def test_a_declined_sign_in_on_another_device_saves_nothing(self):
        self.seed()
        on_url, _, outcomes = self.phone(lambda redirect, params: [
            redirect + "?" + urlencode({"state": params["state"], "error": "access_denied"})])
        network = Network().install(self)
        with self.assertRaisesRegex(ProviderError, "declined"):
            self.account.login(on_url, threading.Event(), timeout=5)
        self.assertEqual(outcomes, [None])
        self.assertEqual(network.seen, [])
        self.assertEqual(self.account.access_token(), "access-secret")

    def test_an_address_needs_a_sign_in_waiting_for_it(self):
        with self.assertRaisesRegex(ProviderError, "No ChatGPT sign-in is waiting"):
            self.account.enter_code("http://127.0.0.1:1455/auth/callback?code=x&state=y")
        self.assertEqual((ChatGPTAccount.code_shown_by, ChatGPTAccount.pastes), (None, "address"))

    def test_unanswered_login_times_out_without_creating_credentials(self):
        with self.assertRaisesRegex(ProviderError, "timed out"):
            self.account.login(lambda _url: None, threading.Event(), timeout=0)
        self.assertEqual(self.vault.get("chatgpt")["profiles"], {})


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.network = Network(routes={f"GET {METADATA_URL}": (200, METADATA),
                                       f"GET {JWKS_URL}": (200, jwks())}).install(self)

    def test_signed_id_token_checks_signature_issuer_audience_expiry_and_nonce(self):
        identity = chatgpt.verify_identity(id_token(), "oaiapp_test", "nonce")
        self.assertEqual(identity, {"issuer": ISSUER, "subject": "u1", "email": "owner@example.test"})
        for change in ({"iss": "https://attacker.test"}, {"aud": "another-client"}, {"exp": 1},
                       {"nonce": "wrong"}, {"sub": ""}, {"key": OTHER_KEY}, {"kid": "unknown"}):
            with self.subTest(change=change):
                with self.assertRaisesRegex(ProviderError, "verification failed"):
                    chatgpt.verify_identity(id_token(**change), "oaiapp_test", "nonce")

    def test_missing_or_garbled_token_is_rejected(self):
        for token in (None, "", "not-a-jwt"):
            with self.assertRaisesRegex(ProviderError, "verification failed"):
                chatgpt.verify_identity(token, "oaiapp_test", "nonce")

    def test_token_without_key_id_uses_the_only_key(self):
        self.assertEqual(chatgpt.verify_identity(id_token(kid=None), "oaiapp_test", "nonce")["subject"], "u1")

    def test_keys_must_come_from_the_issuer(self):
        for metadata in ({**METADATA, "issuer": "https://attacker.test"},
                         {**METADATA, "jwks_uri": "https://attacker.test/jwks"}):
            self.network.routes[f"GET {METADATA_URL}"] = (200, metadata)
            with self.assertRaisesRegex(ProviderError, "identity metadata"):
                chatgpt.verify_identity(id_token(), "oaiapp_test", "nonce")


if __name__ == "__main__":
    unittest.main()
