"""What Veyra does with each chat message.

The conversation owns the chosen service, background sign-ins and the command request waiting
for the owner. Setup phrases are handled here without a model; everything else goes to the
connected service, and commands it proposes run only after the owner approves them.

The owner can stop a request while it runs (``cancellation``): the model request or command in
progress ends at once, nothing more runs for it, and the model's conversation stays as it was.

Each chat has its own memory with the model, saved with the chat (``store.memory``), so the model
picks a chat up where it left off, after a restart too. The memory belongs to the service and the
web search setting it was made with; with any other, the model starts that chat afresh. Each
question the model saw is marked with how much the model remembered before it, so editing that
question, or asking for a new reply to it, rewinds the model to that point.
"""

from dataclasses import dataclass, field, replace
import threading
import uuid

import cancellation
from cancellation import Cancelled
import commands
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
MEMORY_FORMAT = 1               # what a saved chat memory looks like; any other starts afresh
SEARCH_SETTING = "web_search"   # saved as true or false; on when never set
MODEL_SETTING = "models"        # {service: the model chosen on the page}; the service's default when unset
MODEL_VARIABLES = {"chatgpt": "CHATGPT_MODEL", "claude": "CLAUDE_SUBSCRIPTION_MODEL",
                   "gemini_plan": "GEMINI_SUBSCRIPTION_MODEL", "openai": "OPENAI_MODEL",
                   "anthropic": "ANTHROPIC_MODEL", "gemini_api": "GEMINI_MODEL"}
SEARCH_ON = ("Web search is on. When a question needs current information, the service searches the web "
             "itself, without asking first, and the reply lists its sources. Searches send your question's "
             "topic to the service, and the OpenAI, Anthropic and Gemini APIs bill each search.")
SEARCH_OFF = "Web search is off. Turn it back on in Settings or with /search on."
SEARCH_HELP = "Use /search on or /search off to change web search, or /search to check it."
SEARCH_WAITS = "Answer the pending command request first, then change web search."


@dataclass
class Approval:
    commands: list
    chat: int | None = None       # the chat it was asked in
    id: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass
class SignIn:
    """A subscription sign-in running in the background. Its link works in any browser, on any
    device, and Veyra never opens a browser itself.

    The owner finishes by pasting something back (``pastes``): the code the service's page shows
    (``code_shown_by``: Claude, or Google for Gemini), or for ChatGPT the address of its last page,
    which returns to the computer running Veyra. There ChatGPT finishes on its own; on another
    device that page doesn't load, so its address is pasted instead. Until the link exists,
    ``step`` says what Veyra is doing, such as downloading the official client.
    """
    service: str
    account: object = None
    code_shown_by: str | None = None
    pastes: str = "code"
    url: str | None = None
    step: str | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)

    def instructions(self):
        start = f"Choose Continue with {NAMES[self.service]} below and sign in, in any browser, on any device. "
        if self.pastes == "address":
            return (start + "On the computer running Veyra, sign-in then finishes on its own. Anywhere else the "
                    "last page won't load: copy its address and paste it into the box below.")
        return start + f"{self.code_shown_by} then shows a code: paste it into the sign-in code box below."


