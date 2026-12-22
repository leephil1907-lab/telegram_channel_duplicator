"""Consent-aware Telegram group member tools.

Discovery is limited to groups the connected account can access. Direct additions
are attempted only for users Telegram identifies as mutual contacts, one user per
explicit request. Everyone else receives a destination invite link for manual,
user-initiated joining; this module never sends unsolicited DMs or bulk invites.
"""
from __future__ import annotations

from telethon import errors, functions

from .account_recovery import RecoveryError


class MemberToolError(RecoveryError):
    pass


def _display_name(user):
    return " ".join(part for part in (
        getattr(user, "first_name", None), getattr(user, "last_name", None)
    ) if isinstance(part, str) and part.strip())[:120] or "Telegram user"


async def scan_members(client, source, limit=500):
    """Return a bounded, de-duplicated member list without phone numbers."""
    if not isinstance(source, str) or not source.strip() or len(source) > 256:
        raise MemberToolError("Enter a valid source group username or link.")
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise MemberToolError("Member scan limit must be between 1 and 1,000.")
    try:
        entity = await client.get_entity(source.strip())
        members, seen = [], set()
        async for user in client.iter_participants(entity, limit=limit):
            if getattr(user, "bot", False) or getattr(user, "deleted", False):
                continue
            user_id = int(user.id)
            if user_id in seen:
                continue
            seen.add(user_id)
            members.append({
                "id": user_id,
                "name": _display_name(user),
                "username": str(getattr(user, "username", "") or "")[:64],
                "mutual_contact": bool(getattr(user, "mutual_contact", False)),
                "source": str(getattr(entity, "title", None) or source.strip())[:120],
                "source_ref": source.strip(),
            })
        return members
    except errors.FloodWaitError as exc:
        raise MemberToolError("Telegram requested a cooldown of %s seconds. Wait before scanning again." % int(exc.seconds)) from None
    except errors.RPCError as exc:
        name = type(exc).__name__
        if name in {"ChannelPrivateError", "ChatAdminRequiredError"}:
            raise MemberToolError("The connected account cannot view members of that source group.") from None
        raise MemberToolError("Telegram could not read that group (%s)." % name) from None
    except (ValueError, TypeError):
        raise MemberToolError("Telegram could not resolve that source group. Check its username or invite link.") from None


async def invite_one(client, destination, source, user_id):
    """Directly add one mutual contact, otherwise return a join link."""
    if not isinstance(destination, str) or not destination.strip() or len(destination) > 256:
        raise MemberToolError("Enter a valid destination group username or link.")
    if not isinstance(source, str) or not source.strip() or len(source) > 256:
        raise MemberToolError("Select the source group this member came from.")
    if type(user_id) is not int or user_id <= 0:
        raise MemberToolError("Select a valid Telegram member.")
    try:
        source_entity = await client.get_entity(source.strip())
        member = None
        async for candidate in client.iter_participants(source_entity, limit=1000):
            if int(candidate.id) == user_id:
                member = candidate
                break
        if member is None:
            raise MemberToolError("That member is no longer available in the selected source group.")
        dest_entity = await client.get_entity(destination.strip())
        if not bool(getattr(member, "mutual_contact", False)):
            link = await client(functions.messages.ExportChatInviteRequest(peer=dest_entity))
            return {"status": "invitation_required", "name": _display_name(member),
                    "invite_link": link.link,
                    "message": "Telegram does not identify this person as a mutual contact. Share the group invite link with them so they can choose to join."}
        await client(functions.channels.InviteToChannelRequest(channel=dest_entity, users=[member]))
        return {"status": "added", "name": _display_name(member),
                "message": "Telegram accepted the individual invitation."}
    except MemberToolError:
        raise
    except errors.UserAlreadyParticipantError:
        return {"status": "already_member", "message": "This person is already in the destination group."}
    except errors.FloodWaitError as exc:
        raise MemberToolError("Telegram requested a cooldown of %s seconds. Stop and wait before trying again." % int(exc.seconds)) from None
    except errors.RPCError as exc:
        name = type(exc).__name__
        if name in {"UserNotMutualContactError", "UserPrivacyRestrictedError", "UserChannelsTooMuchError", "UserKickedError"}:
            link = await client(functions.messages.ExportChatInviteRequest(peer=dest_entity))
            return {"status": "invitation_required", "invite_link": link.link,
                    "message": "Telegram restricted direct addition (%s). Share this invite link with the person." % name}
        if name == "ChatAdminRequiredError":
            raise MemberToolError("The connected account needs permission to invite members in the destination group.") from None
        raise MemberToolError("Telegram rejected the invitation (%s)." % name) from None
