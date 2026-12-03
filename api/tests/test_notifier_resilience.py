"""
Unit tests for Telegram notifier resilience:
1. HTML-safe truncation within 1,024-char caption / 4,096-char message limits
2. Exponential backoff retry on 5xx / 429 / network errors and no retry on 400
3. Photo caption hard-capped <= 1024 even on long custom caption
4. Overlong chart alert splits photo header + full-text follow-up without dropping content
"""

import asyncio
from unittest.mock import patch

import httpx

import api.core.notifier as notifier


def test_truncate_telegram_html_preserves_tags_and_limit():
    short = "<b>BTC/USDT</b> short alert"
    assert notifier._truncate_telegram_html(short, 1024) == short

    long_html = "<b>Header</b> " + "<code>ITEM</code> " * 80 + "<partial_tag"
    truncated = notifier._truncate_telegram_html(long_html, 120)
    assert len(truncated) <= 120
    assert truncated.endswith("…") or truncated.endswith("</code>") or truncated.endswith("</b>")
    assert "<partial_tag" not in truncated
    assert truncated.count("<code>") == truncated.count("</code>")
    assert truncated.count("<b>") == truncated.count("</b>")


def test_send_telegram_message_retries_transient_errors_and_not_400():
    class FakeResp:
        def __init__(self, status_code: int, text: str = "", json_data=None):
            self.status_code = status_code
            self.text = text
            self._json = json_data or {}

        def json(self):
            return self._json

    calls = []

    class FakeClient:
        def __init__(self, outcomes):
            self.outcomes = outcomes

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, **kwargs):
            calls.append((url, kwargs))
            item = self.outcomes.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    # 1. Transient ConnectError -> 429 -> 200 succeeds on 3rd attempt
    outcomes_ok = [
        httpx.ConnectError("temp down"),
        FakeResp(429, "rate limit", {"parameters": {"retry_after": 0}}),
        FakeResp(200, "ok"),
    ]
    with patch.object(notifier, "TELEGRAM_BOT_TOKEN", "tok"), \
         patch.object(notifier, "TELEGRAM_CHAT_ID", "chat"), \
         patch.object(notifier.httpx, "AsyncClient", side_effect=lambda **kw: FakeClient(outcomes_ok)):
        calls.clear()
        ok = asyncio.run(notifier.send_telegram_message("hello", max_retries=2, retry_base_delay=0.0))
        assert ok is True
        assert len(calls) == 3

    # 2. Permanent 400 does NOT retry
    outcomes_400 = [FakeResp(400, "bad request"), FakeResp(200, "should not run")]
    with patch.object(notifier, "TELEGRAM_BOT_TOKEN", "tok"), \
         patch.object(notifier, "TELEGRAM_CHAT_ID", "chat"), \
         patch.object(notifier.httpx, "AsyncClient", side_effect=lambda **kw: FakeClient(outcomes_400)):
        calls.clear()
        ok = asyncio.run(notifier.send_telegram_message("hello", max_retries=2, retry_base_delay=0.0))
        assert ok is False
        assert len(calls) == 1


def test_send_telegram_message_caps_photo_caption_to_1024(tmp_path):
    img = tmp_path / "test.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    captured = []

    class FakeResp:
        status_code = 200
        text = "ok"

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, **kwargs):
            captured.append((url, kwargs))
            return FakeResp()

    huge_caption = "<b>BTC/USDT</b> " + ("signal detail row\n" * 100)
    assert len(huge_caption) > 1024

    with patch.object(notifier, "TELEGRAM_BOT_TOKEN", "tok"), \
         patch.object(notifier, "TELEGRAM_CHAT_ID", "chat"), \
         patch.object(notifier.httpx, "AsyncClient", side_effect=lambda **kw: FakeClient()):
        ok = asyncio.run(
            notifier.send_telegram_message(
                photo_path=str(img),
                caption=huge_caption,
                max_retries=0,
            )
        )
        assert ok is True
        assert len(captured) == 1
        sent_caption = captured[0][1]["data"]["caption"]
        assert len(sent_caption) <= 1024
        assert sent_caption.count("<b>") == sent_caption.count("</b>")


def test_send_signal_with_chart_splits_overlong_caption_preserving_full_text(tmp_path):
    sent_calls = []

    async def fake_send(text="", parse_mode="HTML", *, photo_path=None, caption=None, **kwargs):
        sent_calls.append({"text": text, "photo_path": photo_path, "caption": caption})
        return True

    long_signal_text = "🟢⬆ <b>BTC/USDT 4h BUY</b>\n" + ("詳情段落測試文字內容\n" * 100) + "TAIL_MARKER_END"
    assert len(long_signal_text) > 1024

    candles = [
        {"time": 1_700_000_000 + i * 3600, "open": 50000.0, "high": 50500.0, "low": 49500.0, "close": 50100.0}
        for i in range(60)
    ]

    with patch("api.core.utils.chart.generate_candlestick_chart", return_value=str(tmp_path / "c.png")), \
         patch.object(notifier, "send_telegram_message", side_effect=fake_send):
        ok = asyncio.run(
            notifier.send_signal_with_chart(
                text=long_signal_text,
                price_data=candles,
                all_markers=[],
                symbol="BTC/USDT",
                timeframe="4h",
            )
        )

    assert ok is True
    assert len(sent_calls) == 2
    # 1st call: sendPhoto with short caption <= 1024
    assert sent_calls[0]["photo_path"] is not None
    assert len(sent_calls[0]["caption"]) <= 1024
    assert "完整訊號內容見下方訊息" in sent_calls[0]["caption"]
    # 2nd call: plain message preserving complete uncut text
    assert sent_calls[1]["photo_path"] is None
    assert sent_calls[1]["text"] == long_signal_text
    assert "TAIL_MARKER_END" in sent_calls[1]["text"]
