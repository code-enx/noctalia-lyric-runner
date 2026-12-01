#!/usr/bin/env python3
"""Noctalia Lyric Runner companion daemon.

Manages:
  - Real-time Spotify MPRIS DBus tracking
  - Multi-provider exact-duration synced lyrics & caching
  - Spotify Web API OAuth 2.0 PKCE Liked Songs integration
  - 60 FPS PyQt6 QPainter ui.pixelStream frame server (SOCK_SEQPACKET + memfd)
  - Localhost HTTP JSON control & state server for Noctalia Luau scripts
"""

from __future__ import annotations

import array
import fcntl
import hashlib
import http.server
import json
import mmap
import os
import signal
import socket
import socketserver
import sys
import threading
import time
from pathlib import Path
from urllib.request import Request, urlopen

# Ensure headless Qt QPainter works even before/without QPA display access
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QTimer, Qt
from PyQt6.QtGui import QGuiApplication

# Add plugin root to sys.path
PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from backend.lyrics_engine import LyricsEngine, LyricsResult, split_title_for_display
from backend.mpris_watcher import SpotifyMprisWatcher, TrackState
from backend.renderer import LyricBarRenderer
from backend.spotify_auth import SpotifyAuthManager

HEIGHT_PX = 34
ART_MAX_BYTES = 8 * 1024 * 1024


