"""What Veyra does with each chat message.

The conversation owns the chosen service, background sign-ins and the command request waiting
for the owner. Setup phrases are handled here without a model; everything else goes to the
connected service, and commands it proposes run only after the owner approves them.

The owner can stop a request while it runs (``cancellation``): the model request or command in
progress ends at once, nothing more runs for it, and the model's conversation stays as it was.
"""

from dataclasses import dataclass, field
import threading
import uuid

import cancellation
from cancellation import Cancelled
import commands
import host_browser
from intents import parse_intent
import providers
from providers import ProviderError, SUBSCRIPTIONS
from vault import API_KEY_NAMES

NAMES = {"chatgpt": "ChatGPT", "claude": "Claude", "gemini_plan": "Gemini",
         "openai": "OpenAI", "anthropic": "Anthropic", "gemini_api": "Gemini"}
USING = {"chatgpt": "your ChatGPT subscription", "claude": "your Claude subscription",
         "gemini_plan": "your Gemini subscription", "openai": "the OpenAI API", "anthropic": "the Anthropic API",
         "gemini_api": "the Gemini API"}

INTRO = (
    "I'm Veyra. Choose how you'd like to connect:\n\n"
    "• Sign in with your ChatGPT subscription.\n"
    "• Sign in with your Claude subscription.\n"
    "• Sign in with your Gemini subscription (your Google account).\n"
    "• Use an API: save OPENAI_API_KEY for OpenAI, ANTHROPIC_API_KEY for Anthropic or GEMINI_API_KEY "
    "for Gemini in the private API key form, then choose that API.\n\n"
    "I'll choose the model for your selected service and tell you its name. "
    "Your sign-ins, API keys, and service choice are saved for future starts. "
    "You can also choose a service or add keys in Settings. "
    "I'll ask before running commands."
)
SETUP_HELP = (
    "Choose how you'd like to connect in Settings: the ChatGPT, Claude or Gemini subscription, "
    "or the OpenAI, Anthropic or Gemini API. For API access, add your key under Settings → API keys. "
    "You can also use the sign-in and private API key buttons below."
)


STOPPED = "Stopped. Veyra didn't finish that request; only what's shown above was done."
SEARCH_SETTING = "web_search"   # saved as true or false; on when never set
SEARCH_ON = ("Web search is on. When a question needs current information, the service searches the web "
             "itself, without asking first, and the reply lists its sources. Searches send your question's "
             "topic to the service, and the OpenAI, Anthropic and Gemini APIs bill each search.")
SEARCH_OFF = "Web search is off. Turn it back on in Settings or with /search on."
SEARCH_HELP = "Use /search on or /search off to change web search, or /search to check it."
SEARCH_WAITS = "Answer the pending command request first, then change web search."


@dataclass
class Approval:
    commands: list
    id: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass
class SignIn:
    """A subscription sign-in running in the background.

    ``code_shown_by`` is set when its link works on any device and the sign-in ends with a code
    that service's page shows (Claude, or Google for Gemini), which the owner pastes back. Otherwise
    the link only finishes in a browser on the computer running Veyra (ChatGPT). Until that link
    exists, ``step`` says what Veyra is doing, such as downloading the official client.
    """
    service: str
    open_browser: bool
    account: object = None
    code_shown_by: str | None = None
    url: str | None = None
    step: str | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)

    def instructions(self):
        return (f"Choose Continue with {NAMES[self.service]} below and sign in, in any browser, on any device. "
                f"{self.code_shown_by} then shows a code: paste it into the sign-in code box below.")


