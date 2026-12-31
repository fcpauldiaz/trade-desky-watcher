from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from notification_watcher.config import get_app_logger

_CHANNEL_RE = re.compile(r"spx3|terminal2-alerts", re.IGNORECASE)
_EMBED_FIELD_RE = re.compile(r"\b(?:chart time|signal)\b", re.IGNORECASE)
_LINK_RE = re.compile(
    r"discord(?:app)?\.com/channels/(@me|\d+)/(\d+)(?:/(\d+))?",
    re.IGNORECASE,
)
_FIELD_NAMES = (
    "Chart time",
    "Breakout level",
    "Distance",
    "Entry",
    "Exit",
    "Points",
    "Signal",
    "Price",
)
_FIELD_RE = re.compile(
    r"\b("
    + "|".join(re.escape(name) for name in _FIELD_NAMES)
    + r")\s*:?\s*(.+?)(?=\s+(?:"
    + "|".join(re.escape(name) for name in _FIELD_NAMES)
    + r")\b|\s+SPX3 Trade Alerts\b|$)",
    re.IGNORECASE,
)
_DISCORD_DIR_NAMES = (
    "discord",
    "discordcanary",
    "discordptb",
    "discorddevelopment",
)
CACHE_WAIT_SECONDS = 5.0
AX_WAIT_SECONDS = 2.0
POLL_STEP_SECONDS = 0.25

DiscordMeta = dict[str, str]
OpenUrl = Callable[[str], None]
SleepFn = Callable[[float], None]
AxReader = Callable[[str], str]


@dataclass(frozen=True)
class DiscordAlertRef:
    message_id: str = ""
    guild_id: str = ""
    channel_id: str = ""
    deep_link: str = ""

    @property
    def channel_url(self) -> str:
        if self.guild_id and self.channel_id:
            return f"discord://discord.com/channels/{self.guild_id}/{self.channel_id}"
        return ""

    @property
    def message_url(self) -> str:
        if self.deep_link:
            return self.deep_link
        if self.channel_url and self.message_id:
            return f"{self.channel_url}/{self.message_id}"
        return self.channel_url


def empty_discord_meta() -> DiscordMeta:
    return {
        "message_id": "",
        "guild_id": "",
        "channel_id": "",
        "deep_link": "",
    }


def parse_discord_link(value: str) -> DiscordAlertRef:
    match = _LINK_RE.search(value or "")
    if match is None:
        return DiscordAlertRef()
    guild_id, channel_id, message_id = match.group(1), match.group(2), match.group(3) or ""
    deep_link = value.strip()
    if not deep_link.startswith("discord://"):
        deep_link = f"discord://discord.com/channels/{guild_id}/{channel_id}"
        if message_id:
            deep_link = f"{deep_link}/{message_id}"
    return DiscordAlertRef(
        message_id=message_id,
        guild_id=guild_id,
        channel_id=channel_id,
        deep_link=deep_link,
    )


def meta_from_ref(ref: DiscordAlertRef) -> DiscordMeta:
    return {
        "message_id": ref.message_id,
        "guild_id": ref.guild_id,
        "channel_id": ref.channel_id,
        "deep_link": ref.deep_link,
    }


def ref_from_meta(meta: DiscordMeta | None) -> DiscordAlertRef:
    data = meta or {}
    parsed = parse_discord_link(data.get("deep_link", ""))
    return DiscordAlertRef(
        message_id=data.get("message_id") or parsed.message_id,
        guild_id=data.get("guild_id") or parsed.guild_id,
        channel_id=data.get("channel_id") or parsed.channel_id,
        deep_link=data.get("deep_link") or parsed.deep_link,
    )


def needs_embed_enrichment(app_id: str, title: str, subtitle: str, body: str) -> bool:
    if "discord" not in app_id.lower():
        return False
    text = "\n".join(part for part in (title, subtitle, body) if part)
    if _CHANNEL_RE.search(text) is None:
        return False
    return _EMBED_FIELD_RE.search(body or "") is None


def discord_data_roots() -> list[Path]:
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("APPDATA", Path.home()))
    roots: list[Path] = []
    for name in _DISCORD_DIR_NAMES:
        path = base / name
        if path.exists():
            roots.append(path)
    return roots


def _cache_dirs(roots: list[Path] | None = None) -> Iterator[Path]:
    for root in roots or discord_data_roots():
        cache = root / "Cache" / "Cache_Data"
        if cache.is_dir():
            yield cache


