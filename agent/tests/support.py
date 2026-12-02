"""Fakes shared by the agent tests: services that never touch the network or a real login."""

import threading
from unittest import mock

import conversation
import providers
import providers.http
from providers import ProviderError, Reply, SUBSCRIPTIONS


class FakeProvider:
    def __init__(self, name, replies, model):
        self.name, self.model = name, model
        self.replies = replies
        self.asked, self.reported = [], []
        self.searching = []      # the web_search flag of each request, in order
        self.forgotten = 0

    def ask(self, instructions, text, *, web_search=False):
        self.asked.append(text)
        self.searching.append(web_search)
        return self.next_reply()

    def report(self, instructions, results, *, web_search=False):
        self.reported.append(results)
        self.searching.append(web_search)
        return self.next_reply()

    def forget(self):
        self.forgotten += 1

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


class World:
    """Stands in for the providers package: which services are signed in, and what they reply."""

    def __init__(self):
        self.signed = {"chatgpt": False, "claude": False}
        self.finish = {"chatgpt": threading.Event(), "claude": threading.Event()}
        self.replies = []
        self.created = []
        self.logins, self.logouts = [], []
        self.login_error = None
        self.create_error = None
        self.models = {"chatgpt": "gpt-plan-1", "claude": "sonnet", "openai": "gpt-5.6", "anthropic": "claude-api"}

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
        return FakeAccount(self, name)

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
