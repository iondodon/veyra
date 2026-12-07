"""Phrases Veyra acts on itself, without asking a model.

``parse_intent`` returns ``(action, service)``. ``action`` is None for ordinary chat.
"""

import re

LOGOUT = {"log out", "logout", "log me out", "sign out", "sign me out", "disconnect", "disconnect current service"}
OFFER_SUBSCRIPTIONS = {"sign in", "sign me in"}
SIGN_IN = {
    "sign in with chatgpt": "chatgpt", "continue with chatgpt": "chatgpt", "connect chatgpt": "chatgpt",
    "connect my chatgpt account": "chatgpt",
    "sign in with claude": "claude", "sign in with anthropic": "claude", "continue with claude": "claude",
    "connect claude": "claude", "connect my claude account": "claude", "connect my anthropic account": "claude",
    "sign in with gemini": "gemini_plan", "sign in with google": "gemini_plan",
    "continue with gemini": "gemini_plan", "connect gemini": "gemini_plan",
    "connect my gemini account": "gemini_plan", "connect my google account": "gemini_plan",
}
STATUS = {"what model are you using", "which model are you using", "what model is in use", "show model",
          "show settings", "what mode are you using"}
# What follows "use", "switch to" or "connect to".
SERVICES = {
    "subscription": "subscriptions", "subscription mode": "subscriptions",
    "chatgpt": "chatgpt", "chatgpt subscription": "chatgpt", "chatgpt plan": "chatgpt",
    "claude": "claude", "claude subscription": "claude", "claude plan": "claude",
    "anthropic subscription": "claude", "anthropic plan": "claude",
    "gemini": "gemini_plan", "gemini subscription": "gemini_plan", "gemini plan": "gemini_plan",
    "google ai plan": "gemini_plan",
    "openai": "openai", "openai api": "openai", "anthropic": "anthropic", "anthropic api": "anthropic",
    "gemini api": "gemini_api", "google gemini api": "gemini_api",
    "api": "keys", "api mode": "keys",
}
KEY_VERBS = {"add", "set", "save", "change", "update", "manage", "configure"}
APPROVALS = {"approve": "approve", "approve these commands": "approve", "/approve": "approve",
             "deny": "deny", "deny these commands": "deny", "/deny": "deny"}
PROVIDERS = ("chatgpt", "claude", "gemini_plan", "openai", "anthropic", "gemini_api")
PROVIDER_ALIASES = {"gemini": "gemini_plan"}  # /provider gemini: the subscription, as in "Use Gemini"
LOGOUT_SERVICES = {"anthropic": "claude", "gemini": "gemini_plan", "google": "gemini_plan"}
SLASH = {"/start": "intro", "/provider": "status", "/connect": "sign_in", "/account": "account", "/models": "models"}


def normalize(text):
    value = re.sub(r"\s+", " ", re.sub(r"[.!?]+$", "", text.strip().lower())).strip()
    return re.sub(r"^(?:please |i want to |i would like to |can you |could you )", "", value)


def approval_answer(text):
    """"approve" or "deny" when the text answers a command request, else None."""
    return APPROVALS.get(re.sub(r"[.!]+$", "", text.strip().lower()).strip())


def parse_intent(text):
    answer = approval_answer(text)
    if answer:
        return answer, None
    raw = text.strip()
    if raw in SLASH:
        return SLASH[raw], "chatgpt" if raw == "/connect" else None
    if raw.startswith("/provider "):
        service = raw.split(maxsplit=1)[1].strip().lower()
        service = PROVIDER_ALIASES.get(service, service)
        return ("use", service) if service in PROVIDERS else ("unknown_service", None)

    value = normalize(text)
    if value in LOGOUT:
        return "logout", None
    logout = re.fullmatch(r"(?:log out|logout|log me out|sign out|sign me out) (?:of|from) "
                          r"(?:my |the )?(chatgpt|claude|anthropic|gemini|google)(?: account| subscription)?", value)
    if logout:
        return "logout", LOGOUT_SERVICES.get(logout[1], logout[1])
    if value in OFFER_SUBSCRIPTIONS:
        return "subscriptions", None
    if value in SIGN_IN:
        return "sign_in", SIGN_IN[value]
    if value in STATUS:
        return "status", None
    if KEY_VERBS & set(value.split()) and re.search(r"api key|openai_api_key|anthropic_api_key|gemini_api_key", value):
        return "keys", next((name for word, name in (("anthropic", "anthropic"), ("openai", "openai"),
                                                     ("gemini", "gemini_api")) if word in value), None)
    choice = re.fullmatch(r"(?:use|switch to|connect to) (?:my |the |an? )?(.+?)(?: please)?", value)
    if choice and choice[1] in SERVICES:
        target = SERVICES[choice[1]]
        if target in ("subscriptions", "keys"):
            return target, None
        return "use", target
    return None, None
