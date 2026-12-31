from __future__ import annotations

import sys

_DISCORD_BUNDLES = {
    "com.hnc.Discord",
    "com.hnc.DiscordCanary",
    "com.hnc.DiscordPTB",
    "com.hnc.DiscordDevelopment",
}
_MAX_AX_NODES = 8000


def accessibility_trusted() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        from ApplicationServices import AXIsProcessTrusted
    except ImportError:
        return False
    return bool(AXIsProcessTrusted())


def _discord_pids() -> list[int]:
    try:
        from AppKit import NSWorkspace
    except ImportError:
        return []
    pids: list[int] = []
    for app in NSWorkspace.sharedWorkspace().runningApplications():
        bundle_id = str(app.bundleIdentifier() or "")
        if bundle_id in _DISCORD_BUNDLES:
            pids.append(int(app.processIdentifier()))
    return pids


def _ax_value(element: object, attribute: str) -> object | None:
    from ApplicationServices import AXUIElementCopyAttributeValue

    error, value = AXUIElementCopyAttributeValue(element, attribute, None)
    if error:
        return None
    return value


def _collect_ax_text(element: object, out: list[str], remaining: list[int]) -> None:
    if remaining[0] <= 0:
        return
    remaining[0] -= 1
    name = _ax_value(element, "AXTitle") or _ax_value(element, "AXDescription")
    value = _ax_value(element, "AXValue")
    for item in (name, value):
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
    children = _ax_value(element, "AXChildren")
    if not isinstance(children, list):
        return
    for child in children:
        _collect_ax_text(child, out, remaining)


def read_visible_embed_text(banner: str) -> str:
    if sys.platform != "darwin" or not banner.strip() or not accessibility_trusted():
        return ""
    try:
        from ApplicationServices import AXUIElementCreateApplication
    except ImportError:
        return ""

    needle = banner.strip()
    matches: list[str] = []
    for pid in _discord_pids():
        app = AXUIElementCreateApplication(pid)
        windows = _ax_value(app, "AXWindows")
        if not isinstance(windows, list):
            continue
        texts: list[str] = []
        remaining = [_MAX_AX_NODES]
        for window in windows:
            _collect_ax_text(window, texts, remaining)
        for text in texts:
            if needle in text and (
                "Chart time" in text or "Signal" in text or "chart time" in text.lower()
            ):
                matches.append(text)
    return matches[-1] if matches else ""
