from slackbot.matrix_rooms import belongs_to_other_host


def test_other_hosts_room_is_ignored_under_per_host_routing() -> None:
    assert belongs_to_other_host("!work:srv", "!desktop:srv", room_by_hostname=True)


def test_own_room_is_handled() -> None:
    assert not belongs_to_other_host("!desktop:srv", "!desktop:srv", room_by_hostname=True)


def test_every_room_is_handled_without_per_host_routing() -> None:
    """Per-agent rooms mean one daemon legitimately serves several rooms."""
    assert not belongs_to_other_host("!codex:srv", "!default:srv", room_by_hostname=False)
