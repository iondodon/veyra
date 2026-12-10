"""Several chats: each keeps its own entries and its own memory with the model, across restarts
too; questions can be edited or asked again; and pages wait for news instead of polling."""

import threading
import time
import unittest
from unittest import mock

from test_web import WebTest  # first: it puts the agent's folder on the import path

import app as app_module  # noqa: E402
from providers import Reply, emit  # noqa: E402
from support import wait_for  # noqa: E402


class ChatTest(WebTest):
    def connect(self):
        self.app.vault.save_api_key("openai", "sk-test-openai-12345678")
        self.say("Use the OpenAI API.")
        self.provider = self.world.created[-1]

    def send(self, text, chat=..., replace=None, wait=True):
        body = {"text": text}
        if chat is not ...:
            body["chat"] = chat
        if replace is not None:
            body["replace"] = replace
        status, data, _ = self.request("POST", "/api/messages", body)
        if status == 202 and wait:
            wait_for(lambda: not self.app.busy)
        return status, data

    def chat(self, chat):
        return self.request("GET", f"/api/events?after=0&chat={chat}")[1]

    def texts(self, chat):
        return [event["text"] for event in self.chat(chat)["events"]]


class SeveralChats(ChatTest):
    def test_each_chat_keeps_its_own_entries_and_model_memory(self):
        self.connect()
        first = self.app.active_chat
        status, data = self.send("Plan a trip", chat=None)
        self.assertEqual(status, 202)
        second = data["chat"]
        self.assertNotEqual(first, second)
        self.send("Somewhere warm", chat=second)
        self.send("Back to the first", chat=first)
        self.assertEqual(self.texts(second), ["Plan a trip", "Done.", "Somewhere warm", "Done."])
        self.assertEqual(self.texts(first)[-2:], ["Back to the first", "Done."])
        # The model saw only the first chat when it answered there.
        self.assertEqual([item[1] for item in self.provider.memory if item[0] == "user"], ["Back to the first"])
        listed = self.request("GET", "/api/chats")[1]
        self.assertEqual([found["id"] for found in listed["chats"]], [first, second])
        self.assertEqual(listed["chats"][1]["title"], "Plan a trip")
        self.assertEqual(listed["active_chat"], first)

    def test_the_model_picks_a_chat_up_again_after_a_restart(self):
        self.connect()
        _, data = self.send("Remember the number 7", chat=None)
        self.stop()
        self.start()
        self.send("What was the number?", chat=data["chat"])
        provider = self.world.created[-1]
        self.assertEqual([item[1] for item in provider.memory if item[0] == "user"],
                         ["Remember the number 7", "What was the number?"])

    def test_turning_web_search_off_starts_each_chat_afresh_with_the_model(self):
        self.connect()
        _, data = self.send("Hello", chat=None)
        self.request("POST", "/api/web-search", {"enabled": False})
        self.send("Again", chat=data["chat"])
        self.assertEqual([item[1] for item in self.provider.memory if item[0] == "user"], ["Again"])

    def test_one_reply_at_a_time_and_command_requests_stay_in_their_chat(self):
        self.connect()
        started, release = threading.Event(), threading.Event()

        def slow(instructions, text, *, web_search=False):
            started.set()
            release.wait(5)
            return Reply("Slow.", [])
        _, data = self.send("Busy here", chat=None)
        busy_chat = data["chat"]
        self.provider.ask = slow
        self.send("Take your time", chat=busy_chat, wait=False)
        started.wait(5)
        status, answer = self.send("Meanwhile", chat=None)
        self.assertEqual(status, 409)
        self.assertIn("“Busy here”", answer["error"])
        release.set()
        wait_for(lambda: not self.app.busy)
        del self.provider.ask
        self.world.replies[:] = [Reply("", ["ls"])]
        self.send("List files", chat=busy_chat)
        status, answer = self.send("Something else", chat=None)
        self.assertEqual(status, 409)
        self.assertIn("A command request waits in “Busy here”", answer["error"])
        self.assertEqual(self.events()["status"]["approval_chat"], busy_chat)

    def test_chats_can_be_renamed_and_deleted(self):
        self.connect()
        _, data = self.send("Old name", chat=None)
        chat = data["chat"]
        self.assertEqual(self.request("POST", "/api/chats/rename", {"chat": chat, "title": "  New\n name "})[0], 200)
        self.assertEqual(self.chat(chat)["chat"]["title"], "New name")
        self.assertEqual(self.request("POST", "/api/chats/rename", {"chat": chat, "title": " "})[0], 400)
        self.assertEqual(self.request("POST", "/api/chats/delete", {"chat": chat})[0], 200)
        self.assertEqual(self.request("GET", f"/api/events?after=0&chat={chat}")[0], 404)
        self.assertEqual(self.send("Into the void", chat=chat)[0], 404)
        self.assertIsNone(self.app.active_chat)
        self.assertNotIn(chat, [found["id"] for found in self.request("GET", "/api/chats")[1]["chats"]])


