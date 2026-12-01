"""Real-time Spotify MPRIS DBus watcher using Gio + GLib."""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from gi.repository import Gio, GLib

SPOTIFY_BUS = "org.mpris.MediaPlayer2.spotify"
MPRIS_PATH = "/org/mpris/MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

_TRACK_ID_RE = re.compile(r"([A-Za-z0-9]{22})$")


@dataclass
class TrackState:
    running: bool = False
    status: str = "Stopped"  # Playing | Paused | Stopped
    track_uri: str = ""
    spotify_id: str = ""
    title: str = ""
    artists: list[str] = field(default_factory=list)
    album: str = ""
    art_url: str = ""
    length_ms: int = 0
    rate: float = 1.0
    base_position_ms: int = 0
    sampled_mono: float = 0.0

    @property
    def artist_text(self) -> str:
        return ", ".join(a for a in self.artists if a)

    def current_position_ms(self) -> int:
        if not self.running:
            return 0
        if self.status != "Playing":
            return max(0, self.base_position_ms)
        elapsed_ms = (time.monotonic() - self.sampled_mono) * 1000.0 * max(0.25, self.rate)
        pos = int(round(self.base_position_ms + elapsed_ms))
        if self.length_ms > 0:
            return max(0, min(self.length_ms, pos))
        return max(0, pos)


def extract_spotify_track_id(track_uri: str, url: str = "") -> str:
    for candidate in (url, track_uri):
        if not candidate:
            continue
        m = _TRACK_ID_RE.search(candidate.split("?", 1)[0])
        if m:
            return m.group(1)
    return ""


