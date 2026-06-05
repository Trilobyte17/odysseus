# src/dashboards.py
#
# Right-docked dashboard panel integration.
#
# Lets a user embed one or more web dashboards (Hermes, OpenClaw, or
# anything else) as iframe panels inside Odysseus. The module is the
# single source of truth for:
#   * which panels are configured (env var driven)
#   * what the CSP frame-src origins should be
#   * the optional bundled OpenClaw proxy that strips X-Frame-Options
#     and rewrites CSP frame-ancestors on the proxied response
#
# Configuration (all env vars; everything is opt-in):
#
#   ODYSSEUS_DASHBOARDS_ENABLED=true
#       Master switch. Defaults to false; when false no menu items are
#       rendered and no CSP origins are added.
#
#   ODYSSEUS_DASHBOARDS="hermes,openclaw"
#       Comma-separated list of panel IDs to expose. Each ID <name> in
#       the list reads its label and URL from the env vars
#       ODYSSEUS_DASHBOARDS_<NAME>_LABEL and ODYSSEUS_DASHBOARDS_<NAME>_URL.
#       Example:
#           ODYSSEUS_DASHBOARDS="hermes,openclaw"
#           ODYSSEUS_DASHBOARDS_HERMES_LABEL="Hermes"
#           ODYSSEUS_DASHBOARDS_HERMES_URL="http://127.0.0.1:9119/"
#           ODYSSEUS_DASHBOARDS_OPENCLAW_LABEL="OpenClaw"
#           ODYSSEUS_DASHBOARDS_OPENCLAW_URL="http://127.0.0.1:18790/"
#
#   ODYSSEUS_DASHBOARDS_OPENCLAW_PROXY_ENABLED=true
#       Start a bundled Python TCP proxy that listens on
#       127.0.0.1:18790, forwards to the OpenClaw gateway on
#       127.0.0.1:18789, and strips X-Frame-Options + rewrites
#       CSP frame-ancestors on the response. WebSocket upgrades
#       are passed through transparently. Defaults to false.
#
#   ODYSSEUS_DASHBOARDS_OPENCLAW_PROXY_PORT=18790
#       Override the default proxy bind port.
#
#   ODYSSEUS_DASHBOARDS_OPENCLAW_UPSTREAM=127.0.0.1:18789
#       host:port the proxy forwards to.
#
#   HERMES_DASHBOARD_URL (legacy)
#   OPENCLAW_PANEL_URL (legacy)
#       Backward-compat aliases. If the new ODYSSEUS_DASHBOARDS_<NAME>_URL
#       vars are unset, the corresponding legacy var (or its hardcoded
#       default) is used. This keeps existing deployments working while
#       users migrate.
#
# Everything in this module is safe to import even when the feature
# is disabled — the only side effect of importing is reading env vars.
from __future__ import annotations

import json
import logging
import os
import re
import socket
import socketserver
import threading
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

log = logging.getLogger("odysseus.dashboards")

# ---------------------------------------------------------------- constants

# Safe loopback defaults. The point of generalising the URL pattern is
# to stop baking any one user's Tailscale IP into the source tree.
DEFAULT_HERMES_URL = "http://127.0.0.1:9119/"
DEFAULT_OPENCLAW_URL = "http://127.0.0.1:18790/"

# Legacy env var names. Kept as fallbacks so existing deployments
# keep working until users migrate to the new pattern.
LEGACY_HERMES_URL_ENV = "HERMES_DASHBOARD_URL"
LEGACY_OPENCLAW_URL_ENV = "OPENCLAW_PANEL_URL"


# ------------------------------------------------------------------ helpers


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _parse_origin(url: str) -> str:
    """Return scheme://host[:port] for a URL string, or '' if unparseable."""
    if not url:
        return ""
    try:
        parsed = urlparse(url)
    except Exception:
        return ""
    if not parsed.scheme or not parsed.hostname:
        return ""
    origin = f"{parsed.scheme}://{parsed.hostname}"
    if parsed.port:
        origin += f":{parsed.port}"
    return origin


