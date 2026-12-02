"""What a service's own web search did during one reply.

Each service reports its searches differently. These readers turn the reports into one Search:
how many searches ran, how many failed, and the pages behind the reply. Only the service's own
search records count; a reply that merely mentions a link was not searched. Pages come from the
open web, so a source is kept only as a plain http(s) address and a short one-line title.
"""

from dataclasses import dataclass, field
import json
import re
from urllib.parse import urlsplit

MAX_SOURCES = 20
MAX_TITLE = 160
MAX_URL = 2000


@dataclass
class Search:
    searches: int = 0        # searches the service ran
    failures: int = 0        # searches the service reported as failed
    sources: list = field(default_factory=list)   # [{"title": str, "url": str}], each address once

    def add(self, url, title=None):
        if len(self.sources) >= MAX_SOURCES or not safe_url(url):
            return
        if any(source["url"] == url for source in self.sources):
            return
        label = " ".join(title.split())[:MAX_TITLE] if isinstance(title, str) else ""
        self.sources.append({"title": label or urlsplit(url).hostname, "url": url})

    def event(self):
        """The chat log's copy, or None when no search was attempted."""
        if not self.searches and not self.failures:
            return None
        return {"searches": self.searches, "failures": self.failures, "sources": list(self.sources)}


def safe_url(url):
    if not isinstance(url, str) or len(url) > MAX_URL or re.search(r"[\s\x00-\x1f\x7f]", url):
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname) and not parts.username and not parts.password
    except ValueError:
        return False


def responses(output):
    """OpenAI Responses output items: ``web_search_call`` items and the reply's URL citations."""
    search = Search()
    for item in output:
        if item.get("type") == "web_search_call":
            if item.get("status") == "failed":
                search.failures += 1
            else:
                search.searches += 1
        elif item.get("type") == "message":
            for part in item.get("content") or []:
                for note in (part.get("annotations") or []) if isinstance(part, dict) else []:
                    if isinstance(note, dict) and note.get("type") == "url_citation":
                        search.add(note.get("url"), note.get("title"))
    return search


def anthropic(blocks):
    """Anthropic content blocks: ``web_search_tool_result`` blocks and the text's citations.

    A result's content is a list of pages when the search worked and an error object when it didn't.
    """
    search, cited = Search(), Search()
    for block in blocks:
        if block.get("type") == "web_search_tool_result":
            content = block.get("content")
            if isinstance(content, list):
                search.searches += 1
                for page in content:
                    if isinstance(page, dict):
                        search.add(page.get("url"), page.get("title"))
            else:
                search.failures += 1
        elif block.get("type") == "text":
            for citation in block.get("citations") or []:
                if isinstance(citation, dict) and citation.get("type") == "web_search_result_location":
                    cited.add(citation.get("url"), citation.get("title"))
    # Pages the reply cites come first; the rest of what the searches returned follows.
    for source in search.sources:
        cited.add(source["url"], source["title"])
    search.sources = cited.sources
    return search


def claude_code(events):
    """Claude Code's stream-json events: its WebSearch tool calls and their results.

    A result carries the pages either as structured ``tool_use_result`` data or as ``Links: [...]``
    lines in the text the model read; both are accepted.
    """
    search, calls = Search(), set()
    for event in events:
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        blocks = message.get("content") if isinstance(message.get("content"), list) else []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if event.get("type") == "assistant" and block.get("type") == "tool_use" and block.get("name") == "WebSearch":
                calls.add(block.get("id"))
            elif event.get("type") == "user" and block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                if block.get("is_error"):
                    search.failures += 1
                    continue
                search.searches += 1
                for url, title in claude_code_pages(event.get("tool_use_result"), block.get("content")):
                    search.add(url, title)
    return search


def claude_code_pages(structured, content):
    pages = []
    if isinstance(structured, dict):
        for result in structured.get("results") or []:
            for page in result.get("content") or [] if isinstance(result, dict) else []:
                if isinstance(page, dict):
                    pages.append((page.get("url"), page.get("title")))
    if pages:
        return pages
    if isinstance(content, list):
        content = "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
    for line in re.findall(r"^Links: (\[.*\])$", content if isinstance(content, str) else "", re.MULTILINE):
        try:
            listed = json.loads(line)
        except ValueError:
            continue
        pages += [(page.get("url"), page.get("title")) for page in listed if isinstance(page, dict)]
    return pages