class PixelStreamServer:
    """Serves live RGBA frames to Noctalia ui.pixelStream over SOCK_SEQPACKET + memfd."""

    def __init__(self, sock_path: Path, on_need_frame) -> None:
        self.sock_path = sock_path
        self.on_need_frame = on_need_frame
        self._stopped = threading.Event()
        self._cond = threading.Condition()
        self._latest_bytes: bytes | None = None
        self._latest_dims: tuple[int, int] = (500, 27)
        self._version = 0
        self._client: socket.socket | None = None
        self._lock_file = None

        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.sock_path.unlink()
        except FileNotFoundError:
            pass

        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        old_umask = os.umask(0o177)
        try:
            self.server.bind(str(self.sock_path))
        finally:
            os.umask(old_umask)
        self.server.listen(2)
        self.server.settimeout(0.3)

    def push_frame(self, data: bytes, width: int, height: int) -> None:
        with self._cond:
            self._latest_bytes = data
            self._latest_dims = (width, height)
            self._version += 1
            self._cond.notify_all()

    def reset_connection(self) -> None:
        c = self._client
        if c is not None:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def start(self) -> None:
        threading.Thread(target=self._serve_loop, daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()
        with self._cond:
            self._cond.notify_all()
        self.reset_connection()
        try:
            self.server.close()
        except OSError:
            pass
        try:
            self.sock_path.unlink()
        except FileNotFoundError:
            pass

    def _recv_msg(self, client: socket.socket, deadline: float | None = None) -> tuple[int, int] | None:
        while not self._stopped.is_set():
            if deadline is not None and time.monotonic() >= deadline:
                return None
            try:
                data, ancillary, flags, _ = client.recvmsg(8, socket.CMSG_SPACE(16), socket.MSG_CMSG_CLOEXEC)
            except socket.timeout:
                continue
            except OSError:
                return None
            for level, kind, val in ancillary:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    fds = array.array("i")
                    fds.frombytes(val[: len(val) // fds.itemsize * fds.itemsize])
                    for fd in fds:
                        os.close(fd)
            if len(data) != 8 or ancillary or (flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)):
                return None
            return socket.struct.unpack("<II", data) if hasattr(socket, "struct") else __import__("struct").unpack("<II", data)
        return None

    def _stream_client(self, client: socket.socket) -> None:
        import struct

        if self._recv_msg(client, deadline=time.monotonic() + 2.0) != (1, 1):
            return

        with self._cond:
            if self._latest_bytes is None:
                self.on_need_frame()
            w, h = self._latest_dims

        size = w * h * 4
        fd = os.memfd_create("lyric-runner-pixels", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        try:
            os.ftruncate(fd, size)
            fcntl.fcntl(fd, fcntl.F_ADD_SEALS, fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL)
            with mmap.mmap(fd, size, access=mmap.ACCESS_WRITE) as buf:
                sent_ver = -1
                attached = False
                while self._recv_msg(client) == (2, 0):
                    with self._cond:
                        self._cond.wait_for(
                            lambda: self._stopped.is_set()
                            or (self._latest_bytes is not None and self._version != sent_ver and self._latest_dims == (w, h))
                            or self._latest_dims != (w, h),
                            timeout=0.5,
                        )
                        if self._stopped.is_set():
                            return
                        if self._latest_dims != (w, h):
                            # Dimension changed; close cleanly so Noctalia reconnects with fresh memfd
                            return
                        if self._latest_bytes is None or self._version == sent_ver:
                            continue
                        frame_bytes = self._latest_bytes
                        sent_ver = self._version

                    if len(frame_bytes) != size:
                        return
                    buf[:] = frame_bytes
                    if not attached:
                        msg = struct.pack("<IIII", 1, 0, w, h)
                        rights = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [fd]))]
                        if client.sendmsg([msg], rights) != len(msg):
                            return
                        attached = True
                    if client.send(struct.pack("<II", 2, 0)) != 8:
                        return
        finally:
            os.close(fd)

    def _serve_loop(self) -> None:
        import struct

        while not self._stopped.is_set():
            try:
                client, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with client:
                try:
                    creds = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                    if struct.unpack("3i", creds)[1] != os.geteuid():
                        continue
                except OSError:
                    continue
                self._client = client
                client.settimeout(0.25)
                try:
                    self._stream_client(client)
                except OSError:
                    pass
                finally:
                    if self._client is client:
                        self._client = None


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class LyricRunnerDaemon:
    def __init__(self, data_dir: Path, cache_dir: Path) -> None:
        self.data_dir = data_dir
        self.cache_dir = cache_dir
        self.art_dir = cache_dir / "art"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.art_dir.mkdir(parents=True, exist_ok=True)

        self.runtime_path = self.data_dir / "runtime.json"
        self.sock_path = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / f"noctalia-lyric-runner-{os.getpid()}.sock"

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_render = threading.Event()

        self.renderer = LyricBarRenderer()
        self.lyrics_engine = LyricsEngine(cache_dir=self.cache_dir, data_dir=self.data_dir)
        self.spotify_auth = SpotifyAuthManager(data_dir=self.data_dir, on_auth_change=self._on_auth_change)
        self.mpris = SpotifyMprisWatcher(on_track_change=self._on_track_change, on_state_update=self._on_state_update)

        # Config
        self.cfg_width = 500
        self.cfg_height = 27
        self.cfg_show_art = False
        self.cfg_hide_when_stopped = False
        self.cfg_heart_mode = "rose"
        self.cfg_desktop_fallback = True
        self.cfg_colors: dict[str, str] = {}

        # Active state
        self.track = TrackState()
        self.lyrics = LyricsResult(status="idle")
        self.liked = False
        self.art_local_path: Path | None = None
        self.toast_msg = ""
        self.toast_ts = 0.0
        self._lookup_seq = 0

        self.pixel_server = PixelStreamServer(self.sock_path, on_need_frame=self._render_one_now)
        self.http_server: ThreadingHTTPServer | None = None
        self.http_port = 0

    def _set_toast(self, msg: str) -> None:
        self.toast_msg = msg
        self.toast_ts = time.time()

    def _on_auth_change(self) -> None:
        tr = self.mpris.get_state()
        if tr.spotify_id:
            threading.Thread(target=self._refresh_liked_async, args=(tr.spotify_id,), daemon=True).start()
        self._wake_render.set()

    def _on_track_change(self, tr: TrackState) -> None:
        with self._lock:
            self.track = tr
            self._lookup_seq += 1
            seq = self._lookup_seq
            if tr.running and tr.title:
                self.lyrics = LyricsResult(status="loading")
                self.liked = False
            else:
                self.lyrics = LyricsResult(status="idle")
                self.liked = False
                self.art_local_path = None
                self.renderer.update_album_art("", None)
        self._wake_render.set()

        if tr.running and tr.title:
            threading.Thread(target=self._fetch_lyrics_async, args=(seq, tr, False), daemon=True).start()
            if tr.art_url:
                threading.Thread(target=self._fetch_art_async, args=(seq, tr.art_url), daemon=True).start()
            if tr.spotify_id:
                threading.Thread(target=self._refresh_liked_async, args=(tr.spotify_id,), daemon=True).start()

    def _on_state_update(self, tr: TrackState) -> None:
        with self._lock:
            self.track = tr
        self._wake_render.set()

    def _refresh_liked_async(self, spotify_id: str) -> None:
        is_liked = self.spotify_auth.check_liked(spotify_id)
        with self._lock:
            if self.track.spotify_id == spotify_id:
                self.liked = is_liked
                self.renderer.trigger_heart(is_liked, animate_burst=False)
        self._wake_render.set()

    def _fetch_lyrics_async(self, seq: int, tr: TrackState, force: bool) -> None:
        res = self.lyrics_engine.lookup(tr.title, tr.artist_text, tr.album, tr.length_ms, force_refresh=force)
        with self._lock:
            if seq == self._lookup_seq:
                self.lyrics = res
        self._wake_render.set()

    def _fetch_art_async(self, seq: int, art_url: str) -> None:
        if not art_url:
            return
        local_path: Path | None = None
        if art_url.startswith("file://"):
            p = Path(art_url[7:])
            if p.exists():
                local_path = p
        elif art_url.startswith(("http://", "https://")):
            digest = hashlib.sha256(art_url.encode("utf-8")).hexdigest()[:24]
            cached = self.art_dir / f"{digest}.img"
            if cached.exists() and cached.stat().st_size > 0:
                local_path = cached
            else:
                try:
                    req = Request(art_url, headers={"User-Agent": "NoctaliaLyricRunner/1.0"})
                    with urlopen(req, timeout=6) as resp:
                        data = resp.read(ART_MAX_BYTES + 1)
                    if 0 < len(data) <= ART_MAX_BYTES:
                        tmp = cached.with_suffix(".tmp")
                        tmp.write_bytes(data)
                        tmp.replace(cached)
                        local_path = cached
                except Exception:
                    pass
        with self._lock:
            if seq == self._lookup_seq:
                self.art_local_path = local_path
                self.renderer.update_album_art(art_url, local_path)
        self._wake_render.set()

    def _render_one_now(self) -> None:
        with self._lock:
            tr = self.track
            lyr = self.lyrics
            liked = self.liked
        pos_ms = tr.current_position_ms()
        frame = self.renderer.render_frame(
            running=tr.running and bool(tr.title),
            status=tr.status,
            title=tr.title,
            artist=tr.artist_text,
            pos_ms=pos_ms,
            length_ms=tr.length_ms,
            lyrics=lyr,
            liked=liked,
        )
        self.pixel_server.push_frame(frame, self.renderer.width, self.renderer.height)

    def apply_config(self, payload: dict) -> None:
        dim_changed = False
        with self._lock:
            if "width" in payload:
                w = max(320, min(820, int(payload["width"])))
                if w != self.cfg_width:
                    self.cfg_width = w
                    dim_changed = True
            if "height" in payload:
                h = max(24, min(40, int(payload["height"])))
                if h != self.cfg_height:
                    self.cfg_height = h
                    dim_changed = True
            if "show_album_art" in payload:
                self.cfg_show_art = bool(payload["show_album_art"])
            if "hide_when_stopped" in payload:
                self.cfg_hide_when_stopped = bool(payload["hide_when_stopped"])
            if "heart_color_mode" in payload:
                self.cfg_heart_mode = str(payload["heart_color_mode"] or "rose")
            if "use_desktop_fallback" in payload:
                self.cfg_desktop_fallback = bool(payload["use_desktop_fallback"])
            if "spotify_client_id" in payload:
                self.spotify_auth.set_client_id(str(payload["spotify_client_id"] or ""))
            if isinstance(payload.get("colors"), dict):
                self.cfg_colors = {str(k): str(v) for k, v in payload["colors"].items() if v}

            self.renderer.set_dimensions(self.cfg_width, self.cfg_height, self.cfg_show_art)
            self.renderer.set_palette(self.cfg_colors, self.cfg_heart_mode)
        if dim_changed:
            self.pixel_server.reset_connection()
        self._wake_render.set()

    def toggle_like(self) -> dict:
        with self._lock:
            tr = self.track
            new_liked = not self.liked
            self.liked = new_liked
            self.renderer.trigger_heart(new_liked, animate_burst=True)
            fallback = self.cfg_desktop_fallback
        self._wake_render.set()

        if not tr.spotify_id:
            msg = "No active Spotify track detected"
            self._set_toast(msg)
            return {"ok": False, "liked": self.liked, "message": msg}

        ok, msg = self.spotify_auth.set_liked(tr.spotify_id, new_liked, desktop_fallback=fallback)
        self._set_toast(msg)
        return {"ok": ok, "liked": self.liked, "connected": self.spotify_auth.is_connected(), "message": msg}

    def handle_pointer(self, payload: dict) -> dict:
        ev = str(payload.get("event") or "")
        nx = float(payload.get("x") or 0.5)
        dy = float(payload.get("dy") or 0.0)
        zone = self.renderer.hit_zone(nx)

        if ev == "move":
            self.renderer.hover_zone = zone
            self._wake_render.set()
            return {"ok": True, "zone": zone}
        if ev == "leave":
            self.renderer.hover_zone = ""
            self._wake_render.set()
            return {"ok": True}
        if ev == "down":
            if zone == "heart":
                res = self.toggle_like()
                res["action"] = "heart"
                return res
            if zone == "track":
                return {"ok": True, "action": "open_panel"}
            return {"ok": True}
        if ev == "scroll" and zone == "lyric":
            # Scroll on lyric stage adjusts sync offset by 100ms
            delta = -100 if dy > 0 else 100
            with self._lock:
                tr = self.track
                key = self.lyrics_engine.track_key(tr.title, tr.artist_text, tr.length_ms)
                new_off = self.lyrics_engine.adjust_offset(key, delta)
                self.lyrics.offset_ms = new_off
            self._set_toast(f"Lyrics offset: {new_off:+d} ms")
            self._wake_render.set()
            return {"ok": True, "action": "offset", "offset_ms": new_off}
        return {"ok": True}

    def handle_action(self, payload: dict) -> dict:
        act = str(payload.get("action") or "")
        if act == "toggle_like":
            return self.toggle_like()
        if act == "play_pause":
            self.mpris.play_pause()
            return {"ok": True}
        if act == "next":
            self.mpris.next_track()
            return {"ok": True}
        if act == "prev":
            self.mpris.prev_track()
            return {"ok": True}
        if act == "seek":
            pos_ms = int(payload.get("position_ms") or 0)
            self.mpris.seek_to_ms(pos_ms)
            return {"ok": True}
        if act == "offset":
            delta = int(payload.get("delta_ms") or 0)
            with self._lock:
                tr = self.track
                key = self.lyrics_engine.track_key(tr.title, tr.artist_text, tr.length_ms)
                new_off = self.lyrics_engine.adjust_offset(key, delta)
                self.lyrics.offset_ms = new_off
            self._wake_render.set()
            return {"ok": True, "offset_ms": new_off}
        if act == "reset_offset":
            with self._lock:
                tr = self.track
                key = self.lyrics_engine.track_key(tr.title, tr.artist_text, tr.length_ms)
                self.lyrics.offset_ms = self.lyrics_engine.reset_offset(key)
            self._wake_render.set()
            return {"ok": True, "offset_ms": 0}
        if act == "refresh_lyrics":
            with self._lock:
                tr = self.track
                self._lookup_seq += 1
                seq = self._lookup_seq
                self.lyrics = LyricsResult(status="loading")
            self._wake_render.set()
            if tr.running and tr.title:
                threading.Thread(target=self._fetch_lyrics_async, args=(seq, tr, True), daemon=True).start()
            return {"ok": True}
        if act == "start_auth":
            cid = str(payload.get("client_id") or "")
            ok, msg = self.spotify_auth.start_oauth_flow(cid)
            self._set_toast(msg)
            return {"ok": ok, "message": msg}
        if act == "disconnect_auth":
            self.spotify_auth.disconnect()
            self._set_toast("Disconnected Spotify Web API")
            return {"ok": True}
        if act == "save_client_id":
            cid = str(payload.get("client_id") or "")
            self.spotify_auth.set_client_id(cid)
            self._set_toast("Saved Spotify Client ID")
            return {"ok": True}
        return {"ok": False, "error": "Unknown action"}

    def get_snapshot(self) -> dict:
        with self._lock:
            tr = self.track
            lyr = self.lyrics
            liked = self.liked
            art_path = str(self.art_local_path) if self.art_local_path else ""
            w = self.cfg_width
            h = self.cfg_height
            hide_stopped = self.cfg_hide_when_stopped

        pos_ms = tr.current_position_ms()
        eff_pos = max(0, pos_ms + lyr.offset_ms)
        active_idx = self.renderer._select_line_index(lyr.lines, eff_pos) if lyr.lines else None
        main_title, sub_tag = split_title_for_display(tr.title)
        return {
            "running": tr.running and bool(tr.title),
            "status": tr.status,
            "title": tr.title,
            "main_title": main_title,
            "sub_tag": sub_tag,
            "artist": tr.artist_text,
            "album": tr.album,
            "spotify_id": tr.spotify_id,
            "art_path": art_path,
            "position_ms": pos_ms,
            "length_ms": tr.length_ms,
            "liked": liked,
            "hide_when_stopped": hide_stopped,
            "socket_path": str(self.sock_path),
            "http_port": self.http_port,
            "width": w,
            "height": h,
            "auth": {
                "connected": self.spotify_auth.is_connected(),
                "in_progress": self.spotify_auth.is_auth_in_progress(),
                "client_id": self.spotify_auth.get_client_id(),
                "last_error": self.spotify_auth.last_error,
            },
            "toast": self.toast_msg if (time.time() - self.toast_ts < 5.0) else "",
            "lyrics": {
                "status": lyr.status,
                "source": lyr.source,
                "instrumental": lyr.instrumental,
                "offset_ms": lyr.offset_ms,
                "active_index": -1 if active_idx is None else active_idx,
                "has_words": any(bool(ln.words) for ln in lyr.lines),
                "lines": [{"time_ms": ln.time_ms, "text": ln.text} for ln in lyr.lines],
                "plain": lyr.plain,
            },
        }

    def _start_http_server(self) -> None:
        daemon = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                return

            def _send_json(self, code: int, obj: dict) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if n <= 0 or n > 262144:
                        return {}
                    return json.loads(self.rfile.read(n).decode("utf-8"))
                except Exception:
                    return {}

            def do_GET(self) -> None:
                if self.path.startswith("/state"):
                    self._send_json(200, daemon.get_snapshot())
                elif self.path.startswith("/health"):
                    self._send_json(200, {"ok": True, "pid": os.getpid()})
                else:
                    self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:
                body = self._read_json()
                if self.path.startswith("/config"):
                    daemon.apply_config(body)
                    self._send_json(200, {"ok": True, "socket_path": str(daemon.sock_path), "width": daemon.cfg_width, "height": daemon.cfg_height})
                elif self.path.startswith("/pointer"):
                    self._send_json(200, daemon.handle_pointer(body))
                elif self.path.startswith("/action"):
                    self._send_json(200, daemon.handle_action(body))
                else:
                    self._send_json(404, {"error": "not found"})

        self.http_server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http_port = self.http_server.server_address[1]
        threading.Thread(target=self.http_server.serve_forever, daemon=True).start()

    def _write_runtime_info(self) -> None:
        tmp = self.runtime_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({
                "pid": os.getpid(),
                "http_port": self.http_port,
                "socket_path": str(self.sock_path),
                "width": self.cfg_width,
                "height": self.cfg_height,
            }),
            encoding="utf-8",
        )
        tmp.replace(self.runtime_path)

    def run(self, app: QGuiApplication) -> None:
        self._start_http_server()
        self._write_runtime_info()
        self.pixel_server.start()
        self.mpris.start()

        timer = QTimer()
        timer.setTimerType(Qt.TimerType.PreciseTimer)

        def _tick() -> None:
            if self._stop_event.is_set():
                timer.stop()
                app.quit()
                return
            self._render_one_now()
            with self._lock:
                tr = self.track
                lyr = self.lyrics
            continuous = self.renderer.needs_continuous_frames(tr.status, None if not lyr.lines else lyr.lines[0])
            target_ms = 16 if continuous else 120
            if timer.interval() != target_ms:
                timer.setInterval(target_ms)

        timer.timeout.connect(_tick)
        timer.start(16)
        _tick()
        app.exec()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_render.set()
        self.mpris.stop()
        self.pixel_server.stop()
        if self.http_server is not None:
            try:
                self.http_server.shutdown()
                self.http_server.server_close()
            except Exception:
                pass
        try:
            self.runtime_path.unlink()
        except FileNotFoundError:
            pass


def main() -> None:
    if len(sys.argv) < 3:
        print("Usage: daemon.py <data_dir> <cache_dir>", file=sys.stderr)
        sys.exit(2)

    data_dir = Path(sys.argv[1]).expanduser()
    cache_dir = Path(sys.argv[2]).expanduser()

    # Initialize QGuiApplication on main thread for QFont/QFontMetrics/QPainter
    app = QGuiApplication(sys.argv[:1])

    daemon = LyricRunnerDaemon(data_dir=data_dir, cache_dir=cache_dir)

    def _sig_handler(_signum, _frame) -> None:
        daemon._stop_event.set()

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    try:
        daemon.run(app)
    finally:
        daemon.stop()


if __name__ == "__main__":
    main()