class SpotifyMprisWatcher:
    """Listens to org.mpris.MediaPlayer2.spotify signals and syncs exact playback position."""

    def __init__(self, on_track_change: Callable[[TrackState], None], on_state_update: Callable[[TrackState], None]) -> None:
        self._on_track_change = on_track_change
        self._on_state_update = on_state_update
        self._lock = threading.Lock()
        self._state = TrackState()
        self._bus: Gio.DBusConnection | None = None
        self._loop: GLib.MainLoop | None = None
        self._sub_ids: list[int] = []
        self._last_track_sig: tuple[str, str, int] = ("", "", 0)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self) -> None:
        if self._loop is not None:
            try:
                self._loop.quit()
            except Exception:
                pass

    def get_state(self) -> TrackState:
        with self._lock:
            s = self._state
            return TrackState(
                running=s.running,
                status=s.status,
                track_uri=s.track_uri,
                spotify_id=s.spotify_id,
                title=s.title,
                artists=list(s.artists),
                album=s.album,
                art_url=s.art_url,
                length_ms=s.length_ms,
                rate=s.rate,
                base_position_ms=s.base_position_ms,
                sampled_mono=s.sampled_mono,
            )

    def _run(self) -> None:
        self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._loop = GLib.MainLoop()

        self._sub_ids.append(
            self._bus.signal_subscribe(
                SPOTIFY_BUS, PROPS_IFACE, "PropertiesChanged", MPRIS_PATH,
                None, Gio.DBusSignalFlags.NONE, self._on_props_changed, None,
            )
        )
        self._sub_ids.append(
            self._bus.signal_subscribe(
                SPOTIFY_BUS, PLAYER_IFACE, "Seeked", MPRIS_PATH,
                None, Gio.DBusSignalFlags.NONE, self._on_seeked, None,
            )
        )
        self._sub_ids.append(
            self._bus.signal_subscribe(
                "org.freedesktop.DBus", "org.freedesktop.DBus", "NameOwnerChanged", "/org/freedesktop/DBus",
                SPOTIFY_BUS, Gio.DBusSignalFlags.NONE, self._on_name_owner_changed, None,
            )
        )

        self._poll_full_state()
        GLib.timeout_add(400, self._periodic_position_sync)
        self._loop.run()

    def _on_name_owner_changed(self, _conn, _sender, _path, _iface, _signal, params, _user_data) -> None:
        _name, _old, new_owner = params.unpack()
        if not new_owner:
            with self._lock:
                self._state = TrackState()
                self._last_track_sig = ("", "", 0)
            self._on_track_change(self.get_state())
        else:
            self._poll_full_state()

    def _on_props_changed(self, _conn, _sender, _path, _iface, _signal, params, _user_data) -> None:
        iface_name, changed, _invalidated = params.unpack()
        if iface_name != PLAYER_IFACE:
            return
        self._apply_properties(changed)
        # Refresh exact Position after metadata/status changes
        if "PlaybackStatus" in changed or "Metadata" in changed:
            self._refresh_position_only()

    def _on_seeked(self, _conn, _sender, _path, _iface, _signal, params, _user_data) -> None:
        (pos_us,) = params.unpack()
        with self._lock:
            self._state.base_position_ms = max(0, int(pos_us // 1000))
            self._state.sampled_mono = time.monotonic()
        self._on_state_update(self.get_state())

    def _periodic_position_sync(self) -> bool:
        with self._lock:
            should_sync = self._state.running and self._state.status == "Playing"
        if should_sync:
            self._refresh_position_only()
        elif not self._state.running:
            # Check lazily in case Spotify started right before signal subscription
            self._poll_full_state()
        return True

    def _refresh_position_only(self) -> None:
        if not self._bus:
            return
        try:
            res = self._bus.call_sync(
                SPOTIFY_BUS, MPRIS_PATH, PROPS_IFACE, "Get",
                GLib.Variant("(ss)", (PLAYER_IFACE, "Position")),
                GLib.VariantType("(v)"),
                Gio.DBusCallFlags.NONE, 300, None,
            )
            (pos_us,) = res.unpack()
            now = time.monotonic()
            with self._lock:
                projected = self._state.current_position_ms()
                actual = max(0, int(pos_us // 1000))
                # Update anchor if drift > 20ms or always re-anchor cleanly
                if abs(actual - projected) > 15 or self._state.status != "Playing":
                    self._state.base_position_ms = actual
                    self._state.sampled_mono = now
        except Exception:
            pass

    def _poll_full_state(self) -> None:
        if not self._bus:
            return
        try:
            res = self._bus.call_sync(
                SPOTIFY_BUS, MPRIS_PATH, PROPS_IFACE, "GetAll",
                GLib.Variant("(s)", (PLAYER_IFACE,)),
                GLib.VariantType("(a{sv})"),
                Gio.DBusCallFlags.NONE, 400, None,
            )
            (props,) = res.unpack()
            self._apply_properties(props)
        except Exception:
            with self._lock:
                was_running = self._state.running
                if was_running:
                    self._state = TrackState()
                    self._last_track_sig = ("", "", 0)
            if was_running:
                self._on_track_change(self.get_state())

    def _apply_properties(self, props: dict) -> None:
        track_changed = False
        now = time.monotonic()
        with self._lock:
            self._state.running = True
            if "PlaybackStatus" in props:
                st = str(props["PlaybackStatus"])
                if self._state.status == "Playing" and st != "Playing":
                    self._state.base_position_ms = self._state.current_position_ms()
                self._state.status = st
                self._state.sampled_mono = now
            if "Rate" in props:
                try:
                    self._state.rate = float(props["Rate"])
                except Exception:
                    pass
            if "Position" in props:
                self._state.base_position_ms = max(0, int(props["Position"]) // 1000)
                self._state.sampled_mono = now
            if "Metadata" in props:
                meta = props["Metadata"] or {}
                track_uri = str(meta.get("mpris:trackid") or "")
                url = str(meta.get("xesam:url") or "")
                title = str(meta.get("xesam:title") or "")
                artists_raw = meta.get("xesam:artist") or []
                artists = [str(a) for a in artists_raw] if isinstance(artists_raw, (list, tuple)) else [str(artists_raw)]
                album = str(meta.get("xesam:album") or "")
                art_url = str(meta.get("mpris:artUrl") or "")
                length_ms = max(0, int(meta.get("mpris:length") or 0) // 1000)
                spotify_id = extract_spotify_track_id(track_uri, url)

                sig = (title, ", ".join(artists), length_ms)
                if sig != self._last_track_sig and title:
                    self._last_track_sig = sig
                    track_changed = True
                    # Reset position anchor on track transition if Position wasn't included
                    if "Position" not in props:
                        self._state.base_position_ms = 0
                        self._state.sampled_mono = now

                self._state.track_uri = track_uri
                self._state.spotify_id = spotify_id
                self._state.title = title
                self._state.artists = artists
                self._state.album = album
                self._state.art_url = art_url
                self._state.length_ms = length_ms

        snap = self.get_state()
        if track_changed:
            self._on_track_change(snap)
        else:
            self._on_state_update(snap)

    def _call_player(self, method: str, args: GLib.Variant | None = None) -> None:
        if not self._bus:
            return
        try:
            self._bus.call_sync(
                SPOTIFY_BUS, MPRIS_PATH, PLAYER_IFACE, method,
                args, None, Gio.DBusCallFlags.NONE, 400, None,
            )
        except Exception:
            pass

    def play_pause(self) -> None:
        self._call_player("PlayPause")

    def next_track(self) -> None:
        self._call_player("Next")

    def prev_track(self) -> None:
        self._call_player("Previous")

    def seek_to_ms(self, pos_ms: int) -> None:
        with self._lock:
            track_uri = self._state.track_uri
        if not track_uri:
            return
        pos_us = max(0, int(pos_ms)) * 1000
        self._call_player("SetPosition", GLib.Variant("(ox)", (track_uri, pos_us)))
        with self._lock:
            self._state.base_position_ms = max(0, int(pos_ms))
            self._state.sampled_mono = time.monotonic()
        self._on_state_update(self.get_state())