class EditingAndAskingAgain(ChatTest):
    def test_editing_a_question_replaces_it_and_what_followed(self):
        self.connect()
        _, data = self.send("Name a colour", chat=None)
        chat = data["chat"]
        self.send("Another one", chat=chat)
        question = [event for event in self.chat(chat)["events"] if event["text"] == "Name a colour"][0]["id"]
        self.assertIn(question, self.chat(chat)["editable"])
        self.world.replies[:] = [Reply("Blue.", [])]
        status, _ = self.send("Name a fruit", chat=chat, replace=question)
        self.assertEqual(status, 202)
        self.assertEqual(self.texts(chat), ["", "Name a fruit", "Blue."])  # "" is the rewind marker
        self.assertEqual(self.chat(chat)["events"][0], {"id": self.chat(chat)["events"][0]["id"], "role": "system",
                                                        "kind": "rewind", "text": "", "start": question})
        # The model forgot both earlier questions.
        self.assertEqual([item[1] for item in self.provider.memory if item[0] == "user"], ["Name a fruit"])

    def test_asking_again_gets_a_new_reply_to_the_same_question(self):
        self.connect()
        self.world.replies[:] = [Reply("First try.", [])]
        _, data = self.send("Tell me a joke", chat=None)
        chat = data["chat"]
        question = self.chat(chat)["events"][0]["id"]
        self.world.replies[:] = [Reply("Second try.", [])]
        self.send("Tell me a joke", chat=chat, replace=question)
        self.assertEqual(self.texts(chat)[-2:], ["Tell me a joke", "Second try."])
        self.assertNotIn("First try.", self.texts(chat))
        self.assertEqual(len([item for item in self.provider.memory if item[0] == "user"]), 1)

    def test_only_questions_the_model_saw_can_be_replaced(self):
        self.connect()
        _, data = self.send("Use the OpenAI API.", chat=None)  # a setup phrase, never sent to the model
        chat = data["chat"]
        setup = self.chat(chat)["events"][0]["id"]
        self.assertEqual(self.chat(chat)["editable"], [])
        self.assertEqual(self.send("Changed", chat=chat, replace=setup)[0], 409)
        self.assertEqual(self.send("No chat", replace=setup)[0], 400)

    def test_denying_commands_forgets_only_that_question(self):
        self.connect()
        _, data = self.send("Hello", chat=None)
        chat = data["chat"]
        self.world.replies[:] = [Reply("", ["rm -rf build"])]
        self.send("Clean up", chat=chat)
        approval = self.events()["status"]["approval_id"]
        self.request("POST", "/api/messages", {"text": "Deny these commands.", "approval_id": approval, "chat": chat})
        wait_for(lambda: not self.app.busy)
        self.assertEqual([item[1] for item in self.provider.memory if item[0] == "user"], ["Hello"])


class Waiting(ChatTest):
    def test_a_page_waiting_for_news_hears_of_a_reply_being_written(self):
        self.connect()
        _, data = self.send("Hello", chat=None)
        chat = data["chat"]
        seen = self.events()["status"]["version"]
        writing, release = threading.Event(), threading.Event()

        def stream(instructions, text, *, web_search=False):
            emit("Hel")
            writing.set()
            release.wait(5)
            emit("lo there")
            return Reply("Hello there", [])
        self.provider.ask = stream
        self.send("Write slowly", chat=chat, wait=False)
        writing.wait(5)
        start = time.monotonic()
        news = self.request("GET", f"/api/events?after=0&chat={chat}&seen={seen}")[1]
        self.assertLess(time.monotonic() - start, 2)
        wait_for(lambda: (self.events()["status"]["draft"] or {}).get("text") == "Hel")
        self.assertEqual(self.events()["status"]["draft"], {"chat": chat, "text": "Hel"})
        self.assertEqual(news["status"]["working_chat"], chat)
        release.set()
        wait_for(lambda: not self.app.busy)
        status = self.events()["status"]
        self.assertIsNone(status["draft"])
        self.assertEqual(self.texts(chat)[-1], "Hello there")

    def test_with_no_news_a_waiting_page_hears_back_after_a_while(self):
        seen = self.events()["status"]["version"]
        with mock.patch.object(app_module, "WAIT_SECONDS", 0.3):
            start = time.monotonic()
            answer = self.request("GET", f"/api/events?after=0&seen={seen}")[1]
        self.assertGreaterEqual(time.monotonic() - start, 0.25)
        self.assertEqual(answer["status"]["version"], seen)


if __name__ == "__main__":
    unittest.main()
