"""Portable local session persistence and CAD-aware context compaction."""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from agent_sdk.types import ImageBlock, Message, TextBlock, ToolResultBlock


_PREAMBLE_RE = re.compile(r"\A(?:\[(?:Library parts available|Design|Note|Machine)[^\n]*\n+)+")


class SessionStore:
    """Stores one portable JSONL transcript per session under `<doc_dir>/sessions/<session_id>.jsonl`."""

    def __init__(self, doc_dir: Path):
        self.dir = Path(doc_dir) / "sessions"
        self.dir.mkdir(parents=True, exist_ok=True)

    def path(self, session_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_\-.]+", "", session_id or "") or "default"
        return self.dir / f"{safe}.jsonl"

    def new_id(self) -> str:
        return f"s_{int(time.time())}_{uuid.uuid4().hex[:8]}"

    def exists(self, session_id: str) -> bool:
        return bool(session_id) and self.path(session_id).is_file()

    def append(self, session_id: str, msg: Message) -> None:
        if not msg.timestamp:
            msg.timestamp = time.time()
        p = self.path(session_id)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(msg.to_dict(), ensure_ascii=False) + "\n")

    def rewrite(self, session_id: str, messages: list[Message]) -> None:
        p = self.path(session_id)
        tmp = p.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            for m in messages:
                f.write(json.dumps(m.to_dict(), ensure_ascii=False) + "\n")
        tmp.replace(p)

    def load(self, session_id: str) -> list[Message]:
        p = self.path(session_id)
        if not p.is_file():
            return []
        out: list[Message] = []
        try:
            for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if not ln.strip():
                    continue
                try:
                    out.append(Message.from_dict(json.loads(ln)))
                except ValueError:
                    continue
        except OSError:
            return []
        return out

    def chat_history(self, session_id: str, limit: int = 60, since: float | None = None) -> list[dict[str, str]]:
        """Return UI-friendly {role, text[, t]} history matching AgenticCAD's resume contract."""
        msgs = self.load(session_id)
        out: list[dict[str, str]] = []
        for m in msgs:
            if m.role not in ("user", "assistant"):
                continue
            text = m.plain_text()
            if m.role == "user":
                text = _PREAMBLE_RE.sub("", text).strip()
                if not text or text.startswith("[Image") or text.startswith("[Request interrupted"):
                    continue
            if not text:
                continue
            if since is not None:
                if m.timestamp < since:
                    continue
                out.append({"role": m.role, "text": text[:1500], "t": time.strftime("%H:%M", time.localtime(m.timestamp))})
            else:
                out.append({"role": m.role, "text": text})
        return out[-limit:]


def estimate_chars(messages: list[Message]) -> int:
    total = 0
    for m in messages:
        for b in m.content:
            if isinstance(b, TextBlock):
                total += len(b.text)
            elif isinstance(b, ImageBlock):
                total += 4000                # approximate token-equivalent weight for an image block
            elif isinstance(b, ToolResultBlock):
                for sub in b.content:
                    total += len(sub.text) if isinstance(sub, TextBlock) else 4000
            else:
                total += 250
    return total


def compact_messages(
    messages: list[Message],
    *,
    max_images: int = 4,
    max_chars: int = 240_000,
    keep_recent_messages: int = 24,
) -> list[Message]:
    """CAD-aware lossless-first context hygiene.

    1. Drops older base64 screenshots/images beyond the most recent `max_images`, replacing them with a tiny note
       so models don't pay vision tokens for 20 obsolete intermediate renders.
    2. Truncates very large tool outputs in older turns (beyond `keep_recent_messages`).
    3. If still above `max_chars`, collapses the oldest turns into a concise chronological recap while preserving
       the most recent `keep_recent_messages` verbatim (never splitting a tool-call/tool-result pair).
    """
    if not messages:
        return []

    # 1. Count images from newest to oldest and strip stale image payloads beyond max_images
    img_positions: list[tuple[int, int, int | None]] = []
    for mi, m in enumerate(messages):
        for bi, b in enumerate(m.content):
            if isinstance(b, ImageBlock):
                img_positions.append((mi, bi, None))
            elif isinstance(b, ToolResultBlock):
                for si, sb in enumerate(b.content):
                    if isinstance(sb, ImageBlock):
                        img_positions.append((mi, bi, si))

    drop_imgs = set(img_positions[:-max_images]) if len(img_positions) > max_images else set()

    cleaned: list[Message] = []
    recent_cutoff = max(0, len(messages) - keep_recent_messages)
    for mi, m in enumerate(messages):
        new_blocks = []
        for bi, b in enumerate(m.content):
            if (mi, bi, None) in drop_imgs:
                new_blocks.append(TextBlock("[earlier image omitted to save context]"))
            elif isinstance(b, ToolResultBlock):
                new_sub = []
                for si, sb in enumerate(b.content):
                    if (mi, bi, si) in drop_imgs:
                        new_sub.append(TextBlock("[earlier screenshot omitted]"))
                    elif isinstance(sb, TextBlock) and mi < recent_cutoff and len(sb.text) > 1500:
                        new_sub.append(TextBlock(sb.text[:1200] + "\n...[truncated earlier tool output]"))
                    else:
                        new_sub.append(sb)
                new_blocks.append(ToolResultBlock(tool_call_id=b.tool_call_id, name=b.name, content=new_sub, is_error=b.is_error))
            else:
                new_blocks.append(b)
        cleaned.append(Message(role=m.role, content=new_blocks, timestamp=m.timestamp))

    if estimate_chars(cleaned) <= max_chars or len(cleaned) <= keep_recent_messages + 2:
        return cleaned

    # 3. Find a clean split point (must land on a plain user turn, never mid tool-result)
    split = len(cleaned) - keep_recent_messages
    while split > 1 and cleaned[split].role != "user":
        split -= 1
    if split <= 1:
        return cleaned

    recap_lines = ["[Earlier conversation compacted — call get_code / get_cam_code / inspect_model if you need exact current code:]"]
    for m in cleaned[:split]:
        txt = m.plain_text()
        if txt:
            recap_lines.append(f"- {m.role}: {txt[:220].replace(chr(10), ' ')}")
    recap = Message(role="user", content=[TextBlock("\n".join(recap_lines[:40]))], timestamp=cleaned[0].timestamp)
    return [recap] + cleaned[split:]
