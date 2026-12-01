# Noctalia Lyric Runner

A 60 FPS animated top-bar Spotify lyric runner plugin for the [Noctalia](https://noctalia.dev) Wayland shell.

## Features

- **60 FPS Borderless Top-Bar Rendering**: Uses Noctalia's `ui.pixelStream` (`SOCK_SEQPACKET` + `memfd`) and PyQt6 `QPainter` to render subpixel-smooth animations directly inside the top bar, matching your Noctalia theme palette.
- **Smooth Lyric Runner Animations**:
  - Vertical slide, fade, and scale transitions (`easeOutCubic`) between lyric lines
  - Word-by-word and line-timed karaoke sweep with a soft feathered gradient edge
  - Smooth horizontal camera-follow with alpha edge fades for long lines
  - Animated 5-bar wave indicator and song progress hairline
- **Smart Song Title & Artist Sizing**: Automatically detects delimiters (`-`, `—`, `–`, `|`, `/`, `:`, `(...)`, `[...]`) to style suffixes smaller/muted and scales down or softly marquee-scrolls oversized titles.
- **Real-Time Spotify Sync**: Tracks `org.mpris.MediaPlayer2.spotify` via GLib/Gio D-Bus signals (`PropertiesChanged`, `Seeked`) and fetches duration/ISRC-matched lyrics from **lrcmux**, **LyricsPlus**, **LRCLIB**, **NetEase**, and **KuGou**.
- **One-Click Liked Songs Heart**: Vector outline heart that pops with a spring-bounce + particle burst into a filled heart when clicked, synced directly with your Spotify **Liked Songs** via OAuth 2.0 PKCE.
- **Compact Mini-Player Dropdown**: Clicking the song title/artist opens an attached mini-player card with album art, title, artist, timestamp, Like, Previous, Play/Pause, and Next controls.

## Requirements

- Noctalia (`plugin_api >= 52`)
- `python3`
- `python-pyqt6` (`PyQt6.QtGui`, `PyQt6.QtCore`)
- `python-gobject` (`gi.repository.Gio`, `GLib`)

## Installation

1. Clone this repository:
   ```bash
   git clone https://github.com/<your-username>/noctalia-lyric-runner.git
   ```
2. Add it as a Noctalia plugin source and enable the plugin:
   ```bash
   noctalia msg plugins source add local path /path/to/noctalia-lyric-runner
   noctalia msg plugins update local
   noctalia msg plugins enable enx/lyric-runner
   ```
3. Add `lyric_runner` to your top bar in Noctalia settings (or config):
   ```toml
   [widget.lyric_runner]
   type = "enx/lyric-runner:runner"
   ```

## Spotify Liked Songs Setup (OAuth 2.0 PKCE)

1. Create a free app at the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard).
2. Add `http://127.0.0.1:8888/callback` under **Redirect URIs** (click **Add**), check **Web API**, and click **Save**.
3. Copy your **Client ID** from the app's **Settings** and paste it into `spotify_client_id` in the plugin settings.
4. Authorize once when prompted to sync your real Spotify Liked Songs automatically.