# ------------------------------------------------------------------ config


def is_enabled() -> bool:
    """Master switch. Defaults to false so the feature is fully inert."""
    return _env_bool("ODYSSEUS_DASHBOARDS_ENABLED", False)


def _url_for(name: str) -> str:
    """Resolve the URL for a panel ID, applying legacy fallbacks."""
    explicit = _env_str(f"ODYSSEUS_DASHBOARDS_{name.upper()}_URL")
    if explicit:
        return explicit
    if name == "hermes":
        return _env_str(LEGACY_HERMES_URL_ENV, DEFAULT_HERMES_URL)
    if name == "openclaw":
        return _env_str(LEGACY_OPENCLAW_URL_ENV, DEFAULT_OPENCLAW_URL)
    return ""


def _label_for(name: str) -> str:
    explicit = _env_str(f"ODYSSEUS_DASHBOARDS_{name.upper()}_LABEL")
    if explicit:
        return explicit
    # Title-case the ID for a reasonable default.
    return name.replace("_", " ").title()


def _icon_for(name: str) -> str:
    """Inline SVG icon for the menu button. Keep these tiny — the
    sidebar is dense and the icons are 14×14.

    Hermes — caduceus (winged staff with two snakes). The Hermes
    Agent brand glyph is the Unicode caduceus ⚕, but Unicode
    rendering depends on the user's font, so we use a hand-drawn
    SVG that renders identically everywhere.

    OpenClaw — monochrome currentColor crawdad. The brand favicon
    (a red-gradient lobster with cyan eyes) washes out on the light
    theme and clashes with the monochrome sidebar; we use the same
    crawdad shape so brand identity is preserved, but at the SPA's
    currentColor so the active state and theme switches work
    uniformly. Distinct from Hermes (rounded body + side claws) vs
    the caduceus (vertical staff + snakes).
    """
    if name == "hermes":
        return (
            '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" '
            'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" '
            'stroke-linejoin="round">'
            '<circle cx="12" cy="2.5" r="1" fill="currentColor" stroke="none"/>'
            '<path d="M9 4 L 4 3.5"/>'
            '<path d="M15 4 L 20 3.5"/>'
            '<path d="M9.5 5.5 L 5 6"/>'
            '<path d="M14.5 5.5 L 19 6"/>'
            '<line x1="12" y1="3" x2="12" y2="21"/>'
            '<path d="M12 6 C 8 7.5 8 9.5 12 11 C 8 12.5 8 14.5 12 16 C 8 17.5 8 19.5 12 21"/>'
            '<path d="M12 6 C 16 7.5 16 9.5 12 11 C 16 12.5 16 14.5 12 16 C 16 17.5 16 19.5 12 21"/>'
            '<circle cx="12" cy="21" r="0.7" fill="currentColor" stroke="none"/>'
            "</svg>"
        )
    if name == "openclaw":
        # Monochrome currentColor crawdad. The brand favicon uses a
        # red gradient with cyan eyes, but those colors wash out on
        # the light theme and clash with the rest of the sidebar
        # icons. Shape is the brand identity here — a rounded
        # crawdad body with two side claws and antennae, distinct
        # from the Hermes caduceus (vertical staff + snakes).
        return (
            '<svg width="14" height="14" viewBox="0 0 24 24" '
            'xmlns="http://www.w3.org/2000/svg" '
            'fill="none" stroke="currentColor" stroke-width="1.4" '
            'stroke-linecap="round" stroke-linejoin="round">'
            # Body
            '<path d="M12 2 C6 2 3 7 3 11 C3 15 6 19 9 20 L9 22 L11 22 L11 20 '
            'C11 20 12 20.4 13 20 L13 22 L15 22 L15 20 C18 19 21 15 21 11 '
            'C21 7 18 2 12 2Z" fill="currentColor" stroke="none"/>'
            # Left Claw
            '<path d="M4 9 C1 8 0 10 1 12 C2 14 4 13 5 11 C5.6 9.6 5 9 4 9Z" '
            'fill="currentColor" stroke="none"/>'
            # Right Claw
            '<path d="M20 9 C23 8 24 10 23 12 C22 14 20 13 19 11 '
            'C18.4 9.6 19 9 20 9Z" fill="currentColor" stroke="none"/>'
            # Antennae
            '<path d="M9 3 Q7 1 6 1.6"/>'
            '<path d="M15 3 Q17 1 18 1.6"/>'
            # Eyes (small dots, no sclera — pure outline style)
            '<circle cx="9.5" cy="7.5" r="0.7" fill="currentColor" stroke="none"/>'
            '<circle cx="14.5" cy="7.5" r="0.7" fill="currentColor" stroke="none"/>'
            "</svg>"
        )
    # Generic dashboard glyph: a small grid.
    return (
        '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" '
        'stroke-linejoin="round">'
        '<rect x="3" y="3" width="7" height="7"/>'
        '<rect x="14" y="3" width="7" height="7"/>'
        '<rect x="3" y="14" width="7" height="7"/>'
        '<rect x="14" y="14" width="7" height="7"/>'
        "</svg>"
    )


