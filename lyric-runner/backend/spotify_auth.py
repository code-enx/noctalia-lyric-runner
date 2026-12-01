"""Spotify Web API OAuth 2.0 PKCE & Liked Songs manager."""

from __future__ import annotations

import base64
import hashlib
import html
import http.server
import json
import os
import secrets
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"
REDIRECT_URI = "http://127.0.0.1:8888/callback"
SCOPES = "user-library-read user-library-modify"


class SpotifyAuthManager:
    def __init__(self, data_dir: Path, on_auth_change: Callable[[], None] | None = None) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.token_path = self.data_dir / "spotify_auth.json"
        self.local_likes_path = self.data_dir / "local_likes.json"
        self.on_auth_change = on_auth_change
        self._lock = threading.Lock()
        self._tokens: dict[str, str | float] = self._load_tokens()
        self._liked_cache: dict[str, bool] = {}
        self._local_likes: set[str] = self._load_local_likes()
        self._client_id: str = str(self._tokens.get("client_id") or "")
        self._oauth_server: http.server.HTTPServer | None = None
        self._auth_in_progress = False
        self.last_error: str = ""

    def _load_tokens(self) -> dict[str, str | float]:
        try:
            data = json.loads(self.token_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {}

    def _save_tokens(self) -> None:
        tmp = self.token_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self._tokens, f, indent=2)
        tmp.replace(self.token_path)

    def _load_local_likes(self) -> set[str]:
        try:
            data = json.loads(self.local_likes_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return set(str(x) for x in data)
        except Exception:
            pass
        return set()

    def _save_local_likes(self) -> None:
        try:
            tmp = self.local_likes_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(sorted(self._local_likes)), encoding="utf-8")
            tmp.replace(self.local_likes_path)
        except Exception:
            pass

    def set_client_id(self, client_id: str) -> None:
        cid = (client_id or "").strip()
        with self._lock:
            if cid and cid != self._client_id:
                self._client_id = cid
                self._tokens["client_id"] = cid
                self._save_tokens()

    def get_client_id(self) -> str:
        with self._lock:
            return self._client_id

    def is_connected(self) -> bool:
        with self._lock:
            return bool(self._tokens.get("refresh_token") or self._tokens.get("access_token"))

    def is_auth_in_progress(self) -> bool:
        return self._auth_in_progress

    def disconnect(self) -> None:
        with self._lock:
            cid = self._client_id
            self._tokens = {"client_id": cid} if cid else {}
            self._liked_cache.clear()
            self.last_error = ""
            try:
                self._save_tokens()
            except Exception:
                pass
        if self.on_auth_change:
            self.on_auth_change()

    def _ensure_access_token(self) -> str | None:
        with self._lock:
            access = str(self._tokens.get("access_token") or "")
            expires_at = float(self._tokens.get("expires_at") or 0.0)
            refresh = str(self._tokens.get("refresh_token") or "")
            client_id = self._client_id or str(self._tokens.get("client_id") or "")

        if access and time.time() < expires_at - 60:
            return access

        if not refresh or not client_id:
            return None

        form = urlencode({
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": client_id,
        }).encode("utf-8")
        req = Request(
            SPOTIFY_TOKEN_URL,
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            body = err.read().decode("utf-8", errors="replace")
            self.last_error = f"Token refresh failed ({err.code})"
            if err.code == 400 and "invalid_grant" in body:
                with self._lock:
                    self._tokens.pop("access_token", None)
                    self._tokens.pop("refresh_token", None)
                    self._save_tokens()
            return None
        except Exception as exc:
            self.last_error = f"Token refresh error: {exc}"
            return None

        with self._lock:
            self._tokens["access_token"] = data["access_token"]
            self._tokens["expires_at"] = time.time() + float(data.get("expires_in", 3600))
            if data.get("refresh_token"):
                self._tokens["refresh_token"] = data["refresh_token"]
            self._tokens["client_id"] = client_id
            self._save_tokens()
            self.last_error = ""
            return str(self._tokens["access_token"])

    def _api_request(self, method: str, path: str, body_obj: dict | None = None) -> tuple[int, str]:
        token = self._ensure_access_token()
        if not token:
            return 401, "Not connected"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        data = None
        if body_obj is not None:
            data = json.dumps(body_obj).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = Request(f"{SPOTIFY_API_BASE}{path}", data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=8) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except HTTPError as err:
            return err.code, err.read().decode("utf-8", errors="replace")
        except (URLError, TimeoutError, OSError) as exc:
            return 0, str(exc)

    def check_liked(self, track_id: str) -> bool:
        if not track_id:
            return False
        if not self.is_connected():
            return track_id in self._local_likes
        with self._lock:
            if track_id in self._liked_cache:
                return self._liked_cache[track_id]
        status, body = self._api_request("GET", f"/me/tracks/contains?ids={track_id}")
        if status == 200 and body:
            try:
                arr = json.loads(body)
                if isinstance(arr, list) and arr:
                    liked = bool(arr[0])
                    with self._lock:
                        self._liked_cache[track_id] = liked
                    return liked
            except Exception:
                pass
        return track_id in self._local_likes

    def set_liked(self, track_id: str, liked: bool, desktop_fallback: bool = True) -> tuple[bool, str]:
        if not track_id:
            return False, "No Spotify track ID"

        if self.is_connected():
            if liked:
                status, body = self._api_request("PUT", "/me/tracks", {"ids": [track_id]})
            else:
                status, body = self._api_request("DELETE", f"/me/tracks?ids={track_id}")
            if 200 <= status < 300:
                with self._lock:
                    self._liked_cache[track_id] = liked
                if liked:
                    self._local_likes.add(track_id)
                else:
                    self._local_likes.discard(track_id)
                self._save_local_likes()
                self.last_error = ""
                return True, "Added to Spotify Liked Songs" if liked else "Removed from Spotify Liked Songs"
            self.last_error = f"Spotify API {status}"
            return False, f"Spotify API error ({status})"

        # Not connected to Spotify Web API yet: record local state + optional X11 desktop shortcut
        if liked:
            self._local_likes.add(track_id)
        else:
            self._local_likes.discard(track_id)
        self._save_local_likes()

        if desktop_fallback:
            try:
                # Best-effort shortcut delivery if Spotify window exists in XWayland
                res = subprocess.run(
                    ["xdotool", "search", "--class", "spotify"],
                    capture_output=True, text=True, timeout=1.0, check=False,
                )
                win_ids = [w.strip() for w in res.stdout.splitlines() if w.strip()]
                if win_ids:
                    subprocess.run(
                        ["xdotool", "key", "--window", win_ids[-1], "alt+shift+b"],
                        capture_output=True, timeout=1.0, check=False,
                    )
            except Exception:
                pass

        return False, "Connect Spotify in the Lyric Runner panel to sync Liked Songs"

    def start_oauth_flow(self, client_id: str | None = None) -> tuple[bool, str]:
        cid = (client_id or self._client_id or "").strip()
        if not cid:
            return False, "Enter your Spotify Client ID first"
        self.set_client_id(cid)
        if self._auth_in_progress:
            return True, "Authorization already waiting in browser..."

        verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode("ascii")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        state_tok = secrets.token_urlsafe(16)

        manager = self
        done_event = threading.Event()

        class CallbackHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                return

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = parse_qs(parsed.query)
                err = (qs.get("error") or [""])[0]
                code = (qs.get("code") or [""])[0]
                recv_state = (qs.get("state") or [""])[0]

                if err or not code or recv_state != state_tok:
                    msg = f"Spotify authorization failed: {html.escape(err or 'state mismatch')}"
                    manager.last_error = msg
                    self.send_response(400)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(f"<html><body style='font-family:sans-serif;background:#111;color:#eee;padding:40px'><h2>{msg}</h2></body></html>".encode("utf-8"))
                    done_event.set()
                    return

                ok, detail = manager._exchange_code(cid, code, verifier)
                self.send_response(200 if ok else 500)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                title = "Spotify Connected!" if ok else "Connection Failed"
                body_color = "#1ED760" if ok else "#FF4D6D"
                self.wfile.write(
                    f"<html><body style='font-family:sans-serif;background:#121212;color:#fff;padding:48px;text-align:center'>"
                    f"<h1 style='color:{body_color}'>{title}</h1>"
                    f"<p>{html.escape(detail)}</p>"
                    f"<p style='color:#999'>You can close this browser tab and return to Noctalia.</p>"
                    f"</body></html>".encode("utf-8")
                )
                done_event.set()

        try:
            http.server.HTTPServer.allow_reuse_address = True
            server = http.server.HTTPServer(("127.0.0.1", 8888), CallbackHandler)
            server.timeout = 1.0
        except OSError as exc:
            return False, f"Cannot bind 127.0.0.1:8888: {exc}"

        self._oauth_server = server
        self._auth_in_progress = True

        def _serve() -> None:
            deadline = time.monotonic() + 180.0
            try:
                while not done_event.is_set() and time.monotonic() < deadline:
                    server.handle_request()
            finally:
                try:
                    server.server_close()
                except Exception:
                    pass
                self._oauth_server = None
                self._auth_in_progress = False
                if self.on_auth_change:
                    self.on_auth_change()

        threading.Thread(target=_serve, daemon=True).start()

        auth_url = f"{SPOTIFY_AUTH_URL}?" + urlencode({
            "client_id": cid,
            "response_type": "code",
            "redirect_uri": REDIRECT_URI,
            "scope": SCOPES,
            "state": state_tok,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        })
        subprocess.Popen(["xdg-open", auth_url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, "Opened Spotify login in browser..."

    def _exchange_code(self, client_id: str, code: str, verifier: str) -> tuple[bool, str]:
        form = urlencode({
            "client_id": client_id,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        }).encode("utf-8")
        req = Request(
            SPOTIFY_TOKEN_URL,
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            detail = err.read().decode("utf-8", errors="replace")
            self.last_error = f"Code exchange failed ({err.code})"
            return False, f"HTTP {err.code}: {detail}"
        except Exception as exc:
            self.last_error = str(exc)
            return False, str(exc)

        with self._lock:
            self._tokens = {
                "client_id": client_id,
                "access_token": data["access_token"],
                "refresh_token": data.get("refresh_token", ""),
                "expires_at": time.time() + float(data.get("expires_in", 3600)),
            }
            self._liked_cache.clear()
            self._save_tokens()
            self.last_error = ""
        return True, "Lyric Runner can now read and save your Spotify Liked Songs!"