def _decode_gzip_json(raw: bytes) -> object | None:
    start = raw.find(b"\x1f\x8b")
    if start < 0:
        stripped = raw.lstrip()
        if stripped[:1] in (b"{", b"["):
            try:
                return json.loads(stripped.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None
        return None
    try:
        decoded = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw[start:])
        return json.loads(decoded.decode("utf-8"))
    except (zlib.error, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _messages_from_payload(payload: object) -> list[dict[str, object]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        nested = payload.get("messages")
        if isinstance(nested, list):
            return [item for item in nested if isinstance(item, dict)]
        if "id" in payload and ("embeds" in payload or "content" in payload):
            return [payload]
    return []


def find_cached_message(
    message_id: str,
    *,
    channel_id: str = "",
    roots: list[Path] | None = None,
    newer_than: float | None = None,
) -> dict[str, object] | None:
    if not message_id:
        return None
    needle = message_id.encode("ascii", errors="ignore")
    channel_needle = (
        f"/channels/{channel_id}/messages".encode("ascii") if channel_id else b""
    )
    for cache_dir in _cache_dirs(roots):
        try:
            entries = list(cache_dir.iterdir())
        except OSError:
            continue
        for path in entries:
            if not path.is_file() or not path.name.endswith("_0"):
                continue
            try:
                stat = path.stat()
                if newer_than is not None and stat.st_mtime < newer_than:
                    continue
                raw = path.read_bytes()
            except OSError:
                continue
            if channel_needle and channel_needle not in raw and needle not in raw:
                continue
            payload = _decode_gzip_json(raw)
            for message in _messages_from_payload(payload):
                if str(message.get("id") or "") == message_id:
                    return message
    return None


def _embed_dicts(message: dict[str, object]) -> list[dict[str, object]]:
    embeds = message.get("embeds")
    if not isinstance(embeds, list):
        return []
    return [embed for embed in embeds if isinstance(embed, dict)]


def format_embed_body(original_body: str, message: dict[str, object]) -> str:
    lines: list[str] = []
    seen: set[str] = set()

    def add(line: str) -> None:
        text = line.strip()
        if not text or text in seen:
            return
        seen.add(text)
        lines.append(text)

    add(original_body)
    content = message.get("content")
    if isinstance(content, str):
        add(content)
    for embed in _embed_dicts(message):
        title = embed.get("title")
        if isinstance(title, str):
            add(title)
        description = embed.get("description")
        if isinstance(description, str):
            add(description)
        fields = embed.get("fields")
        if not isinstance(fields, list):
            continue
        for field in fields:
            if not isinstance(field, dict):
                continue
            name = field.get("name")
            value = field.get("value")
            if isinstance(name, str) and isinstance(value, str) and name.strip() and value.strip():
                add(f"{name.strip()}: {value.strip()}")
    return "\n".join(lines) if lines else original_body


def format_embed_text(original_body: str, embed_text: str) -> str:
    lines: list[str] = []
    seen: set[str] = set()

    def add(line: str) -> None:
        text = line.strip()
        if not text or text in seen:
            return
        seen.add(text)
        lines.append(text)

    add(original_body)
    for match in _FIELD_RE.finditer(embed_text or ""):
        add(f"{match.group(1).strip()}: {match.group(2).strip()}")
    return "\n".join(lines) if lines else original_body


def open_discord_url(url: str) -> None:
    if not url:
        return
    if sys.platform == "darwin":
        subprocess.run(["open", "-g", url], check=False, timeout=5)
        return
    if sys.platform == "win32":
        startfile = getattr(os, "startfile", None)
        if callable(startfile):
            startfile(url)


def _default_ax_reader(banner: str) -> str:
    if sys.platform != "darwin":
        return ""
    from notification_watcher.discord_ax import read_visible_embed_text

    return read_visible_embed_text(banner)


def _poll_cached_message(
    ref: DiscordAlertRef,
    *,
    roots: list[Path] | None,
    newer_than: float | None,
    wait_seconds: float,
    sleeper: SleepFn,
) -> dict[str, object] | None:
    deadline = time.monotonic() + wait_seconds
    while True:
        message = find_cached_message(
            ref.message_id,
            channel_id=ref.channel_id,
            roots=roots,
            newer_than=newer_than,
        )
        if message is not None:
            return message
        if time.monotonic() >= deadline:
            return None
        sleeper(POLL_STEP_SECONDS)


def enrich_discord_body(
    app_id: str,
    title: str,
    subtitle: str,
    body: str,
    meta: DiscordMeta | None = None,
    *,
    roots: list[Path] | None = None,
    opener: OpenUrl | None = None,
    sleeper: SleepFn | None = None,
    cache_wait: float = CACHE_WAIT_SECONDS,
    ax_wait: float = AX_WAIT_SECONDS,
    ax_reader: AxReader | None = None,
) -> str:
    if not needs_embed_enrichment(app_id, title, subtitle, body):
        return body
    ref = ref_from_meta(meta)
    logger = get_app_logger()
    sleep = sleeper or time.sleep
    open_url = opener or open_discord_url
    read_ax = ax_reader or _default_ax_reader

    cached = find_cached_message(
        ref.message_id,
        channel_id=ref.channel_id,
        roots=roots,
    )
    if cached is not None:
        enriched = format_embed_body(body, cached)
        if enriched != body:
            logger.info("Enriched Discord alert from local cache")
            return enriched

    if ref.channel_url:
        opened_at = time.time() - 1.0
        try:
            open_url(ref.channel_url)
        except OSError as exc:
            logger.warning("Could not open Discord channel: %s", exc)
        cached = _poll_cached_message(
            ref,
            roots=roots,
            newer_than=opened_at,
            wait_seconds=cache_wait,
            sleeper=sleep,
        )
        if cached is not None:
            enriched = format_embed_body(body, cached)
            if enriched != body:
                logger.info("Enriched Discord alert after loading the channel")
                return enriched

    banner = (body or title).strip()
    if ref.message_url:
        try:
            open_url(ref.message_url)
        except OSError as exc:
            logger.warning("Could not jump to Discord message: %s", exc)
    deadline = time.monotonic() + ax_wait
    while banner:
        visible = read_ax(banner)
        if visible:
            enriched = format_embed_text(body, visible)
            if enriched != body:
                logger.info("Enriched Discord alert from the Discord window")
                return enriched
        if time.monotonic() >= deadline:
            break
        sleep(POLL_STEP_SECONDS)

    logger.info("Discord embed fields were not available for this alert")
    return body