def panel_ids() -> List[str]:
    """Ordered list of panel IDs that should be exposed in the UI.

    A panel ID is exposed only if (a) the master switch is on, (b) the
    ID is listed in `ODYSSEUS_DASHBOARDS`, and (c) a URL is configured
    for it (via the new `ODYSSEUS_DASHBOARDS_<NAME>_URL` var, the
    legacy `HERMES_DASHBOARD_URL` / `OPENCLAW_PANEL_URL` vars, or —
    for backward compat — the hardcoded loopback default).
    """
    if not is_enabled():
        return []
    raw = _env_str("ODYSSEUS_DASHBOARDS", "hermes,openclaw")
    ids: List[str] = []
    for token in raw.split(","):
        token = token.strip()
        if token and token not in ids:
            ids.append(token)
    # Keep only panels that have a non-empty URL after resolution.
    return [name for name in ids if _url_for(name)]


def panels() -> List[Dict[str, str]]:
    """List of panel dicts for the front-end.

    A panel is included only if its URL is parseable (has a scheme
    and hostname). Malformed URLs are silently dropped so the menu
    never offers a non-functional item.
    """
    out: List[Dict[str, str]] = []
    for name in panel_ids():
        url = _url_for(name)
        if not url:
            continue
        # Filter out unparseable URLs so the menu doesn't show a
        # broken item that would 404 in the iframe.
        if not _parse_origin(url):
            log.warning(
                "dashboards: dropping panel %r with unparseable URL %r",
                name, url,
            )
            continue
        out.append(
            {
                "id": name,
                "label": _label_for(name),
                "url": url,
                "icon": _icon_for(name),
            }
        )
    return out


def frame_origins() -> List[str]:
    """Origins (scheme://host[:port]) to add to CSP frame-src.

    Returns the de-duplicated list of origins for every configured
    panel that has a parseable URL. Malformed URLs are silently
    dropped — never crash the request.
    """
    seen = set()
    out: List[str] = []
    for p in panels():
        origin = _parse_origin(p["url"])
        if origin and origin not in seen:
            seen.add(origin)
            out.append(origin)
    return out


# ----------------------------------------------------------- openclaw proxy


# Header bytes we look for in the upstream response head to decide if
# it is an HTTP response (rewrite headers) or a WebSocket upgrade
# (pass through unchanged).
_UPGRADE_REQ = b"upgrade:"
_HEADER_SCAN_BYTES = 32 * 1024
_XFO_RE = re.compile(rb"(?im)^x-frame-options:[^\r\n]*\r\n")
# CSP frame-ancestors: match the directive and its value, which is
# terminated by either `;` (start of next directive) or end of the
# CSP header line (`\r\n` / `\n`). The `(?=\Z)` lookahead is the
# trap — when the buffer includes body bytes after the headers,
# "end of string" comes after the body, not after the CSP value, so
# the regex would eat the body. Anchor on line terminators instead.
_CSP_FA_RE = re.compile(
    rb"(?i)(frame-ancestors[\s\x09]+)([^;\r\n]+)"
)


