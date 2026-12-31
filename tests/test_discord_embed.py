import gzip
import json
import plistlib
from pathlib import Path

from notification_watcher.discord_embed import (
    enrich_discord_body,
    find_cached_message,
    format_embed_body,
    format_embed_text,
    needs_embed_enrichment,
    parse_discord_link,
)
from notification_watcher.macos import parse_discord_notification_ref, parse_notification_plist
from notification_watcher.windows import parse_discord_notification_ref as parse_windows_ref


def _write_cache_message(cache_dir: Path, message: dict, channel_id: str) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    payload = gzip.compress(json.dumps([message]).encode("utf-8"))
    url = f"https://discord.com/api/v9/channels/{channel_id}/messages?limit=10"
    (cache_dir / "abcd_0").write_bytes(url.encode("utf-8") + b"\x00" + payload + b"TRAILER")


def test_parse_discord_link_from_deep_link():
    ref = parse_discord_link(
        "discord://discord.com/channels/905951197620482069/1536109406637392113/1588090082735169587"
    )
    assert ref.guild_id == "905951197620482069"
    assert ref.channel_id == "1536109406637392113"
    assert ref.message_id == "1588090082735169587"
    assert ref.channel_url.endswith("/1536109406637392113")


def test_needs_embed_enrichment_for_truncated_spx3_banner():
    assert needs_embed_enrichment(
        "com.hnc.discord",
        "SPX3 Trade Alerts (#terminal2-alerts, Kanały tekstowe)",
        "",
        "🟢 LONG OPENED",
    )
    assert not needs_embed_enrichment(
        "com.hnc.discord",
        "Sean (#chat)",
        "",
        "hello",
    )
    assert not needs_embed_enrichment(
        "com.hnc.discord",
        "SPX3 Trade Alerts (#terminal2-alerts)",
        "",
        "🟢 LONG OPENED\nSignal: 2-4AM Inst Extreme",
    )


def test_format_embed_body_includes_signal_fields():
    message = {
        "id": "1",
        "content": "",
        "embeds": [
            {
                "title": "🟢 LONG OPENED",
                "fields": [
                    {"name": "Chart time", "value": "02:02"},
                    {"name": "Entry", "value": "7308.25"},
                    {"name": "Signal", "value": "2-4AM Inst Extreme"},
                ],
            }
        ],
    }
    body = format_embed_body("🟢 LONG OPENED", message)
    assert "Chart time: 02:02" in body
    assert "Entry: 7308.25" in body
    assert "Signal: 2-4AM Inst Extreme" in body


def test_format_embed_text_from_accessibility_blob():
    blob = (
        "SPX3 Trade Alerts App , 🟢 LONG OPENED Chart time 02:02 "
        "Entry 7308.25 Signal 2-4AM Inst Extreme SPX3 Trade Alerts"
    )
    body = format_embed_text("🟢 LONG OPENED", blob)
    assert "Chart time: 02:02" in body
    assert "Signal: 2-4AM Inst Extreme" in body


def test_find_cached_message_reads_gzip_chrome_entry(tmp_path: Path):
    root = tmp_path / "discord"
    message = {
        "id": "1588090082735169587",
        "embeds": [{"title": "🟢 LONG OPENED", "fields": [{"name": "Signal", "value": "2-4AM Inst Extreme"}]}],
    }
    _write_cache_message(root / "Cache" / "Cache_Data", message, "1536109406637392113")
    found = find_cached_message(
        "1588090082735169587",
        channel_id="1536109406637392113",
        roots=[root],
    )
    assert found is not None
    assert found["id"] == "1588090082735169587"


def test_enrich_uses_cache_without_opening_discord(tmp_path: Path):
    root = tmp_path / "discord"
    message = {
        "id": "1588090082735169587",
        "embeds": [
            {
                "title": "🟢 LONG OPENED",
                "fields": [
                    {"name": "Chart time", "value": "02:02"},
                    {"name": "Entry", "value": "7308.25"},
                    {"name": "Signal", "value": "2-4AM Inst Extreme"},
                ],
            }
        ],
    }
    _write_cache_message(root / "Cache" / "Cache_Data", message, "1536109406637392113")
    opened: list[str] = []
    body = enrich_discord_body(
        "com.hnc.discord",
        "SPX3 Trade Alerts (#terminal2-alerts)",
        "",
        "🟢 LONG OPENED",
        {
            "message_id": "1588090082735169587",
            "guild_id": "905951197620482069",
            "channel_id": "1536109406637392113",
            "deep_link": "discord://discord.com/channels/905951197620482069/1536109406637392113/1588090082735169587",
        },
        roots=[root],
        opener=opened.append,
        sleeper=lambda _seconds: None,
        cache_wait=0,
        ax_wait=0,
        ax_reader=lambda _banner: "",
    )
    assert "Signal: 2-4AM Inst Extreme" in body
    assert opened == []


def test_enrich_opens_channel_when_cache_misses(tmp_path: Path):
    root = tmp_path / "discord"
    (root / "Cache" / "Cache_Data").mkdir(parents=True)
    opened: list[str] = []

    def opener(url: str) -> None:
        opened.append(url)
        if url.endswith("/1536109406637392113"):
            _write_cache_message(
                root / "Cache" / "Cache_Data",
                {
                    "id": "1588090082735169587",
                    "embeds": [
                        {
                            "title": "🟢 LONG OPENED",
                            "fields": [{"name": "Signal", "value": "2-4AM Inst Extreme"}],
                        }
                    ],
                },
                "1536109406637392113",
            )

    body = enrich_discord_body(
        "com.hnc.discord",
        "SPX3 Trade Alerts (#terminal2-alerts)",
        "",
        "🟢 LONG OPENED",
        {
            "message_id": "1588090082735169587",
            "guild_id": "905951197620482069",
            "channel_id": "1536109406637392113",
            "deep_link": "",
        },
        roots=[root],
        opener=opener,
        sleeper=lambda _seconds: None,
        cache_wait=0,
        ax_wait=0,
        ax_reader=lambda _banner: "",
    )
    assert opened[0].endswith("/1536109406637392113")
    assert "Signal: 2-4AM Inst Extreme" in body


def test_macos_plist_extracts_discord_deep_link():
    usda = plistlib.dumps(
        {
            "$version": 100000,
            "$archiver": "NSKeyedArchiver",
            "$top": {"root": plistlib.UID(1)},
            "$objects": [
                "$null",
                "discord://discord.com/channels/905951197620482069/1536109406637392113/1588090082735169587",
            ],
        },
        fmt=plistlib.FMT_BINARY,
    )
    data = plistlib.dumps(
        {
            "req": {
                "titl": "SPX3 Trade Alerts (#terminal2-alerts)",
                "body": "🟢 LONG OPENED",
                "iden": "1588090082735169587",
                "usda": usda,
            }
        }
    )
    parsed = parse_notification_plist(data)
    assert parsed["body"] == "🟢 LONG OPENED"
    meta = parse_discord_notification_ref(data)
    assert meta["message_id"] == "1588090082735169587"
    assert meta["channel_id"] == "1536109406637392113"


def test_windows_toast_extracts_discord_launch_link():
    payload = (
        '<toast launch="discord://discord.com/channels/1/2/3">'
        "<visual><binding template='ToastGeneric'>"
        "<text>SPX3 Trade Alerts</text><text>LONG OPENED</text>"
        "</binding></visual></toast>"
    )
    meta = parse_windows_ref(payload)
    assert meta["guild_id"] == "1"
    assert meta["channel_id"] == "2"
    assert meta["message_id"] == "3"