class Conversation:
    def __init__(self, *, post, settings, context, instructions, root, run_command=commands.run_command,
                 notify=lambda: None):
        self.post = post                    # post(text, role="assistant", kind="message", **fields) -> entry id
        self.settings = settings            # the Store: the chosen service, and each chat's memory
        self.notify = notify                # called whenever the status changes
        self.context = context              # providers.Context
        self.vault = context.vault
        self.instructions = instructions
        self.root = root
        self.run_command = run_command
        self.lock = threading.RLock()
        self.choice = None                  # the service the owner chose
        self.provider = None                # that service, once connected
        self.shown_model = None
        self.api_key = None                 # the key an API provider was built with
        self.pending = None                 # Approval waiting for the owner
        self.chat = None                    # the chat whose memory the model holds now
        self.marks = {}                     # that chat's questions: entry id (str) -> memory length before it
        self.sign_ins = {}                  # service -> SignIn
        # Offer the service's own web search: on unless the owner turned it off.
        self.searching = settings.setting(SEARCH_SETTING, True) is not False
        # Auto-approve runs each new command request without asking. It is never saved: every start of
        # Veyra (every new version) begins with it off.
        self.auto_approving = False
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
            "pastes": sign_in.pastes if sign_in else None,
            "approval_id": self.pending.id if self.pending else None,
            "approval_chat": self.pending.chat if self.pending else None,
            "web_search": self.web_search(),
            "auto_approve": self.auto_approving,
            "images": bool(getattr(self.provider, "images", False)) if self.provider else None,
        }
        self.notify()

    def describe(self):
        if self.provider is None:
            return SETUP_HELP
        return f"I'm using {USING[self.provider.name]}. Model in use: {self.provider.model}."

    # Starting and handling messages ------------------------------------------------------

    def start(self, chat=None):
        """Reconnect the remembered service, holding ``chat``'s memory. The chat page greets the
        owner itself, so nothing is posted unless something goes wrong."""
        with self.lock:
            self.chat = chat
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
            self.connect(self.choice, announce=False)
        except ProviderError as error:
            if self.choice not in SUBSCRIPTIONS or not error.sign_in_required:
                raise
            self.sign_in(self.choice)

    def handle(self, text, approval_id=None, chat=None, entry=None, rewind=None, images=()):
        """Answer one message: ``entry`` is its id in ``chat``. ``rewind`` is the id of the question
        it replaces (an edit, or a new reply to the same question): the model forgets from there.
        ``images`` are (media type, base64 data) pairs sent with it."""
        job = cancellation.current()
        with self.lock:
            try:
                self.enter(chat)
                if rewind is not None:
                    self.rewind(rewind)
                job.check()  # Stopped while it waited its turn: don't start it.
                self.respond(text, approval_id, entry, images)
            except Cancelled:
                self.post(STOPPED, role="system")
            except ProviderError as error:
                if job.cancelled:  # The service failed because its request was stopped.
                    self.post(STOPPED, role="system")
                else:
                    self.report(error)

    def respond(self, text, approval_id, entry=None, images=()):
        if self.vault.contains_secret(text):
            return self.request_key()
        if images:  # A message with images is always a question for the model.
            return self.ask(text, entry, images)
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
        return self.ask(text, entry, images)

    def report(self, error):
        """Show a service error; a subscription that is no longer signed in returns to setup."""
        name = self.provider.name if self.provider else None
        if error.sign_in_required and name in SUBSCRIPTIONS and not self.signed_in(name):
            self.disconnect()
            return self.post(f"{NAMES[name]} is disconnected.\n\n{SETUP_HELP}", kind="setup")
        self.post(str(error), kind="error")

    # Each chat's memory ------------------------------------------------------------------

    def enter(self, chat):
        """Hold ``chat``'s memory, if the model doesn't already."""
        if chat is None or chat == self.chat:
            return
        self.chat = chat
        self.load_memory()

    def load_memory(self):
        """Give the model the current chat's saved memory, if it was made with this service and
        this web search setting; otherwise the model starts this chat afresh."""
        self.marks = {}
        if self.provider is None:
            return
        memory = self.settings.memory(self.chat) if self.chat is not None else None
        if (isinstance(memory, dict) and memory.get("format") == MEMORY_FORMAT
                and memory.get("provider") == self.provider.name and memory.get("web_search") == self.searching
                and memory.get("model") == self.chosen_model(self.provider.name)
                and isinstance(memory.get("history"), list) and isinstance(memory.get("marks"), dict)):
            self.provider.recall(memory["history"])
            self.marks = dict(memory["marks"])
        elif self.provider.remember():
            self.provider.forget()

    def save_memory(self):
        if self.provider is None or self.chat is None:
            return
        self.settings.set_memory(self.chat, {
            "format": MEMORY_FORMAT, "provider": self.provider.name, "web_search": self.searching,
            "model": self.chosen_model(self.provider.name), "history": self.provider.remember(), "marks": self.marks})

    def editable(self):
        """The ids of the current chat's questions that can be edited or asked again."""
        return sorted(int(entry) for entry in self.marks)

    def rewind(self, entry):
        """Forget the current chat from question ``entry`` on, and any command request after it."""
        mark = self.marks.get(str(entry))
        if self.provider is not None and mark is not None:
            self.provider.recall(self.provider.remember()[:mark])
        self.marks = {key: value for key, value in self.marks.items() if int(key) < entry}
        if self.pending and self.pending.chat == self.chat:
            self.pending = None
            self.changed()
        self.save_memory()

    # Talking to the model ----------------------------------------------------------------

    def ask(self, text, entry=None, images=()):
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
        if entry is not None:
            self.marks[str(entry)] = len(self.provider.remember())
        try:
            reply = self.provider.ask(self.instructions, text, web_search=self.web_search(),
                                      **({"images": list(images)} if images else {}))
        except BaseException:
            # The model kept nothing of a question that failed or was stopped, so it can be asked again.
            self.save_memory()
            raise
        self.carry_on(reply)

    def answer(self, approved, approval_id):
        if not self.pending or approval_id != self.pending.id:
            return self.post("That approval is no longer active. Review the current command request.")
        approval, self.pending = self.pending, None  # Consumed before running: never twice.
        self.changed()
        if not approved:
            # The model forgets the question that led to the commands, and nothing before it.
            question = max((int(entry) for entry in self.marks), default=None)
            if question is None:
                self.provider.forget()
            else:
                self.provider.recall(self.provider.remember()[:self.marks[str(question)]])
            self.save_memory()
            return self.post("Command request denied. No commands were run.")
        self.carry_on(self.provider.report(self.instructions, self.execute(approval.commands),
                                           web_search=self.web_search()))

    def execute(self, approved):
        """Run approved commands in turn and return their results."""
        results = []
        for command in approved:
            cancellation.current().check()  # Stopped: the rest don't run, and the model isn't told.
            self.post("$ " + command, role="tool", kind="command")
            result = self.run_command(command, cwd=self.root)
            result.stdout, result.stderr = self.vault.redact(result.stdout), self.vault.redact(result.stderr)
            results.append(result)
            self.post(commands.describe(result), role="tool", kind="output")
        cancellation.current().check()
        return results

    def carry_on(self, reply):
        """Show a reply. While auto-approve runs what each one asks for, report the results to the
        model and show what it says next, until a reply asks for nothing (or waits for the owner)."""
        while to_run := self.show(reply):
            reply = self.provider.report(self.instructions, self.execute(to_run), web_search=self.web_search())

    def set_auto_approve(self, wanted):
        """Settings → Auto-approve. It applies to the next command request: one already waiting still
        waits for the owner. Safe while Veyra works, which reads it as each reply arrives."""
        self.auto_approving = bool(wanted)
        self.status = {**self.status, "auto_approve": self.auto_approving}
        self.notify()

    def show(self, reply):
        """Post a reply. Returns the commands it asks for when auto-approve runs them at once;
        otherwise they wait for the owner's answer and this returns nothing."""
        if self.provider.model != self.shown_model:
            # Claude Code reports the model an alias such as "sonnet" resolved to.
            self.shown_model = self.provider.model
            self.changed()
            self.post(self.describe())
        self.save_memory()
        search = reply.search.event() if reply.search else None
        text = reply.text or ("" if reply.commands else "(No text response.)")
        if text or search:
            # What the service searched travels with the reply, so the page lists it underneath.
            self.post(text, **({"search": search} if search else {}))
        if reply.commands and self.auto_approving:
            # Recorded like any request, so the chat shows what ran and why.
            self.post("Auto-approve ran these commands:\n\n" + "\n".join("$ " + c for c in reply.commands),
                      kind="approval", auto=True, commands=list(reply.commands))
            return list(reply.commands)
        if reply.commands:
            self.pending = Approval(list(reply.commands), self.chat)
            self.changed()
            self.post("Veyra wants to run these commands:\n\n" + "\n".join("$ " + c for c in reply.commands),
                      kind="approval", approval_id=self.pending.id, commands=self.pending.commands)
        return None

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
            self.marks = {}
            self.save_memory()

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

    def connect(self, name, announce=True):
        """Switch to a service, holding the current chat's memory if it was made with it. Nothing
        changes if the service can't be created."""
        try:
            provider = providers.create(name, self.context_for(name))
        except ProviderError as error:
            if error.sign_in_required or not self.chosen_model(name):
                raise
            # The model chosen earlier isn't offered any more: use the service's own choice.
            self.forget_model(name)
            provider = providers.create(name, self.context_for(name))
        self.settings.set_setting("provider", name)
        self.choice, self.provider, self.pending = name, provider, None
        self.shown_model = provider.model
        self.api_key = self.vault.api_key(name) if name in API_KEY_NAMES else None
        self.load_memory()
        self.changed()
        if announce:
            self.post(self.describe())

    # Choosing a model -------------------------------------------------------------------

    def chosen_model(self, name):
        models = self.settings.setting(MODEL_SETTING)
        model = models.get(name) if isinstance(models, dict) else None
        return model if isinstance(model, str) and model else None

    def forget_model(self, name):
        models = self.settings.setting(MODEL_SETTING)
        if isinstance(models, dict) and name in models:
            self.settings.set_setting(MODEL_SETTING, {key: value for key, value in models.items() if key != name})

    def context_for(self, name, model=None):
        """The context a service is made with: the model chosen on the page, if any, stands in for
        the model its environment variable would name."""
        model = model or self.chosen_model(name)
        return replace(self.context, env={**self.context.env, MODEL_VARIABLES[name]: model}) if model else self.context

    def models(self):
        """The models the service in use can switch to, and the one it uses."""
        provider = self.provider
        if provider is None:
            return {"provider": self.choice, "model": None, "models": []}
        return {"provider": provider.name, "model": provider.model, "chosen": self.chosen_model(provider.name),
                "models": provider.models()}

    def switch_model(self, model):
        """The page's model choice, for every chat. Like a web search change, the open chat's model
        starts afresh, since one model's memory can't be handed to another. Returns why it can't
        change now, or None once the service uses ``model``. Raises ProviderError."""
        with self.lock:
            provider = self.provider
            if provider is None:
                return "Choose a service first, then its model."
            if self.pending:
                return "Answer the command request first, then change the model."
            if model == (self.chosen_model(provider.name) or provider.model):
                return None
            if model not in provider.models():
                raise ProviderError(f"{NAMES[provider.name]} doesn't offer {model} here. Choose one of the listed models.")
            changed = providers.create(provider.name, self.context_for(provider.name, model))
            models = self.settings.setting(MODEL_SETTING)
            self.settings.set_setting(MODEL_SETTING, {**(models if isinstance(models, dict) else {}), provider.name: model})
            self.provider, self.shown_model, self.marks = changed, changed.model, {}
            self.save_memory()
            self.changed()
            return None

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

    def sign_in(self, service):
        account = providers.account(service, self.context)
        self.choose(service)
        current = self.sign_ins.get(service)
        if current:
            self.post(current.instructions(), kind="sign_in")
            return
        missing = getattr(account, "missing_client", lambda: None)()
        attempt = self.sign_ins[service] = SignIn(service, account, getattr(account, "code_shown_by", None),
                                                  getattr(account, "pastes", "code"))
        attempt.step = f"Downloading {missing}…" if missing else f"Preparing {NAMES[service]} sign-in…"
        self.changed()
        download = (f" First Veyra downloads {missing}, the official {NAMES[service]} client, so the link "
                    "takes a minute or two to appear." if missing else "")
        self.post(attempt.instructions() + download + " Your login will be saved for later starts.", kind="sign_in")
        threading.Thread(target=self.finish_sign_in, args=(account, attempt), daemon=True).start()

    def enter_sign_in_code(self, text):
        """Pass what the owner pasted (a code, or ChatGPT's last address) to the sign-in waiting
        for it: one that takes that kind of paste first, then the chosen service's.

        It never enters the chat. ProviderError says what's wrong with it.
        """
        # Not under the lock: the worker may hold it through a long reply. A snapshot is enough.
        waiting = [attempt for attempt in list(self.sign_ins.values())
                   if attempt.url and not attempt.cancelled.is_set()]
        kind = "address" if "127.0.0.1" in text or "localhost" in text else "code"
        waiting.sort(key=lambda attempt: (attempt.pastes != kind, attempt.service != self.choice))
        if not waiting:
            raise ProviderError("No sign-in is waiting for a code. Choose Continue with a subscription to start one.")
        waiting[0].account.enter_code(text)
        self.post(f"Finishing {NAMES[waiting[0].service]} sign-in…", role="system", kind="notice")

    def finish_sign_in(self, account, attempt):
        def link(url):
            self.sign_in_link(attempt, url)

        def step(text):
            attempt.step = text  # Read live by sign_in_step(): no lock, so a download never waits.
            self.notify()

        try:
            account.login(link, attempt.cancelled, on_step=step)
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