def _frame_ancestors_allowlist() -> str:
    """Origins allowed in the rewritten CSP `frame-ancestors` directive.

    Read from `ODYSSEUS_DASHBOARDS_OPENCLAW_FRAME_ANCESTORS` (space-
    separated). Defaults to the same loopback patterns the proxy used
    to hardcode, so older deployments and dev setups keep working.
    The first entry should be the origin of the page that EMBEDS the
    proxied content — typically the Odysseus origin, e.g.
    `http://100.112.42.40:7000`. `frame-ancestors` is a whitelist:
    only listed origins may frame the response, so getting this wrong
    means a blank iframe.
    """
    return _env_str(
        "ODYSSEUS_DASHBOARDS_OPENCLAW_FRAME_ANCESTORS",
        "'self' http://127.0.0.1:* http://localhost:*",
    )


def _rewrite_response_headers(blob: bytes) -> bytes:
    """Strip X-Frame-Options and rewrite CSP frame-ancestors so the
    page can be embedded inside Odysseus. The `frame-ancestors`
    value comes from `ODYSSEUS_DASHBOARDS_OPENCLAW_FRAME_ANCESTORS`
    (see `_frame_ancestors_allowlist`)."""
    out = blob
    out = _XFO_RE.sub(b"", out)
    if b"frame-ancestors" in out.lower():
        replacement = _frame_ancestors_allowlist().encode("utf-8")

        def _sub(match):
            return match.group(1) + replacement

        out = _CSP_FA_RE.sub(_sub, out)
    return out


class _ProxyHandler(socketserver.BaseRequestHandler):
    """Per-connection handler: pump bytes both ways, rewriting the
    upstream response head on the way out."""

    # Set by the server on startup.
    upstream_host: str = ""
    upstream_port: int = 0

    def handle(self):
        client = self.request
        try:
            upstream = socket.create_connection(
                (self.upstream_host, self.upstream_port), timeout=10
            )
        except OSError as e:
            log.debug("openclaw proxy: upstream connect failed: %s", e)
            client.close()
            return
        try:
            self._pump(client, upstream)
        finally:
            for s in (client, upstream):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                s.close()

    def _pump(self, client, upstream):
        import select

        # Read the full request from the client (Content-Length /
        # chunked aware) and forward it.
        request = self._read_request(client)
        if not request:
            return
        try:
            upstream.sendall(request)
        except OSError:
            return

        # WebSocket upgrades: pass response through unchanged.
        if _UPGRADE_REQ in request.lower():
            self._forward_raw(client, upstream)
            return

        # HTTP: buffer the response head, rewrite, then forward the rest.
        head = self._buffer_response_head(upstream)
        if head is None:
            return
        rewritten = _rewrite_response_headers(head)
        try:
            client.sendall(rewritten)
        except OSError:
            return
        self._forward_raw(client, upstream)

    def _read_request(self, client) -> bytes:
        cap = 16 * 1024 * 1024
        buf = bytearray()
        client.settimeout(15)
        while b"\r\n\r\n" not in buf:
            try:
                chunk = client.recv(8192)
            except OSError:
                return b""
            if not chunk:
                return b""
            buf.extend(chunk)
            if len(buf) > cap:
                return b""
        head_end = buf.index(b"\r\n\r\n") + 4
        head = bytes(buf[:head_end])
        body_len, chunked = 0, False
        for line in head.split(b"\r\n"):
            lower = line.lower()
            if lower.startswith(b"content-length:"):
                try:
                    body_len = int(lower.split(b":", 1)[1].strip())
                except ValueError:
                    body_len = 0
            elif lower.startswith(b"transfer-encoding:") and b"chunked" in lower:
                chunked = True
        body = bytes(buf[head_end:])
        if chunked:
            while b"0\r\n\r\n" not in body[-16:]:
                try:
                    chunk = client.recv(8192)
                except OSError:
                    return head + body
                if not chunk:
                    return head + body
                body += chunk
                if len(head) + len(body) > cap:
                    return head + body
            return head + body
        while len(body) < body_len:
            try:
                chunk = client.recv(min(8192, body_len - len(body)))
            except OSError:
                return head + body
            if not chunk:
                return head + body
            body += chunk
        return head + body

    def _buffer_response_head(self, upstream) -> Optional[bytes]:
        buf = bytearray()
        upstream.settimeout(15)
        while b"\r\n\r\n" not in buf:
            try:
                chunk = upstream.recv(4096)
            except OSError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
            if len(buf) > _HEADER_SCAN_BYTES:
                return bytes(buf)
        return bytes(buf)

    def _forward_raw(self, client, upstream):
        import select

        socks = (client, upstream)
        while True:
            try:
                r, _, _ = select.select(socks, [], [], 30)
            except (OSError, ValueError):
                return
            if not r:
                continue
            for s in r:
                try:
                    data = s.recv(8192)
                except OSError:
                    return
                if not data:
                    return
                other = upstream if s is client else client
                try:
                    other.sendall(data)
                except OSError:
                    return


