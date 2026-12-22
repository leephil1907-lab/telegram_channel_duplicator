"""Focused Telegram member discovery and invitation tests.

All Telegram calls are mocked; these tests never contact or modify real groups.
"""
import asyncio
from types import SimpleNamespace

import pytest
from telethon import errors, functions

from telegram_channel_duplicator.member_manager import MemberToolError, invite_one, scan_members


class FakeClient:
    def __init__(self, users=None, failure=None):
        self.users = users or []
        self.failure = failure
        self.calls = []

    async def get_entity(self, value):
        self.calls.append(("get_entity", value))
        if value == "source":
            return SimpleNamespace(title="Source")
        if value == "destination":
            return SimpleNamespace(title="Destination")
        raise ValueError("unknown entity")

    async def iter_participants(self, entity, limit):
        self.calls.append(("iter_participants", entity.title, limit))
        if self.failure:
            raise self.failure
        for item in self.users[:limit]:
            yield item

    async def __call__(self, request):
        self.calls.append(("request", request))
        if isinstance(request, functions.messages.ExportChatInviteRequest):
            return SimpleNamespace(link="https://t.me/+safeInvite")
        return SimpleNamespace()


def user(user_id, *, mutual=False, bot=False, deleted=False, username=None):
    return SimpleNamespace(
        id=user_id, first_name=f"User{user_id}", last_name=None,
        username=username, mutual_contact=mutual, bot=bot, deleted=deleted,
    )


def test_scan_filters_bots_deleted_and_duplicate_ids_and_caps_fields():
    client = FakeClient([
        user(1, mutual=True, username="member_one"),
        user(2, bot=True), user(3, deleted=True), user(1), user(4),
    ])
    result = asyncio.run(scan_members(client, "source", 4))
    assert [item["id"] for item in result] == [1, 4]
    assert result[0]["mutual_contact"] is True
    assert result[0]["username"] == "member_one"
    assert result[0]["source"] == "Source"
    assert result[0]["source_ref"] == "source"
    assert "phone" not in result[0]
    assert ("iter_participants", "Source", 4) in client.calls


@pytest.mark.parametrize("source,limit", [
    ("", 10), ("x" * 257, 10), ("source", 0), ("source", 1001), ("source", True),
])
def test_scan_rejects_invalid_source_or_limit(source, limit):
    with pytest.raises(MemberToolError):
        asyncio.run(scan_members(FakeClient(), source, limit))


def test_scan_maps_private_group_error_to_actionable_message():
    request = functions.channels.GetParticipantsRequest(
        channel=SimpleNamespace(), filter=functions.types.ChannelParticipantsRecent(),
        offset=0, limit=10, hash=0,
    )
    client = FakeClient(failure=errors.ChannelPrivateError(request))
    with pytest.raises(MemberToolError, match="cannot view members"):
        asyncio.run(scan_members(client, "source", 10))


def test_mutual_contact_is_added_individually_to_destination():
    member = user(22, mutual=True)
    client = FakeClient([member])
    result = asyncio.run(invite_one(client, "destination", "source", 22))
    assert result["status"] == "added"
    assert result["name"] == "User22"
    request = next(call[1] for call in client.calls if call[0] == "request")
    assert isinstance(request, functions.channels.InviteToChannelRequest)
    assert request.users == [member]


def test_non_mutual_contact_gets_invite_link_not_direct_add():
    client = FakeClient([user(23, mutual=False)])
    result = asyncio.run(invite_one(client, "destination", "source", 23))
    assert result["status"] == "invitation_required"
    assert result["invite_link"] == "https://t.me/+safeInvite"
    assert not any(
        isinstance(call[1], functions.channels.InviteToChannelRequest)
        for call in client.calls if call[0] == "request"
    )


def test_member_must_still_exist_in_selected_source_group():
    with pytest.raises(MemberToolError, match="no longer available"):
        asyncio.run(invite_one(FakeClient([user(1)]), "destination", "source", 999))


def test_invite_rejects_invalid_destination_source_and_user_id():
    client = FakeClient([user(1, mutual=True)])
    for destination, source, user_id in [
        ("", "source", 1), ("destination", "", 1),
        ("destination", "source", 0), ("destination", "source", True),
    ]:
        with pytest.raises(MemberToolError):
            asyncio.run(invite_one(client, destination, source, user_id))
