"""The system prompt's contracts with the rest of the system."""

from datetime import datetime
from pathlib import Path

from agent_service.prompts import EVIDENCE_CLOSE, EVIDENCE_OPEN, system_prompt
from agent_service.trip_plan import VANCOUVER

NOW = datetime(2026, 12, 1, 7, 30, tzinfo=VANCOUVER)


def test_the_evidence_markers_are_the_ones_the_chat_client_renders():
    """The prompt asks for the markers; web/src/lib/chat-stream.ts turns them into
    spans. If one side changes alone, marked text would print as raw brackets (M3)."""
    client = (Path(__file__).resolve().parents[2] / "web/src/lib/chat-stream.ts").read_text()
    for marker in (EVIDENCE_OPEN, EVIDENCE_CLOSE):
        assert f"\\u{ord(marker):04x}" in client
        assert marker in system_prompt("en", NOW) and marker in system_prompt("zh", NOW)


def test_the_attribution_follows_the_reply_language():
    assert "根据 Transit 最近的数据清洗结果" in system_prompt("zh", NOW)
    assert "According to Transit's latest processed data" in system_prompt("en", NOW)