class _ThreadingServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler_cls, upstream):
        super().__init__(addr, handler_cls)
        handler_cls.upstream_host = upstream[0]
        handler_cls.upstream_port = upstream[1]


class OpenClawProxy:
    """Lifecycle wrapper for the bundled OpenClaw TCP proxy.

    The proxy runs in a background daemon thread. ``stop()`` is
    best-effort: in-flight connections run to completion on their
    own threads.
    """

    def __init__(
        self,
        bind_host: str = "127.0.0.1",
        bind_port: int = 18790,
        upstream_host: str = "127.0.0.1",
        upstream_port: int = 18789,
    ):
        self.bind_host = bind_host
        self.bind_port = bind_port
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self._server: Optional[_ThreadingServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        addr = (self.bind_host, self.bind_port)
        self._server = _ThreadingServer(
            addr, _ProxyHandler, (self.upstream_host, self.upstream_port)
        )
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="odysseus-openclaw-proxy",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None


# ----------------------------------------------------- module-level proxy mgmt


def _parse_hostport(value: str, default_host: str, default_port: int) -> Tuple[str, int]:
    if not value:
        return default_host, default_port
    if ":" in value:
        host, _, port = value.rpartition(":")
        try:
            return host or default_host, int(port)
        except ValueError:
            return host or default_host, default_port
    if value.isdigit():
        return default_host, int(value)
    return value, default_port


def proxy_startup_config() -> Optional[Tuple[str, int, str, int]]:
    """Return (bind_host, bind_port, upstream_host, upstream_port) if
    the bundled proxy should be started, else None. Reads
    ODYSSEUS_DASHBOARDS_OPENCLAW_PROXY_ENABLED and friends.
    """
    if not is_enabled():
        return None
    if not _env_bool("ODYSSEUS_DASHBOARDS_OPENCLAW_PROXY_ENABLED", False):
        return None
    bind_host = _env_str("ODYSSEUS_DASHBOARDS_OPENCLAW_PROXY_BIND", "127.0.0.1")
    bind_port = int(_env_str("ODYSSEUS_DASHBOARDS_OPENCLAW_PROXY_PORT", "18790") or "18790")
    up_host, up_port = _parse_hostport(
        _env_str("ODYSSEUS_DASHBOARDS_OPENCLAW_UPSTREAM", "127.0.0.1:18789"),
        "127.0.0.1",
        18789,
    )
    return bind_host, bind_port, up_host, up_port