class Conversation:
    def __init__(self, *, post, settings, context, instructions, root,
                 open_browser=host_browser.open_sign_in, run_command=commands.run_command):
        self.post = post                    # post(text, role="assistant", kind="message", **fields)
        self.settings = settings            # remembers the chosen service across starts
        self.context = context              # providers.Context
        self.vault = context.vault
        self.instructions = instructions
        self.root = root
        self.open_browser = open_browser
        self.run_command = run_command
        self.lock = threading.RLock()
        self.choice = None                  # the service the owner chose
        self.provider = None                # that service, once connected
        self.shown_model = None
        self.api_key = None                 # the key an API provider was built with
        self.pending = None                 # Approval waiting for the owner
        self.sign_ins = {}                  # service -> SignIn
        # Offer the service's own web search: on unless the owner turned it off.
        self.searching = settings.setting(SEARCH_SETTING, True) is not False
        self.status = {}
        self.changed()

    # What the web page shows -------------------------------------------------------------

    def changed(self):
        """Publish a fresh status snapshot; the web server reads it without taking the lock."""
        sign_in = self.sign_ins.get(self.choice)
        self.status = {
            "provider": self.choice, "model": self.provider.model if self.provider else None,
            "connected": self.provider is not None, "sign_in_url": sign_in.url if sign_in else None,
            "code_shown_by": sign_in.code_shown_by if sign_in else None,
            "approval_id": self.pending.id if self.pending else None,
            "web_search": self.web_search(),
        }

    def describe(self):
        if self.provider is None:
            return SETUP_HELP
        return f"I'm using {USING[self.provider.name]}. Model in use: {self.provider.model}."

    # Starting and handling messages ------------------------------------------------------

    def start(self):
        """Greet the owner and reconnect the remembered service, without opening a browser."""
        with self.lock:
            self.post(INTRO, kind="setup")
            self.choice = providers.parse_choice(self.settings.setting("provider"))
            self.changed()
            if self.choice is None:
                return
            try:
                self.reconnect()
            except ProviderError as error:
                self.post(str(error), kind="error")
                if self.choice in API_KEY_NAMES and not self.vault.api_key(self.choice):
                    self.request_key(self.choice)

    def reconnect(self):
        try:
            self.connect(self.choice)
        except ProviderError as error:
            if self.choice not in SUBSCRIPTIONS or not error.sign_in_required:
                raise
            self.sign_in(self.choice, open_browser=False)

    def handle(self, text, approval_id=None):
        job = cancellation.current()
        with self.lock:
            try:
                job.check()  # Stopped while it waited its turn: don't start it.
                self.respond(text, approval_id)
            except Cancelled:
                self.post(STOPPED, role="system")
            except ProviderError as error:
                if job.cancelled:  # The service failed because its request was stopped.
                    self.post(STOPPED, role="system")
                else:
                    self.report(error)

    def respond(self, text, approval_id):
        if self.vault.contains_secret(text):
            return self.request_key()
        words = text.lower().split()
        if words[:1] == ["/search"]:
            return self.search_setting(words[1:])
        action, service = parse_intent(text)
        if action in ("approve", "deny"):
            return self.answer(action == "approve", approval_id)
        if action == "logout":
            return self.logout(service)
        if action == "subscriptions":
            return self.post("Choose Continue with ChatGPT, Continue with Claude or Continue with Gemini below, "
                             "or choose a subscription in Settings.", kind="setup")
        if action == "sign_in":
            return self.sign_in(service)
        if action == "keys":
            return self.request_key(service)
        if action == "status":
            searching = "" if self.provider is None else " Web search is on." if self.web_search() else " Web search is off."
            return self.post(self.describe() + searching)
        if action == "use":
            return self.use(service)
        if action == "intro":
            return self.post(INTRO, kind="setup")
        if action == "unknown_service":
            return self.post("You can use your ChatGPT, Claude or Gemini subscription, or the OpenAI, "
                             "Anthropic or Gemini API.")
        if action == "account":
            return self.post(providers.account("chatgpt", self.context).status())
        if action == "models":
            return self.post("Available ChatGPT models:\n" + "\n".join(providers.account("chatgpt", self.context).models()))
        return self.ask(text)

    def report(self, error):
        """Show a service error; a subscription that is no longer signed in returns to setup."""
        name = self.provider.name if self.provider else None
        if error.sign_in_required and name in SUBSCRIPTIONS and not self.signed_in(name):
            self.disconnect()
            return self.post(f"{NAMES[name]} is disconnected.\n\n{SETUP_HELP}", kind="setup")
        self.post(str(error), kind="error")

    # Talking to the model ----------------------------------------------------------------

    def ask(self, text):
        if self.pending:
            return self.post("Approve or deny the pending commands first, or select another provider to cancel them.")
        if self.provider is None and self.choice and self.choice not in self.sign_ins and self.signed_in(self.choice):
            # The remembered service failed at startup (often: no network yet). Its sign-in is
            # still saved, so retry it instead of starting a new sign-in.
            self.connect(self.choice)
        if self.provider is None:
            return self.post(self.describe(), kind="setup")
        if self.provider.name in API_KEY_NAMES and self.vault.api_key(self.provider.name) != self.api_key:
            self.connect(self.provider.name)  # The owner saved a new key.
        self.show(self.provider.ask(self.instructions, text, web_search=self.web_search()))

    def answer(self, approved, approval_id):
        if not self.pending or approval_id != self.pending.id:
            return self.post("That approval is no longer active. Review the current command request.")
        approval, self.pending = self.pending, None  # Consumed before running: never twice.
        self.changed()
        if not approved:
            self.provider.forget()
            return self.post("Command request denied. No commands were run.")
        results = []
        for command in approval.commands:
            self.post("$ " + command, role="tool", kind="command")
            result = self.run_command(command, cwd=self.root)
            result.stdout, result.stderr = self.vault.redact(result.stdout), self.vault.redact(result.stderr)
            results.append(result)
            self.post(commands.describe(result), role="tool", kind="output")
            cancellation.current().check()  # Stopped: the rest don't run, and the model isn't told.
        self.show(self.provider.report(self.instructions, results, web_search=self.web_search()))

    def show(self, reply):
        if self.provider.model != self.shown_model:
            # Claude Code reports the model an alias such as "sonnet" resolved to.
            self.shown_model = self.provider.model
            self.changed()
            self.post(self.describe())
        search = reply.search.event() if reply.search else None
        text = reply.text or ("" if reply.commands else "(No text response.)")
        if text or search:
            # What the service searched travels with the reply, so the page lists it underneath.
            self.post(text, **({"search": search} if search else {}))
        if reply.commands:
            self.pending = Approval(list(reply.commands))
            self.changed()
            self.post("Veyra wants to run these commands:\n\n" + "\n".join("$ " + c for c in reply.commands),
                      kind="approval", approval_id=self.pending.id, commands=self.pending.commands)

    # Web search --------------------------------------------------------------------------

    def web_search(self):
        return self.searching

    def search_setting(self, words):
        """/search shows the setting; /search on and /search off change it."""
        if words not in ([], ["on"], ["off"]):
            return self.post(SEARCH_HELP)
        wanted = self.searching if not words else words == ["on"]
        if wanted == self.searching:
            return self.post(SEARCH_ON if wanted else SEARCH_OFF)
        if self.pending:
            return self.post(SEARCH_WAITS)
        self.change_search(wanted)
        message = SEARCH_ON if wanted else SEARCH_OFF
        if self.provider is not None:
            message += (" The model starts a new conversation with your next message. "
                        "Earlier messages stay in this chat, but the model won't see them.")
        self.post(message)

    def switch_search(self, wanted):
        """The Settings switch: the change /search on or /search off makes, without a chat message.
        Returns why it can't change now, or None once web search is as ``wanted``."""
        with self.lock:
            if wanted != self.searching and self.pending:
                return SEARCH_WAITS
            self.change_search(wanted)
            return None

    def change_search(self, wanted):
        if wanted == self.searching:
            return
        self.settings.set_setting(SEARCH_SETTING, wanted)
        self.searching = wanted
        self.changed()
        if self.provider is not None:
            # The model is offered different tools from now on, so its conversation starts over.
            self.provider.forget()

    # Choosing a service ------------------------------------------------------------------

    def signed_in(self, name):
        try:
            return providers.signed_in(name, self.context)
        except ProviderError:
            return False

    def use(self, name):
        if name in SUBSCRIPTIONS and not self.signed_in(name):
            return self.sign_in(name)
        if name in API_KEY_NAMES and not self.vault.api_key(name):
            return self.request_key(name)
        self.connect(name)

    def connect(self, name):
        """Switch to a service. Nothing changes if it can't be created."""
        provider = providers.create(name, self.context)
        self.settings.set_setting("provider", name)
        self.choice, self.provider, self.pending = name, provider, None
        self.shown_model = provider.model
        self.api_key = self.vault.api_key(name) if name in API_KEY_NAMES else None
        self.changed()
        self.post(self.describe())

    def choose(self, name):
        """Remember a subscription choice before its sign-in finishes; API billing is never implied."""
        self.settings.set_setting("provider", name)
        self.choice, self.provider, self.pending, self.api_key = name, None, None, None
        self.changed()

    def disconnect(self):
        self.settings.delete_setting("provider")
        self.choice, self.provider, self.pending, self.api_key = None, None, None, None
        self.changed()

    def request_key(self, service=None):
        name = NAMES.get(service) if service in API_KEY_NAMES else None
        text = (f"Add your {name} API key with the private form below, then ask me to use the {name} API."
                if name else "Choose OpenAI, Anthropic or Gemini in the private API key form below. "
                "OpenAI uses OPENAI_API_KEY, Anthropic uses ANTHROPIC_API_KEY and Gemini uses GEMINI_API_KEY.")
        self.post(text + " You can also open this form from Settings → API keys.", kind="key_request",
                  provider=service if name else None)

    # Subscription sign-in ----------------------------------------------------------------

    def sign_in(self, service, open_browser=True):
        account = providers.account(service, self.context)
        self.choose(service)
        current = self.sign_ins.get(service)
        if current:
            current.open_browser = current.open_browser or open_browser
            if current.code_shown_by:
                self.post(current.instructions(), kind="sign_in")
            elif open_browser and current.url:
                self.open_link(service, current.url)
            else:
                self.post(f"{NAMES[service]} sign-in is being prepared on the computer running Veyra.")
            return
        missing = getattr(account, "missing_client", lambda: None)()
        attempt = self.sign_ins[service] = SignIn(service, open_browser, account,
                                                  getattr(account, "code_shown_by", None))
        if attempt.code_shown_by:
            attempt.step = f"Downloading {missing}…" if missing else f"Preparing {NAMES[service]} sign-in…"
        self.changed()
        download = (f" First Veyra downloads {missing}, the official {NAMES[service]} client, so the link "
                    "takes a minute or two to appear." if missing else "")
        if attempt.code_shown_by:
            self.post(attempt.instructions() + download + " Your login will be saved for later starts.",
                      kind="sign_in")
        else:
            self.post(f"Continue with {NAMES[service]} to open sign-in on the computer running Veyra. "
                      "Your login will be saved for later starts.")
        threading.Thread(target=self.finish_sign_in, args=(account, attempt), daemon=True).start()

    def enter_sign_in_code(self, text):
        """Pass a code the owner pasted to the sign-in waiting for one, the chosen service's first.

        The code never enters the chat. ProviderError says what's wrong with it.
        """
        # Not under the lock: the worker may hold it through a long reply. A snapshot is enough.
        waiting = [attempt for attempt in list(self.sign_ins.values())
                   if attempt.code_shown_by and attempt.url and not attempt.cancelled.is_set()]
        waiting.sort(key=lambda attempt: attempt.service != self.choice)
        if not waiting:
            raise ProviderError("No sign-in is waiting for a code. Choose Continue with a subscription to start one.")
        waiting[0].account.enter_code(text)
        self.post(f"Finishing {NAMES[waiting[0].service]} sign-in…", role="system", kind="notice")

    def finish_sign_in(self, account, attempt):
        def link(url):
            self.sign_in_link(attempt, url)

        def step(text):
            attempt.step = text  # Read live by sign_in_step(): no lock, so a download never waits.

        try:
            if attempt.code_shown_by:
                account.login(link, attempt.cancelled, on_step=step)
            else:
                account.login(link, attempt.cancelled)
        except ProviderError as error:
            with self.lock:
                if self.end_sign_in(attempt):
                    self.post(str(error), kind="error")
            return
        with self.lock:
            if not self.end_sign_in(attempt):
                return
            if self.choice != attempt.service:
                return self.post(f"Your {NAMES[attempt.service]} subscription is connected. "
                                 "You can ask me to use it whenever you want.")
            try:
                self.connect(attempt.service)
            except ProviderError as error:
                self.post(str(error), kind="error")

    def sign_in_link(self, attempt, url):
        with self.lock:
            if attempt.cancelled.is_set() or self.sign_ins.get(attempt.service) is not attempt:
                return
            attempt.url, attempt.step = url, None
            self.changed()
            # A link that works anywhere is shown in the page instead: the owner may be on a phone.
            if attempt.open_browser and self.choice == attempt.service and not attempt.code_shown_by:
                self.open_link(attempt.service, url)

    def sign_in_step(self):
        """What the chosen service's sign-in is doing before its link exists, or None.

        Read live rather than published with the status: a download changes it many times a
        second, and the sign-in thread mustn't wait for the lock a long reply may hold.
        """
        attempt = self.sign_ins.get(self.choice)
        if attempt is None or attempt.url or attempt.cancelled.is_set():
            return None
        return attempt.step

    def end_sign_in(self, attempt):
        """Forget a finished sign-in. False if it was cancelled, so its outcome is ignored."""
        if self.sign_ins.get(attempt.service) is attempt:
            del self.sign_ins[attempt.service]
            self.changed()
        return not attempt.cancelled.is_set()

    def open_link(self, service, url):
        if self.open_browser(url):
            self.post(f"I opened {NAMES[service]} sign-in in a browser on the computer running Veyra. "
                      "Finish signing in there.")
        else:
            self.post(f"I couldn't open a browser on the computer running Veyra. Open Veyra on that "
                      f"computer and use its {NAMES[service]} sign-in link.", kind="error")

    def logout(self, service=None):
        """Sign out of one subscription, or disconnect whatever is in use."""
        target = service or self.choice
        for name in list(self.sign_ins):
            if service in (None, name):
                self.sign_ins.pop(name).cancelled.set()
        leaving = service is None or service == self.choice
        if leaving:
            self.disconnect()
        try:
            message = (providers.account(target, self.context).logout() if target in SUBSCRIPTIONS
                       else "Veyra is disconnected.")
        except ProviderError as error:
            self.post(str(error), kind="error")
            message = "Sign-out could not be fully confirmed."
        if leaving:
            self.post(message + "\n\n" + SETUP_HELP, kind="setup")
        else:
            self.post(message + "\n\n" + self.describe())
