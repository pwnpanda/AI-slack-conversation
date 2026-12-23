from slackbot.__main__ import delete_thread_if_allowed, route_local_reply
from slackbot.deletion import ThreadDeleter
from slackbot.local_chat import LocalChatManager

ROBIN = "@robin:x"


class FakeLocalChat(LocalChatManager):
    def __init__(self, conversations: set[tuple[str, str]]) -> None:
        self.conversations = conversations
        self.replies: list[tuple[str, str, str, str]] = []
        self.deleted: list[tuple[str, str]] = []

    def is_approver(self, sender: str) -> bool:
        return sender == ROBIN

    def delete(self, room_id: str, thread_root: str) -> None:
        self.deleted.append((room_id, thread_root))

    def is_conversation(self, room_id: str, thread_root: str) -> bool:
        return (room_id, thread_root) in self.conversations

    def reply_background(self, room_id: str, thread_root: str, text: str, sender: str) -> None:
        self.replies.append((room_id, thread_root, text, sender))


def test_local_thread_reply_passes_sender_through() -> None:
    chat = FakeLocalChat({("!r:x", "$root")})
    handled = route_local_reply(chat, "!r:x", "$root", "y", "@robin:x")
    assert handled is True
    assert chat.replies == [("!r:x", "$root", "y", "@robin:x")]


def test_other_threads_are_not_routed_to_local_chat() -> None:
    chat = FakeLocalChat({("!r:x", "$root")})
    assert route_local_reply(chat, "!r:x", "$other", "y", "@robin:x") is False
    assert route_local_reply(None, "!r:x", "$root", "y", "@robin:x") is False
    assert chat.replies == []


class FakeDeleter(ThreadDeleter):
    def __init__(self) -> None:
        self.started: list[tuple[str, str]] = []

    def start(self, room_id: str, thread_root: str) -> bool:
        self.started.append((room_id, thread_root))
        return True


def test_approver_deletes_local_thread() -> None:
    chat = FakeLocalChat({("!r:x", "$root")})
    deleter = FakeDeleter()

    assert delete_thread_if_allowed(chat, deleter, "!r:x", "$root", ROBIN) is True

    assert chat.deleted == [("!r:x", "$root")]
    assert deleter.started == [("!r:x", "$root")]


def test_other_account_cannot_delete_local_thread() -> None:
    chat = FakeLocalChat({("!r:x", "$root")})
    deleter = FakeDeleter()

    assert delete_thread_if_allowed(chat, deleter, "!r:x", "$root", "@eve:x") is False

    assert chat.deleted == []
    assert deleter.started == []


def test_agent_thread_delete_is_not_limited_to_the_approver() -> None:
    chat = FakeLocalChat({("!r:x", "$root")})
    deleter = FakeDeleter()

    assert delete_thread_if_allowed(chat, deleter, "!r:x", "$agent", "@eve:x") is True
    assert delete_thread_if_allowed(None, deleter, "!r:x", "$agent", "@eve:x") is True

    assert chat.deleted == []
    assert deleter.started == [("!r:x", "$agent"), ("!r:x", "$agent")]
