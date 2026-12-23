"""Interactive local browser sign-in helper for PlayStation, HoYoLAB, and Steam.

Security & zero-dependency design:
* Uses the user's already-installed Windows Chromium browser (Microsoft Edge,
  pre-installed on Windows 10/11, or Google Chrome / Brave) in an isolated
  ``--app`` sign-in popup with a fresh temporary ``--user-data-dir`` that is
  deleted immediately on close.
* Pure Python stdlib RFC 6455 loopback WebSocket client (zero third-party
  packages, zero extra MB in the portable bundle).
* Never reads password fields or intercepts credentials — only reads the
  post-login session token/key after the official provider completes sign-in
  (supporting 2FA, Passkeys, Google/Apple sign-in, and CAPTCHAs natively).
* Captured secrets are returned in-memory to be saved directly into Windows
  Credential Manager and are never written to disk, SQLite, or logs.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_STEAM_KEY_RE = re.compile(r"\bKey:\s*([0-9A-Fa-f]{32})\b")
_STEAM_HEX32_RE = re.compile(r"\b([0-9A-F]{32})\b")
_NPSSO_JSON_RE = re.compile(r'"npsso"\s*:\s*"([A-Za-z0-9_\-]{32,128})"')


class BrowserAuthError(RuntimeError):
    """Interactive browser sign-in failed or could not launch."""


@dataclass(frozen=True)
class BrowserSignInResult:
    provider: str
    secrets: dict[str, str]
    cancelled: bool = False
    account_label: str | None = None


def find_chromium_browser() -> Path | None:
    """Locate an installed Microsoft Edge, Google Chrome, or Brave executable on Windows."""
    if sys.platform != "win32":
        return None
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pfx86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(pfx86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(pfx86) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe" if local else Path(""),
        Path(pf) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
        Path(local) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe" if local else Path(""),
    ]
    for p in candidates:
        if not str(p):
            continue
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def open_dashboard_window(url: str, *, app_window: bool = True) -> bool:
    """Open the dashboard either as a sleek standalone desktop app window or a browser tab."""
    if app_window and sys.platform == "win32":
        browser = find_chromium_browser()
        if browser is not None:
            try:
                creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                subprocess.Popen(
                    [str(browser), f"--app={url}", "--window-size=1280,840"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creation_flags,
                )
                return True
            except OSError:
                pass
    import webbrowser

    return bool(webbrowser.open(url))


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LoopbackCdpClient:
    """Minimal pure-stdlib RFC 6455 WebSocket client strictly bound to 127.0.0.1."""

    def __init__(self, ws_url: str, *, timeout: float = 5.0) -> None:
        parsed = urlsplit(ws_url)
        if parsed.hostname not in ("127.0.0.1", "localhost"):
            raise BrowserAuthError("refusing non-loopback DevTools socket")
        host = parsed.hostname
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += f"?{parsed.query}"
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._next_id = 1
        self._handshake(host, port, path)

    def _handshake(self, host: str, port: int, path: str) -> None:
        nonce = base64.b64encode(os.urandom(16)).decode("ascii")
        expected = base64.b64encode(
            hashlib.sha1((nonce + _WS_MAGIC).encode("ascii")).digest()
        ).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {nonce}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise BrowserAuthError("DevTools socket closed during handshake")
            self._buf.extend(chunk)
        sep = self._buf.index(b"\r\n\r\n")
        header_raw = bytes(self._buf[:sep]).decode("latin-1")
        del self._buf[: sep + 4]
        if " 101 " not in header_raw.splitlines()[0] or expected not in header_raw:
            raise BrowserAuthError("DevTools WebSocket handshake failed")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise BrowserAuthError("DevTools socket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, payload: bytes, opcode: int = 0x1) -> None:
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_message(self) -> str:
        while True:
            b1, b2 = self._read_exact(2)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask_key = self._read_exact(4) if masked else b""
            data = self._read_exact(length)
            if masked:
                data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
            if opcode == 0x8:
                raise BrowserAuthError("DevTools closed")
            if opcode == 0x9:
                self._send_frame(data, opcode=0xA)
                continue
            if opcode == 0x1:
                return data.decode("utf-8", errors="replace")

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        cid = self._next_id
        self._next_id += 1
        msg = json.dumps({"id": cid, "method": method, "params": params or {}}).encode("utf-8")
        self._send_frame(msg)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            raw = self._recv_message()
            try:
                doc = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if doc.get("id") == cid:
                return doc.get("result") or {}
        return {}

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def _discover_page_ws(port: int, *, timeout: float = 12.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
            conn.request("GET", "/json/list")
            resp = conn.getresponse()
            if resp.status == 200:
                targets = json.loads(resp.read().decode("utf-8", errors="replace"))
                conn.close()
                for t in targets:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        return str(t["webSocketDebuggerUrl"])
            else:
                conn.close()
        except (OSError, ValueError):
            pass
        time.sleep(0.25)
    raise BrowserAuthError("Sign-in window did not respond in time. Try closing other Edge windows or use manual paste.")


def _extract_cookies_map(cdp: _LoopbackCdpClient, *, domains: tuple[str, ...]) -> dict[str, str]:
    found: dict[str, str] = {}
    for method in ("Network.getAllCookies", "Storage.getCookies"):
        try:
            res = cdp.call(method)
        except (OSError, BrowserAuthError):
            continue
        for c in res.get("cookies") or []:
            if not isinstance(c, dict):
                continue
            dom = str(c.get("domain") or "").lower()
            name = str(c.get("name") or "").strip()
            val = str(c.get("value") or "").strip()
            if not name or not val:
                continue
            if any(d in dom for d in domains):
                found[name] = val
        if found:
            break
    return found


def _eval_js_str(cdp: _LoopbackCdpClient, expr: str) -> str:
    try:
        res = cdp.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        val = (res.get("result") or {}).get("value")
        return str(val) if val is not None else ""
    except (OSError, BrowserAuthError):
        return ""


def interactive_browser_sign_in(
    provider: str,
    *,
    timeout: float = 180.0,
) -> BrowserSignInResult:
    """Open an official sign-in popup window and capture post-login session tokens cleanly."""
    clean_provider = provider.strip().lower()
    if clean_provider not in ("psn", "hoyolab", "steam"):
        raise BrowserAuthError(f"unsupported sign-in provider: {provider!r}")
    if "PYTEST_CURRENT_TEST" in os.environ:
        return BrowserSignInResult(provider=clean_provider, secrets={}, cancelled=True)

    browser = find_chromium_browser()
    if browser is None:
        raise BrowserAuthError(
            "Microsoft Edge or Google Chrome was not found on this PC. Use the manual paste option below instead."
        )

    start_urls = {
        "psn": "https://www.playstation.com/en-us/",
        "hoyolab": "https://www.hoyolab.com/home",
        "steam": "https://steamcommunity.com/dev/apikey",
    }
    port = _pick_free_loopback_port()
    profile_dir = Path(tempfile.mkdtemp(prefix=f"at_signin_{clean_provider}_"))
    proc: subprocess.Popen[bytes] | None = None
    cdp: _LoopbackCdpClient | None = None
    try:
        cmd = [
            str(browser),
            f"--app={start_urls[clean_provider]}",
            f"--user-data-dir={profile_dir}",
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            "--window-size=540,760",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = _discover_page_ws(port, timeout=14.0)
        cdp = _LoopbackCdpClient(ws_url, timeout=4.0)
        try:
            cdp.call("Network.enable")
        except (OSError, BrowserAuthError):
            pass

        deadline = time.monotonic() + max(15.0, float(timeout))
        saw_sony_signin = False
        psn_navigated_sso = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return BrowserSignInResult(provider=clean_provider, secrets={}, cancelled=True)

            if clean_provider == "psn":
                cookies = _extract_cookies_map(cdp, domains=("sony.com", "playstation.com"))
                npsso = cookies.get("npsso", "")
                if len(npsso) >= 32:
                    return BrowserSignInResult(provider="psn", secrets={"psn_npsso": npsso})
                cur_url = _eval_js_str(cdp, "window.location.href").lower()
                if "id.sonyentertainmentnetwork.com" in cur_url or "ca.account.sony.com" in cur_url:
                    saw_sony_signin = True
                if "ca.account.sony.com/api/v1/ssocookie" in cur_url:
                    body_txt = _eval_js_str(cdp, "document.body ? document.body.innerText : ''")
                    m = _NPSSO_JSON_RE.search(body_txt)
                    if m:
                        return BrowserSignInResult(provider="psn", secrets={"psn_npsso": m.group(1)})
                    if '"error"' in body_txt:
                        # Not logged in yet — send back to Sony's working en-us homepage cleanly
                        psn_navigated_sso = False
                        saw_sony_signin = False
                        try:
                            cdp.call("Page.navigate", {"url": "https://www.playstation.com/en-us/"})
                        except (OSError, BrowserAuthError):
                            pass
                # Once Sony finishes login and returns to playstation.com, fetch the ssocookie endpoint
                elif (
                    saw_sony_signin
                    and not psn_navigated_sso
                    and ("playstation.com" in cur_url)
                    and ("signin" not in cur_url and "login" not in cur_url and "auth" not in cur_url)
                ):
                    psn_navigated_sso = True
                    try:
                        cdp.call("Page.navigate", {"url": "https://ca.account.sony.com/api/v1/ssocookie"})
                    except (OSError, BrowserAuthError):
                        pass

            elif clean_provider == "hoyolab":
                cookies = _extract_cookies_map(cdp, domains=("hoyolab.com", "hoyoverse.com"))
                ltuid = cookies.get("ltuid_v2") or cookies.get("ltuid") or ""
                ltoken = cookies.get("ltoken_v2") or cookies.get("ltoken") or ""
                if ltuid.isdigit() and len(ltoken) >= 16:
                    hoyo_name = _eval_js_str(
                        cdp,
                        "(document.querySelector('.mhy-account-center-header__name, .user-name, [class*=\"nickname\"]') || {}).textContent || ''",
                    ).strip()[:60]
                    return BrowserSignInResult(
                        provider="hoyolab",
                        secrets={"hoyolab_ltuid": ltuid, "hoyolab_ltoken": ltoken},
                        account_label=hoyo_name or None,
                    )

            elif clean_provider == "steam":
                cur_url = _eval_js_str(cdp, "window.location.href").lower()
                if "steamcommunity.com/dev/apikey" in cur_url or "steamcommunity.com/dev/registerkey" in cur_url:
                    body_txt = _eval_js_str(
                        cdp,
                        "(document.getElementById('bodyContents_ex') || document.body) ? (document.getElementById('bodyContents_ex') || document.body).innerText : ''",
                    )
                    m = _STEAM_KEY_RE.search(body_txt) or _STEAM_HEX32_RE.search(body_txt)
                    if m:
                        steam_name = _eval_js_str(
                            cdp,
                            "(document.getElementById('account_pulldown') || {}).innerText || ''",
                        ).strip()[:60]
                        return BrowserSignInResult(
                            provider="steam",
                            secrets={"steam_api_key": m.group(1)},
                            account_label=steam_name or None,
                        )

            time.sleep(0.8)

        raise BrowserAuthError("Sign-in timed out. Close the window and try again whenever you're ready.")
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(profile_dir, ignore_errors=True)
