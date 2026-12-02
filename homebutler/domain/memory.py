"""What the butler remembers about a member: short notes the member told it, one fact each.

Only the member's own conversations see them. The butler adds them with `remember` and removes them with
`forget`; the member sees them all with 我的風格 or by asking. The number per member is capped so the
notes never make every message slow and costly; at the cap a new one is refused with a reason.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from homebutler.store.models import Member, MemberMemory

LIMIT = 30
LENGTH = 200


def notes(session: Session, member: Member) -> list[MemberMemory]:
    return list(session.scalars(select(MemberMemory).where(MemberMemory.member_id == member.id).order_by(MemberMemory.id)))


def listing(found: list[MemberMemory]) -> str:
    return "\n".join(f"・{m.content}" for m in found)


def remember(session: Session, member: Member, content) -> str:
    text = " ".join(str(content or "").split())
    if not text:
        return "❌ 沒有收到要記住的內容"
    if len(text) > LENGTH:
        return f"❌ 太長了，請用一句話（{LENGTH} 字以內）說要記住什麼"
    found = notes(session, member)
    if any(m.content == text for m in found):
        return f"✅ 本來就記得：{text}"
    if len(found) >= LIMIT:
        return f"❌ 記住的事已經有 {LIMIT} 筆，請先刪掉不需要的再加"
    session.add(MemberMemory(member_id=member.id, content=text))
    session.flush()
    return f"✅ 已記下：{text}"


def forget(session: Session, member: Member, content) -> str:
    """By the note's text, or a part of it; several matches are listed, never guessed."""
    wanted = " ".join(str(content or "").split())
    if not wanted:
        return "❌ 沒有收到要忘記的內容"
    found = notes(session, member)
    exact = [m for m in found if m.content == wanted]
    matches = exact or [m for m in found if wanted in m.content or m.content in wanted]
    if not matches:
        return f"❌ 沒有記著「{wanted}」" + (f"。目前記得：\n{listing(found)}" if found else "")
    if len(matches) > 1:
        return f"❌ 有多筆符合，請說是哪一筆：\n{listing(matches)}"
    session.delete(matches[0])
    session.flush()
    return f"✅ 已忘記：{matches[0].content}"
