"""Fakes shared by the agent tests: services that never touch the network or a real login."""

import threading
from unittest import mock

import conversation
import providers
import providers.http
from providers import ProviderError, Reply, SUBSCRIPTIONS


class FakeProvider:
    images = True

    def __init__(self, name, replies, model):
        self.name, self.model = name, model
        self.replies = replies
        self.asked, self.reported = [], []
        self.searching = []      # the web_search flag of each request, in order
        self.forgotten = 0
        self.memory = []         # what the model remembers: ["user", text], ["assistant", text], ...
        self.choices = []        # the models it offers to switch to
        self.shown = []          # the images sent with each question: [(media type, base64 data), ...]

    def ask(self, instructions, text, *, web_search=False, images=()):
        self.asked.append(text)
        self.shown.append(list(images))
        self.searching.append(web_search)
        reply = self.next_reply()
        self.memory += [["user", text], ["assistant", reply.text]]
        return reply

    def report(self, instructions, results, *, web_search=False):
        self.reported.append(results)
        self.searching.append(web_search)
        reply = self.next_reply()
        self.memory += [["results", len(results)], ["assistant", reply.text]]
        return reply

    def forget(self):
        self.forgotten += 1
        self.memory = []

    def remember(self):
        return [list(item) for item in self.memory]

    def recall(self, history):
        self.memory = [list(item) for item in history]

    def models(self):
        return list(self.choices)

    def next_reply(self):
        reply = self.replies.pop(0) if self.replies else Reply("Done.", [])
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeAccount:
    def __init__(self, world, service):
        self.world, self.service = world, service

    def login(self, on_url, cancelled, timeout=300):
        self.world.logins.append(self.service)
        on_url(f"https://sign-in.example/{self.service}")
        finished = self.world.finish[self.service]
        while not finished.wait(0.01):
            if cancelled.is_set():
                raise ProviderError("Sign-in cancelled.")
        if self.world.login_error:
            raise ProviderError(self.world.login_error)
        self.world.signed[self.service] = True

    def logout(self):
        self.world.signed[self.service] = False
        self.world.logouts.append(self.service)
        return f"Signed out of {conversation.NAMES[self.service]}."

    def signed_in(self):
        return self.world.signed[self.service]

    def status(self):
        return "client-1 (selected): owner@example.test; plan usage enabled"

    def models(self):
        return ["gpt-plan-1", "gpt-plan-2"]


class FakeCodeAccount(FakeAccount):
    """Every subscription's sign-in: the owner pastes back what the last page gives, a code from
    Claude or Google, or for ChatGPT that page's address. ``world.finish`` stands for ChatGPT
    finishing on its own on the computer running Veyra."""
    GOOD_CODE = "good-code#state-1234"
    GOOD_ADDRESS = "http://127.0.0.1:1455/auth/callback?code=good&state=state-1234"

    def __init__(self, world, service):
        super().__init__(world, service)
        self.code_shown_by = {"claude": "Claude", "gemini_plan": "Google"}.get(service)
        self.pastes = "address" if service == "chatgpt" else "code"
        self.waiting = False

    def login(self, on_url, cancelled, timeout=300, on_step=None):
        self.waiting = True
        try:
            for text in self.world.steps if self.pastes == "code" else []:  # ChatGPT downloads no client.
                on_step(text)
            while not self.world.link_ready.wait(0.01):
                if cancelled.is_set():
                    raise ProviderError("Sign-in cancelled.")
            super().login(on_url, cancelled, timeout)
        finally:
            self.waiting = False

    def enter_code(self, text):
        self.world.codes.append(text)
        if not self.waiting:
            raise ProviderError(f"No {conversation.NAMES[self.service]} sign-in is waiting for a code.")
        good = self.GOOD_ADDRESS if self.pastes == "address" else self.GOOD_CODE
        if text.strip() != good:
            raise ProviderError(f"That isn't a {conversation.NAMES[self.service]} sign-in {self.pastes}.")
        self.world.finish[self.service].set()


class World:
    """Stands in for the providers package: which services are signed in, and what they reply."""

    def __init__(self):
        self.signed = {"chatgpt": False, "claude": False, "gemini_plan": False}
        self.finish = {"chatgpt": threading.Event(), "claude": threading.Event(), "gemini_plan": threading.Event()}
        self.replies = []
        self.created = []
        self.logins, self.logouts = [], []
        self.codes = []           # every sign-in code pasted, in order
        self.steps = []           # what a code sign-in reports before its link, as a download would
        self.link_ready = threading.Event()  # clear it to hold a code sign-in before its link
        self.link_ready.set()
        self.login_error = None
        self.create_error = None
        self.models = {"chatgpt": "gpt-plan-1", "claude": "sonnet", "gemini_plan": "gemini-plan",
                       "openai": "gpt-5.6", "anthropic": "claude-api", "gemini_api": "gemini-api"}

    def create(self, name, context):
        if self.create_error:
            raise self.create_error
        if name in SUBSCRIPTIONS and not self.signed[name]:
            raise ProviderError(f"{name} is not signed in.", sign_in_required=True)
        if name not in SUBSCRIPTIONS and not context.vault.api_key(name):
            raise ProviderError(f"Save your {name} key first.")
        provider = FakeProvider(name, self.replies, self.models[name])
        self.created.append(provider)
        return provider

    def signed_in(self, name, context):
        return self.signed[name] if name in SUBSCRIPTIONS else bool(context.vault.api_key(name))

    def account(self, name, context):
        return FakeCodeAccount(self, name)

    @property
    def provider(self):
        return self.created[-1]

    def patch(self):
        """Replace the real services. (patch.multiple can't be used: its own ``create`` flag
        would swallow the fake ``create``.)"""
        fakes = [mock.patch.object(providers, name, getattr(self, name)) for name in ("create", "signed_in", "account")]
        return Patches(fakes + [mock.patch.object(providers.http, "send", no_network)])


def no_network(*_args, **_kwargs):
    raise AssertionError("Agent tests must never reach the network.")


class Patches:
    def __init__(self, patchers):
        self.patchers = patchers

    def start(self):
        for patcher in self.patchers:
            patcher.start()

    def stop(self):
        for patcher in reversed(self.patchers):
            patcher.stop()


def wait_for(predicate, timeout=5):
    done = threading.Event()
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return True
        done.wait(0.01)
    raise AssertionError("Timed out waiting for the condition.")
