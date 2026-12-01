"""60 FPS PyQt6 QPainter renderer for the Noctalia top-bar Lyric Runner."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetricsF,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)

from backend.lyrics_engine import LyricLine, LyricsResult, split_title_for_display


def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else (hi if v > hi else v)


def _ease_out_cubic(t: float) -> float:
    t = _clamp(t, 0.0, 1.0)
    inv = 1.0 - t
    return 1.0 - inv * inv * inv


def _ease_in_out_sine(t: float) -> float:
    t = _clamp(t, 0.0, 1.0)
    return 0.5 - 0.5 * math.cos(math.pi * t)


def _spring_pop(t: float) -> float:
    """Damped spring overshoot from 1.0 -> ~1.40 -> ~0.93 -> 1.0."""
    if t <= 0.0 or t >= 1.0:
        return 1.0
    return 1.0 + 0.45 * math.exp(-5.5 * t) * math.sin(t * math.pi * 2.6)


def _lerp_color(c1: QColor, c2: QColor, t: float) -> QColor:
    t = _clamp(t, 0.0, 1.0)
    return QColor(
        int(c1.red() + (c2.red() - c1.red()) * t),
        int(c1.green() + (c2.green() - c1.green()) * t),
        int(c1.blue() + (c2.blue() - c1.blue()) * t),
        int(c1.alpha() + (c2.alpha() - c1.alpha()) * t),
    )


def _extract_dominant_color(img: QImage, fallback: QColor) -> QColor:
    if img.isNull():
        return fallback
    small = img.scaled(12, 12, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.FastTransformation)
    r_sum = g_sum = b_sum = weight_sum = 0.0
    for y in range(small.height()):
        for x in range(small.width()):
            c = small.pixelColor(x, y)
            h, s, v, _ = c.getHsvF()
            # Prefer vivid mid-brightness colors
            w = 0.1 + (s * 2.2) * (1.0 - abs(v - 0.55))
            r_sum += c.red() * w
            g_sum += c.green() * w
            b_sum += c.blue() * w
            weight_sum += w
    if weight_sum <= 0:
        return fallback
    return QColor(int(r_sum / weight_sum), int(g_sum / weight_sum), int(b_sum / weight_sum))


def _heart_path(cx: float, cy: float, size: float) -> QPainterPath:
    """Crisp symmetric vector heart centered at (cx, cy)."""
    s = size / 24.0
    p = QPainterPath()
    p.moveTo(cx, cy + 8.6 * s)
    p.cubicTo(cx - 1.4 * s, cy + 7.2 * s, cx - 10.5 * s, cy + 1.4 * s, cx - 10.5 * s, cy - 4.0 * s)
    p.cubicTo(cx - 10.5 * s, cy - 8.2 * s, cx - 6.8 * s, cy - 10.4 * s, cx - 3.6 * s, cy - 10.4 * s)
    p.cubicTo(cx - 1.6 * s, cy - 10.4 * s, cx - 0.4 * s, cy - 9.2 * s, cx, cy - 7.8 * s)
    p.cubicTo(cx + 0.4 * s, cy - 9.2 * s, cx + 1.6 * s, cy - 10.4 * s, cx + 3.6 * s, cy - 10.4 * s)
    p.cubicTo(cx + 6.8 * s, cy - 10.4 * s, cx + 10.5 * s, cy - 8.2 * s, cx + 10.5 * s, cy - 4.0 * s)
    p.cubicTo(cx + 10.5 * s, cy + 1.4 * s, cx + 1.4 * s, cy + 7.2 * s, cx, cy + 8.6 * s)
    p.closeSubpath()
    return p


@dataclass
class ThemePalette:
    primary: QColor
    secondary: QColor
    on_surface: QColor
    on_surface_variant: QColor
    surface_container: QColor
    heart_accent: QColor


class LyricBarRenderer:
    """Renders animated RGBA frames for Noctalia's top-bar ui.pixelStream."""

    def __init__(self) -> None:
        self.width = 500
        self.height = 27
        self.show_album_art = False
        self.font_family = "Adwaita Sans"

        self.palette = ThemePalette(
            primary=QColor("#89B4FA"),
            secondary=QColor("#CBA6F7"),
            on_surface=QColor("#F2F4F8"),
            on_surface_variant=QColor("#A6ADC8"),
            surface_container=QColor("#1E1E2E"),
            heart_accent=QColor("#FF4D6D"),
        )

        # Album art state
        self._art_url = ""
        self._art_img = QImage()
        self._prev_art_img = QImage()
        self._art_fade_start = 0.0
        self._glow_from = self.palette.primary
        self._glow_to = self.palette.primary
        self._glow_cur = self.palette.primary

        # Track change animation
        self._track_sig = ""
        self._track_anim_start = 0.0

        # Lyric transition animation
        self._cur_line_idx: int | None = None
        self._cur_line_text: str = ""
        self._prev_line_text: str = ""
        self._line_anim_start = 0.0
        self._lyric_camera_x = 0.0

        # Heart animation
        self._liked = False
        self._heart_burst_start = 0.0
        self._heart_hover_t = 0.0
        self._track_hover_t = 0.0
        self._lyric_hover_t = 0.0
        self._last_frame_mono = time.monotonic()

        # Pointer state
        self.hover_zone = ""  # "track" | "heart" | "lyric" | ""

        # Reusable scratch buffers for alpha-masked text
        self._scratch_line: QImage | None = None
        self._scratch_title: QImage | None = None

    def set_dimensions(self, width: int, height: int, show_album_art: bool) -> None:
        self.width = max(300, min(900, int(width)))
        self.height = max(28, min(48, int(height)))
        self.show_album_art = bool(show_album_art)

    def set_palette(self, colors: dict[str, str], heart_mode: str = "rose") -> None:
        def col(key: str, default: str) -> QColor:
            c = QColor(colors.get(key) or default)
            return c if c.isValid() else QColor(default)

        primary = col("primary", "#89B4FA")
        if heart_mode == "spotify":
            heart = QColor("#1ED760")
        elif heart_mode == "theme":
            heart = primary
        else:
            heart = QColor("#FF4D6D")

        self.palette = ThemePalette(
            primary=primary,
            secondary=col("secondary", "#CBA6F7"),
            on_surface=col("on_surface", "#F2F4F8"),
            on_surface_variant=col("on_surface_variant", "#A6ADC8"),
            surface_container=col("surface_container", "#1E1E2E"),
            heart_accent=heart,
        )

    def update_album_art(self, art_url: str, local_path: Path | None) -> None:
        if art_url == self._art_url:
            return
        self._art_url = art_url
        self._prev_art_img = self._art_img
        self._art_fade_start = time.monotonic()
        self._glow_from = self._glow_cur

        if local_path and local_path.exists():
            img = QImage(str(local_path))
            if not img.isNull():
                self._art_img = img.scaled(
                    52, 52, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation
                )
                self._glow_to = _extract_dominant_color(self._art_img, self.palette.primary)
                return
        self._art_img = QImage()
        self._glow_to = self.palette.primary

    def trigger_heart(self, liked: bool, animate_burst: bool = True) -> None:
        self._liked = liked
        if animate_burst:
            self._heart_burst_start = time.monotonic()

    def layout_zones(self) -> tuple[QRectF, QRectF, QRectF]:
        """Return (track_rect, heart_rect, lyric_rect) in logical pixels."""
        w, h = float(self.width), float(self.height)
        # Track info takes ~37% of total width (clamped 138..210px)
        track_w = _clamp(w * 0.37, 138.0, 212.0)
        heart_w = 28.0
        heart_x = 6.0 + track_w
        lyric_x = heart_x + heart_w + 6.0
        return (
            QRectF(4.0, 0.0, track_w + 2.0, h),
            QRectF(heart_x, 0.0, heart_w, h),
            QRectF(lyric_x, 0.0, max(60.0, w - lyric_x - 6.0), h),
        )

    def hit_zone(self, norm_x: float) -> str:
        px = _clamp(norm_x, 0.0, 1.0) * self.width
        track_r, heart_r, _ = self.layout_zones()
        if px <= track_r.right():
            return "track"
        if px <= heart_r.right():
            return "heart"
        return "lyric"

    def needs_continuous_frames(self, status: str, active_line: LyricLine | None) -> bool:
        now = time.monotonic()
        if now - self._art_fade_start < 0.45:
            return True
        if now - self._track_anim_start < 0.35:
            return True
        if now - self._line_anim_start < 0.35:
            return True
        if now - self._heart_burst_start < 0.55:
            return True
        if 0.0 < self._heart_hover_t < 1.0 or 0.0 < self._track_hover_t < 1.0 or 0.0 < self._lyric_hover_t < 1.0:
            return True
        if status == "Playing":
            return True
        return False

    @staticmethod
    def _select_line_index(lines: list[LyricLine], pos_ms: int) -> int | None:
        if not lines:
            return None
        lo, hi = 0, len(lines) - 1
        found = None
        lead_ms = 60  # tiny visual lead so the transition lands right on the beat
        target = pos_ms + lead_ms
        while lo <= hi:
            mid = (lo + hi) // 2
            if lines[mid].time_ms <= target:
                found = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return found

    @staticmethod
    def _line_progress_ratio(lines: list[LyricLine], idx: int, pos_ms: int, fm: QFontMetricsF, full_text: str) -> float:
        """Return fractional pixel progress [0..1] across full_text."""
        line = lines[idx]
        total_w = max(1.0, fm.horizontalAdvance(full_text))
        if line.words:
            words = line.words
            for w in words:
                if pos_ms < w.start_ms:
                    prefix_w = fm.horizontalAdvance(full_text[: w.first])
                    return _clamp(prefix_w / total_w, 0.0, 1.0)
                if pos_ms < w.end_ms:
                    start_w = fm.horizontalAdvance(full_text[: w.first])
                    end_w = fm.horizontalAdvance(full_text[: w.last])
                    frac = (pos_ms - w.start_ms) / max(1, w.end_ms - w.start_ms)
                    return _clamp((start_w + (end_w - start_w) * frac) / total_w, 0.0, 1.0)
            return 1.0

        next_start = lines[idx + 1].time_ms if idx + 1 < len(lines) else None
        finish = line.end_ms or next_start or (line.time_ms + 3200)
        if finish <= line.time_ms:
            return 1.0
        # Slight easing near end so full line stays highlighted briefly before switching
        dur = finish - line.time_ms
        sweep_dur = max(200.0, dur * 0.90)
        return _clamp((pos_ms - line.time_ms) / sweep_dur, 0.0, 1.0)

    def _draw_alpha_faded_text(
        self,
        painter: QPainter,
        rect: QRectF,
        draw_fn,
        fade_left: bool,
        fade_right: bool,
    ) -> None:
        w = max(1, int(math.ceil(rect.width())))
        h = max(1, int(math.ceil(rect.height())))
        buf = QImage(w, h, QImage.Format.Format_RGBA8888_Premultiplied)
        buf.fill(Qt.GlobalColor.transparent)
        bp = QPainter(buf)
        bp.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        draw_fn(bp, w, h)

        if fade_left or fade_right:
            bp.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
            grad = QLinearGradient(0.0, 0.0, float(w), 0.0)
            fade_px = min(14.0, w * 0.16)
            f_norm = fade_px / max(1.0, float(w))
            grad.setColorAt(0.0, QColor(0, 0, 0, 0 if fade_left else 255))
            if fade_left:
                grad.setColorAt(f_norm, QColor(0, 0, 0, 255))
            if fade_right:
                grad.setColorAt(1.0 - f_norm, QColor(0, 0, 0, 255))
            grad.setColorAt(1.0, QColor(0, 0, 0, 0 if fade_right else 255))
            bp.fillRect(0, 0, w, h, QBrush(grad))
        bp.end()
        painter.drawImage(rect.topLeft(), buf)

    def render_frame(
        self,
        *,
        running: bool,
        status: str,
        title: str,
        artist: str,
        pos_ms: int,
        length_ms: int,
        lyrics: LyricsResult,
        liked: bool,
    ) -> bytes:
        now = time.monotonic()
        dt = _clamp(now - self._last_frame_mono, 0.001, 0.1)
        self._last_frame_mono = now

        # Smooth hover interpolation (heart only)
        hover_speed = dt * 9.0
        self._heart_hover_t = _clamp(self._heart_hover_t + (hover_speed if self.hover_zone == "heart" else -hover_speed), 0.0, 1.0)

        if liked != self._liked:
            self._liked = liked

        track_sig = f"{title}|{artist}"
        if track_sig != self._track_sig:
            self._track_sig = track_sig
            self._track_anim_start = now
            self._cur_line_idx = None
            self._cur_line_text = ""
            self._prev_line_text = ""
            self._lyric_camera_x = 0.0

        # Interpolate ambient glow color
        art_t = _ease_out_cubic((now - self._art_fade_start) / 0.40) if self._art_fade_start > 0 else 1.0
        self._glow_cur = _lerp_color(self._glow_from, self._glow_to, art_t)

        w, h = self.width, self.height
        img = QImage(w, h, QImage.Format.Format_RGBA8888_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)

        p = QPainter(img)
        p.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.TextAntialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
        )

        # 1. Borderless transparent integration with subtle album-art ambient glow
        rad = min(11.0, (h - 2.0) * 0.42)
        pill_rect = QRectF(0.0, 0.0, float(w), float(h))
        pill_path = QPainterPath()
        pill_path.addRoundedRect(pill_rect, rad, rad)

        # Soft ambient radial glow behind track area (no border, no hover box)
        p.save()
        p.setClipPath(pill_path)
        if running and title:
            glow_center = QPointF(24.0, h * 0.5)
            rad_grad = QRadialGradient(glow_center, min(w * 0.28, 130.0))
            g1 = QColor(self._glow_cur)
            g1.setAlpha(30)
            g2 = QColor(self._glow_cur)
            g2.setAlpha(0)
            rad_grad.setColorAt(0.0, g1)
            rad_grad.setColorAt(1.0, g2)
            p.fillRect(pill_rect, QBrush(rad_grad))
        p.restore()

        track_r, heart_r, lyric_r = self.layout_zones()

        if not running or not title:
            self._render_idle_state(p, w, h)
            p.end()
            out = img.convertToFormat(QImage.Format.Format_RGBA8888)
            return out.constBits().asstring(out.sizeInBytes())

        # 2. Album Art
        text_left = 10.0
        if self.show_album_art:
            art_size = max(16.0, h - 6.0)
            art_rect = QRectF(4.0, (h - art_size) * 0.5, art_size, art_size)
            self._render_album_art(p, art_rect, art_t, status)
            text_left = art_rect.right() + 6.0

        # 3. Track Title & Artist (with smart splitting + adaptive sizing!)
        text_w = max(40.0, track_r.right() - text_left - 2.0)
        track_slide_t = _ease_out_cubic((now - self._track_anim_start) / 0.28) if self._track_anim_start > 0 else 1.0
        self._render_track_info(p, QRectF(text_left, 1.0, text_w, h - 3.0), title, artist, now, track_slide_t)

        # 4. Animated Heart Icon
        self._render_heart(p, heart_r, now)

        # 5. Subtle vertical divider
        div_x = heart_r.right() + 2.5
        div_col = QColor(self.palette.on_surface)
        div_col.setAlpha(30)
        p.setPen(QPen(div_col, 1.0))
        p.drawLine(QPointF(div_x, 8.0), QPointF(div_x, h - 8.0))

        # 6. Animated Lyric Runner Stage
        eff_pos_ms = max(0, pos_ms + lyrics.offset_ms)
        self._render_lyric_stage(p, lyric_r, status, eff_pos_ms, lyrics, now, dt)

        # 7. Subtle micro progress bar along bottom edge of track info / lyrics
        if length_ms > 0:
            prog = _clamp(pos_ms / float(length_ms), 0.0, 1.0)
            bar_x = 6.0
            bar_w = max(40.0, w - 12.0)
            track_bar_bg = QColor(self.palette.on_surface)
            track_bar_bg.setAlpha(16)
            p.fillRect(QRectF(bar_x, h - 1.5, bar_w, 1.2), track_bar_bg)
            prog_col = _lerp_color(self.palette.primary, self._glow_cur, 0.35)
            prog_col.setAlpha(170 if status == "Playing" else 85)
            p.fillRect(QRectF(bar_x, h - 1.5, bar_w * prog, 1.2), prog_col)

        p.end()
        out = img.convertToFormat(QImage.Format.Format_RGBA8888)
        return out.constBits().asstring(out.sizeInBytes())

    def _render_idle_state(self, p: QPainter, w: int, h: int) -> None:
        font = QFont(self.font_family, 10)
        font.setWeight(QFont.Weight.Medium)
        p.setFont(font)
        col = QColor(self.palette.on_surface_variant)
        col.setAlpha(190)
        p.setPen(col)
        p.drawText(QRectF(14.0, 0.0, w - 28.0, float(h)), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignCenter, "♪  Waiting for Spotify playback...")

    def _render_album_art(self, p: QPainter, rect: QRectF, fade_t: float, status: str) -> None:
        clip = QPainterPath()
        clip.addRoundedRect(rect, 6.0, 6.0)
        p.save()
        p.setClipPath(clip)

        if not self._prev_art_img.isNull() and fade_t < 1.0:
            p.setOpacity(1.0 - fade_t)
            p.drawImage(rect, self._prev_art_img)
        if not self._art_img.isNull():
            p.setOpacity(fade_t)
            p.drawImage(rect, self._art_img)
        else:
            p.setOpacity(1.0)
            ph = QColor(self.palette.primary)
            ph.setAlpha(45)
            p.fillRect(rect, ph)
            f = QFont(self.font_family, 11)
            p.setFont(f)
            p.setPen(self.palette.on_surface)
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, "♪")

        p.restore()
        rim = QColor(self.palette.on_surface)
        rim.setAlpha(38)
        p.setPen(QPen(rim, 1.0))
        p.drawPath(clip)

    def _render_track_info(
        self,
        p: QPainter,
        rect: QRectF,
        title: str,
        artist: str,
        now: float,
        slide_t: float,
    ) -> None:
        avail_w = rect.width()
        main_title, sub_tag = split_title_for_display(title)

        # Compute adaptive font sizes for main_title + sub_tag
        main_size = 11.2
        sub_size = 9.0
        gap_w = 4.0 if sub_tag else 0.0

        main_font = QFont(self.font_family)
        main_font.setWeight(QFont.Weight.DemiBold)
        sub_font = QFont(self.font_family)
        sub_font.setWeight(QFont.Weight.Normal)

        main_font.setPointSizeF(main_size * 0.75)
        sub_font.setPointSizeF(sub_size * 0.75)
        # Note: use PixelSize for exact pixel layout across DPIs!
        main_font.setPixelSize(int(round(main_size)))
        sub_font.setPixelSize(int(round(sub_size)))

        fm_main = QFontMetricsF(main_font)
        fm_sub = QFontMetricsF(sub_font)
        main_w = fm_main.horizontalAdvance(main_title)
        sub_w = fm_sub.horizontalAdvance(sub_tag) if sub_tag else 0.0

        # Step 1: If combined exceeds avail_w, gracefully reduce sizes!
        if main_w + gap_w + sub_w > avail_w:
            if sub_tag:
                # Shrink sub_tag first, then scale main_title down to 9px if needed
                sub_size = 8.0
                sub_font.setPixelSize(8)
                fm_sub = QFontMetricsF(sub_font)
                sub_w = fm_sub.horizontalAdvance(sub_tag)

                for sz in (10.5, 10.0, 9.5, 9.0):
                    main_font.setPixelSize(int(round(sz)))
                    fm_main = QFontMetricsF(main_font)
                    main_w = fm_main.horizontalAdvance(main_title)
                    main_size = sz
                    if main_w + gap_w + sub_w <= avail_w:
                        break
            else:
                for sz in (10.5, 10.0, 9.5, 9.0):
                    main_font.setPixelSize(int(round(sz)))
                    fm_main = QFontMetricsF(main_font)
                    main_w = fm_main.horizontalAdvance(main_title)
                    main_size = sz
                    if main_w <= avail_w:
                        break

        # If main + sub still overflows, check if main alone fits; if yes, render compact dimmed sub_tag fading out;
        # if main alone overflows, scroll main smoothly!
        total_w = main_w + gap_w + sub_w
        y_offset = (1.0 - slide_t) * 5.0

        def draw_title_line(bp: QPainter, bw: int, bh: int) -> None:
            bp.setOpacity(slide_t)
            scroll_x = 0.0
            if main_w > avail_w:
                overflow = total_w - avail_w
                pause = 1.5
                scroll_dur = max(1.0, overflow / 24.0)
                cycle = pause + scroll_dur + 1.0 + scroll_dur
                phase = now % cycle
                if phase < pause:
                    scroll_x = 0.0
                elif phase < pause + scroll_dur:
                    scroll_x = overflow * _ease_in_out_sine((phase - pause) / scroll_dur)
                elif phase < pause + scroll_dur + 1.0:
                    scroll_x = overflow
                else:
                    scroll_x = overflow * (1.0 - _ease_in_out_sine((phase - pause - scroll_dur - 1.0) / scroll_dur))
            elif total_w > avail_w and sub_tag:
                # Main fits cleanly, sub_tag gently scrolls or fades on right
                pass

            x_cursor = -scroll_x
            bp.setFont(main_font)
            t_col = QColor(self.palette.on_surface)
            bp.setPen(t_col)
            bp.drawText(QRectF(x_cursor, y_offset, main_w + 4.0, float(bh)), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, main_title)

            if sub_tag:
                bp.setFont(sub_font)
                s_col = QColor(self.palette.on_surface_variant)
                s_col.setAlpha(175)
                bp.setPen(s_col)
                bp.drawText(
                    QRectF(x_cursor + main_w + gap_w, y_offset + 0.5, sub_w + 4.0, float(bh)),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    sub_tag,
                )

        title_h = max(12.0, rect.height() * 0.54)
        title_rect = QRectF(rect.left(), rect.top(), avail_w, title_h)
        overflows_title = total_w > avail_w
        self._draw_alpha_faded_text(p, title_rect, draw_title_line, fade_left=False, fade_right=overflows_title)

        # Artist Line (adaptive 9.5px -> 8.5px, soft scroll if huge)
        artist_text = artist or "Spotify"
        art_font = QFont(self.font_family)
        art_font.setWeight(QFont.Weight.Medium)
        art_font.setPixelSize(9)
        fm_art = QFontMetricsF(art_font)
        art_w = fm_art.horizontalAdvance(artist_text)
        if art_w > avail_w:
            art_font.setPixelSize(8)
            fm_art = QFontMetricsF(art_font)
            art_w = fm_art.horizontalAdvance(artist_text)

        def draw_artist_line(bp: QPainter, bw: int, bh: int) -> None:
            bp.setOpacity(slide_t)
            scroll_x = 0.0
            if art_w > avail_w:
                overflow = art_w - avail_w
                pause = 1.8
                scroll_dur = max(1.0, overflow / 20.0)
                cycle = pause + scroll_dur + 1.0 + scroll_dur
                phase = now % cycle
                if phase < pause:
                    scroll_x = 0.0
                elif phase < pause + scroll_dur:
                    scroll_x = overflow * _ease_in_out_sine((phase - pause) / scroll_dur)
                elif phase < pause + scroll_dur + 1.0:
                    scroll_x = overflow
                else:
                    scroll_x = overflow * (1.0 - _ease_in_out_sine((phase - pause - scroll_dur - 1.0) / scroll_dur))
            bp.setFont(art_font)
            a_col = _lerp_color(self.palette.on_surface_variant, self.palette.primary, 0.25)
            a_col.setAlpha(215)
            bp.setPen(a_col)
            bp.drawText(QRectF(-scroll_x, y_offset, art_w + 4.0, float(bh)), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, artist_text)

        artist_rect = QRectF(rect.left(), rect.top() + title_h - 1.5, avail_w, max(10.0, rect.height() - title_h + 1.0))
        self._draw_alpha_faded_text(p, artist_rect, draw_artist_line, fade_left=False, fade_right=art_w > avail_w)

    def _render_heart(self, p: QPainter, rect: QRectF, now: float) -> None:
        cx, cy = rect.center().x(), rect.center().y()
        burst_elapsed = now - self._heart_burst_start
        burst_t = _clamp(burst_elapsed / 0.48, 0.0, 1.0) if self._heart_burst_start > 0 else 1.0

        # Hover + click spring scale
        scale = 1.0 + 0.14 * self._heart_hover_t
        if burst_t < 1.0:
            scale *= _spring_pop(burst_t)

        # Hover soft halo
        if self._heart_hover_t > 0.01:
            halo_col = QColor(self.palette.heart_accent if self._liked else self.palette.on_surface)
            halo_col.setAlpha(int(36 * self._heart_hover_t))
            p.setBrush(halo_col)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QPointF(cx, cy), 12.0, 12.0)

        # Click burst ring + 6 particles when liking
        if self._liked and burst_t < 1.0:
            ring_r = 5.0 + 11.5 * _ease_out_cubic(burst_t)
            ring_col = QColor(self.palette.heart_accent)
            ring_col.setAlpha(int(200 * (1.0 - burst_t)))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(ring_col, 1.5 * (1.0 - burst_t * 0.6)))
            p.drawEllipse(QPointF(cx, cy), ring_r, ring_r)

            for i in range(6):
                ang = (math.pi * 2.0 / 6.0) * i - math.pi / 6.0
                dist = 5.0 + 10.5 * _ease_out_cubic(burst_t)
                px = cx + math.cos(ang) * dist
                py = cy + math.sin(ang) * dist
                p_col = QColor(self.palette.heart_accent)
                p_col.setAlpha(int(240 * (1.0 - burst_t)))
                p.setBrush(p_col)
                p.setPen(Qt.PenStyle.NoPen)
                pr = 1.9 * (1.0 - burst_t * 0.5)
                p.drawEllipse(QPointF(px, py), pr, pr)

        path = _heart_path(cx, cy, 15.0 * scale)
        if self._liked:
            p.setBrush(self.palette.heart_accent)
            p.setPen(QPen(self.palette.heart_accent, 1.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.drawPath(path)
        else:
            stroke_col = _lerp_color(self.palette.on_surface_variant, self.palette.heart_accent, self._heart_hover_t * 0.65)
            stroke_col.setAlpha(int(185 + 70 * self._heart_hover_t))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(stroke_col, 1.65, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.drawPath(path)

    def _render_wave_bars(self, p: QPainter, x: float, cy: float, active: bool, now: float) -> None:
        bar_w = 2.2
        gap = 2.0
        for i in range(5):
            if active:
                phase = now * 5.8 + i * 0.85
                amp = 0.35 + 0.65 * (0.5 + 0.5 * math.sin(phase))
            else:
                amp = 0.28 + 0.12 * math.sin(i * 1.1)
            bh = 3.0 + 8.5 * amp
            col = _lerp_color(self.palette.primary, self.palette.secondary, i / 4.0)
            col.setAlpha(215 if active else 120)
            p.setBrush(col)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(QRectF(x + i * (bar_w + gap), cy - bh * 0.5, bar_w, bh), 1.1, 1.1)

    def _render_lyric_stage(
        self,
        p: QPainter,
        rect: QRectF,
        status: str,
        pos_ms: int,
        lyrics: LyricsResult,
        now: float,
        dt: float,
    ) -> None:
        stage_x = rect.left() + 4.0
        stage_w = max(40.0, rect.width() - 8.0)
        stage_h = rect.height()
        cy = rect.center().y()

        # Leading 5-bar mini audio wave
        self._render_wave_bars(p, stage_x, cy, status == "Playing", now)
        text_x = stage_x + 24.0
        text_w = max(30.0, stage_w - 24.0)
        text_rect = QRectF(text_x, 0.0, text_w, stage_h)

        # Determine text/state to display
        if lyrics.status == "loading":
            self._draw_status_lyric(p, text_rect, "Fetching synced lyrics...", muted=True)
            return
        if lyrics.instrumental:
            self._draw_status_lyric(p, text_rect, "♪  Instrumental  ♪", muted=False)
            return
        if not lyrics.lines:
            if lyrics.plain:
                self._draw_status_lyric(p, text_rect, lyrics.plain[0], muted=True)
            elif lyrics.status == "not_found":
                self._draw_status_lyric(p, text_rect, "♪  Playing on Spotify", muted=True)
            else:
                self._draw_status_lyric(p, text_rect, "♪  Synced lyrics ready", muted=True)
            return

        idx = self._select_line_index(lyrics.lines, pos_ms)
        if idx is None:
            # Intro before first lyric line
            first_ms = lyrics.lines[0].time_ms
            if self._cur_line_idx is not None:
                self._prev_line_text = self._cur_line_text
                self._cur_line_idx = None
                self._cur_line_text = ""
                self._line_anim_start = now
            dots = "•  •  •"
            if first_ms > pos_ms and first_ms - pos_ms <= 3500:
                sec = math.ceil((first_ms - pos_ms) / 1000.0)
                dots = f"•  •  •  {sec}"
            self._draw_status_lyric(p, text_rect, dots, muted=True)
            return

        line = lyrics.lines[idx]
        raw_txt = (line.text or "").strip()
        line_text = raw_txt if raw_txt else "•  •  •"

        if idx != self._cur_line_idx:
            self._prev_line_text = self._cur_line_text
            self._cur_line_idx = idx
            self._cur_line_text = line_text
            self._line_anim_start = now
            self._lyric_camera_x = 0.0

        trans_t = _ease_out_cubic((now - self._line_anim_start) / 0.28) if self._line_anim_start > 0 else 1.0

        lyric_font = QFont(self.font_family)
        lyric_font.setWeight(QFont.Weight.DemiBold)
        lyric_font.setPixelSize(12)
        fm = QFontMetricsF(lyric_font)

        # Draw outgoing line sliding up & fading out
        if trans_t < 1.0 and self._prev_line_text:
            prev_text = self._prev_line_text
            prev_w = fm.horizontalAdvance(prev_text)
            def draw_prev(bp: QPainter, bw: int, bh: int) -> None:
                bp.setOpacity(1.0 - trans_t)
                bp.setFont(lyric_font)
                col = QColor(self.palette.on_surface_variant)
                col.setAlpha(190)
                bp.setPen(col)
                scale = 1.0 - 0.08 * trans_t
                bp.translate(0.0, -13.0 * trans_t + bh * (1.0 - scale) * 0.5)
                bp.scale(scale, scale)
                bp.drawText(QRectF(0.0, 0.0, max(float(bw), prev_w + 8.0), float(bh)), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, prev_text)

            self._draw_alpha_faded_text(p, text_rect, draw_prev, fade_left=False, fade_right=prev_w > text_w)

        # Active incoming / current line with silky karaoke sweep + camera follow!
        cur_w = fm.horizontalAdvance(line_text)
        prog_ratio = self._line_progress_ratio(lyrics.lines, idx, pos_ms, fm, line_text)
        fill_px = cur_w * prog_ratio

        # Camera smoothly tracks the active sung position when line > text_w
        target_cam_x = 0.0
        if cur_w > text_w:
            max_scroll = cur_w - text_w + 8.0
            target_cam_x = _clamp(fill_px - text_w * 0.45, 0.0, max_scroll)
        # Exponential smoothing for camera pan
        cam_alpha = 1.0 - math.exp(-dt * 10.0)
        self._lyric_camera_x += (target_cam_x - self._lyric_camera_x) * cam_alpha
        cam_x = self._lyric_camera_x

        slide_y = 13.0 * (1.0 - trans_t)
        scale_in = 0.94 + 0.06 * trans_t
        feather = 22.0

        def draw_active(bp: QPainter, bw: int, bh: int) -> None:
            bp.setOpacity(trans_t)
            bp.setFont(lyric_font)
            bp.translate(0.0, slide_y + bh * (1.0 - scale_in) * 0.5)
            bp.scale(scale_in, scale_in)

            # 1) Base unsung layer
            unsung_col = QColor(self.palette.on_surface_variant)
            unsung_col.setAlpha(165)
            bp.setPen(unsung_col)
            bp.drawText(QRectF(-cam_x, 0.0, cur_w + 16.0, float(bh)), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, line_text)

            # 2) Swept karaoke highlight layer with soft feathered edge!
            if fill_px > 0.5:
                hi_buf = QImage(bw, bh, QImage.Format.Format_RGBA8888_Premultiplied)
                hi_buf.fill(Qt.GlobalColor.transparent)
                hp = QPainter(hi_buf)
                hp.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
                hp.setFont(lyric_font)
                hp.translate(0.0, slide_y + bh * (1.0 - scale_in) * 0.5)
                hp.scale(scale_in, scale_in)

                sung_col = _lerp_color(self.palette.on_surface, self.palette.primary, 0.18)
                hp.setPen(sung_col)
                hp.drawText(QRectF(-cam_x, 0.0, cur_w + 16.0, float(bh)), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, line_text)
                hp.end()

                # Apply feathered horizontal sweep mask onto hi_buf
                hp2 = QPainter(hi_buf)
                hp2.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
                sweep_x = fill_px - cam_x
                grad = QLinearGradient(sweep_x - feather * 0.35, 0.0, sweep_x + feather * 0.65, 0.0)
                grad.setColorAt(0.0, QColor(0, 0, 0, 255))
                grad.setColorAt(1.0, QColor(0, 0, 0, 0))
                hp2.fillRect(0, 0, bw, bh, QBrush(grad))
                hp2.end()

                # Reset transform on bp to composite hi_buf 1:1
                bp.resetTransform()
                bp.setOpacity(trans_t)
                bp.drawImage(0, 0, hi_buf)

        self._draw_alpha_faded_text(
            p,
            text_rect,
            draw_active,
            fade_left=cam_x > 2.0,
            fade_right=(cur_w - cam_x) > text_w - 2.0,
        )

    def _draw_status_lyric(self, p: QPainter, rect: QRectF, text: str, muted: bool) -> None:
        font = QFont(self.font_family)
        font.setWeight(QFont.Weight.Medium)
        font.setPixelSize(11)
        p.setFont(font)
        col = QColor(self.palette.on_surface_variant if muted else self.palette.primary)
        col.setAlpha(185 if muted else 235)
        p.setPen(col)
        p.drawText(rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
