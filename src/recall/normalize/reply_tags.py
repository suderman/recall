"""Tags that let `recall waiting` tell whose turn it is in a conversation.

Every chat normalizer marks an event with whether Jon wrote it, whether the
conversation is one-to-one, and whether it was addressed to him in a group.
"""

from __future__ import annotations

FROM_ME = "from_me"
DIRECT = "direct"
GROUP = "group"
# Names the author in a group, or replies to one of the author's messages.
MENTION = "mention"
# A tapback or emoji reaction rather than a message of its own.
REACTION = "reaction"
# The author reacted to this message, which acknowledges it.
ACKNOWLEDGED = "acknowledged"
# Bots and short codes, which cannot usefully be answered.
AUTOMATED = "automated"


def reply_tags(
    *,
    from_me: bool,
    direct: bool,
    mention: bool = False,
    reaction: bool = False,
    acknowledged: bool = False,
    automated: bool = False,
) -> list[str]:
    tags = [FROM_ME] if from_me else []
    tags.append(DIRECT if direct else GROUP)
    for flag, tag in (
        (mention and not from_me, MENTION),
        (reaction, REACTION),
        (acknowledged, ACKNOWLEDGED),
        (automated and not from_me, AUTOMATED),
    ):
        if flag:
            tags.append(tag)
    return tags


TOLL_FREE = ("800", "833", "844", "855", "866", "877", "888")


def automated_number(handle: str | None) -> bool:
    """A short code such as 956652, or a North American toll-free number.

    Both send verification codes and reminders rather than messages to answer.
    """
    value = handle or ""
    if not value or "@" in value:
        return False
    digits = "".join(ch for ch in value if ch.isdigit())
    if 0 < len(digits) < 10:
        return True
    national = digits[1:] if len(digits) == 11 and digits.startswith("1") else digits
    return len(national) == 10 and national[:3] in TOLL_FREE
