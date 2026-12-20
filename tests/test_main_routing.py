from slackbot.__main__ import route_local_reply


class FakeLocalChat:
    def __init__(self, conversations: set[tuple[str, str]]) -> None:
        self.conversations = conversations
        self.replies: list[tuple[str, str, str, str]] = []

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
