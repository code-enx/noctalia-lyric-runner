"""Multi-provider synced lyrics engine + smart song title splitter.

Fetches exact-duration matched lyrics (word-level preferred) from:
  1. Deezer / MusicBrainz catalog lookup (for ISRC + recording duration)
  2. lrcmux (word-level synced)
  3. LyricsPlus (word-level / syllable-level synced)
  4. LRCLIB (line-synced & enhanced LRC, duration-verified)
  5. NetEase (yrc word-level & lrc)
  6. KuGou (fallback)
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

USER_AGENT = "NoctaliaLyricRunner/1.0 (https://noctalia.dev)"
HTTP_TIMEOUT = 7.0
DURATION_TOLERANCE_MS = 2800
CACHE_TTL_READY_S = 30 * 24 * 3600
CACHE_TTL_NOT_FOUND_S = 12 * 3600

# Delimiters for smart title shortening / splitting
_PAREN_TAIL_RE = re.compile(r"\s*([\(\[][^()\[\]]+[\)\]])\s*$")
_SEP_SPLIT_RE = re.compile(r"\s+(?:-|—|–|\||/|:)\s+")
_FEAT_RE = re.compile(
    r"\s*[\(\[]\s*(?:feat\.?|ft\.?|with|remaster(?:ed)?|live|deluxe|bonus|radio|edit|version|acoustic|slowed|reverb|sped\s*up|mono|stereo|from\b).*?[\)\]]",
    re.IGNORECASE,
)
_DASH_SUFFIX_RE = re.compile(
    r"\s+(?:-|—|–)\s+(?:remaster(?:ed)?|live|deluxe|radio\s*edit|single\s*version|album\s*version|acoustic|slowed|reverb|sped\s*up|bonus\s*track|from\b|\d{4}\b).*$",
    re.IGNORECASE,
)

_CREDIT_PREFIXES = (
    "作词", "作曲", "编曲", "制作人", "制作", "混音", "母带", "监制", "录音",
    "lyrics by", "composed by", "produced by", "written by", "composer",
    "producer", "arranger", "lyricist",
)


@dataclass
class LyricWord:
    text: str
    first: int  # 0-based char index in line.text
    last: int   # 0-based exclusive char index in line.text
    start_ms: int
    end_ms: int


@dataclass
class LyricLine:
    time_ms: int
    end_ms: int | None
    text: str
    words: list[LyricWord] = field(default_factory=list)


@dataclass
class LyricsResult:
    status: str = "idle"  # idle | loading | ready | not_found | error
    source: str = ""
    instrumental: bool = False
    recording_duration_ms: int = 0
    lines: list[LyricLine] = field(default_factory=list)
    plain: list[str] = field(default_factory=list)
    offset_ms: int = 0


def split_title_for_display(title: str) -> tuple[str, str]:
    """Split a song title into (main_title, suffix_tag) when delimiters are present.

    Examples:
      'Bohemian Rhapsody - Remastered 2011' -> ('Bohemian Rhapsody', '- Remastered 2011')
      'Sunflower (Spider-Man: Into the Spider-Verse)' -> ('Sunflower', '(Spider-Man: Into the Spider-Verse)')
      'Control' -> ('Control', '')
    """
    raw = (title or "").strip()
    if not raw:
        return ("", "")

    # Prefer splitting trailing (...) or [...] first if main part remains substantial
    m_paren = _PAREN_TAIL_RE.search(raw)
    if m_paren and m_paren.start() >= 3:
        main = raw[: m_paren.start()].strip()
        sub = m_paren.group(1).strip()
        if main:
            return (main, sub)

    # Next try dash / pipe / slash separators
    m_sep = _SEP_SPLIT_RE.search(raw)
    if m_sep and m_sep.start() >= 3:
        main = raw[: m_sep.start()].strip()
        sub = raw[m_sep.start() :].strip()
        if main and sub:
            return (main, sub)

    return (raw, "")


def clean_search_title(title: str) -> str:
    """Produce a cleaner search variant for fallback queries."""
    s = _FEAT_RE.sub("", title or "").strip()
    s = _DASH_SUFFIX_RE.sub("", s).strip()
    return s or (title or "").strip()


def normalize_key(text: str) -> str:
    norm = unicodedata.normalize("NFKC", text or "").casefold()
    return "".join(ch for ch in norm if ch.isalnum())


def tokens(text: str) -> list[str]:
    norm = unicodedata.normalize("NFKC", text or "").casefold()
    out: list[str] = []
    cur: list[str] = []
    for ch in norm:
        if ch.isalnum():
            cur.append(ch)
        elif cur:
            out.append("".join(cur))
            cur.clear()
    if cur:
        out.append("".join(cur))
    return out


def _http_get(url: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json, text/plain, */*"}
    if headers:
        hdrs.update(headers)
    req = Request(url, headers=hdrs, method="GET")
    try:
        with urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except HTTPError as err:
        return err.code, err.read().decode("utf-8", errors="replace")
    except (URLError, TimeoutError, OSError):
        return 0, ""


def _parse_lrc_timestamp(ts: str) -> int | None:
    m = re.fullmatch(r"(\d{1,4}):(\d{2})(?:\.(\d{1,3}))?", ts.strip())
    if not m:
        return None
    mins = int(m.group(1))
    secs = int(m.group(2))
    if secs >= 60:
        return None
    frac_str = m.group(3) or ""
    if not frac_str:
        frac = 0
    elif len(frac_str) == 1:
        frac = int(frac_str) * 100
    elif len(frac_str) == 2:
        frac = int(frac_str) * 10
    else:
        frac = int(frac_str)
    return mins * 60_000 + secs * 1000 + frac


_LINE_TAG_RE = re.compile(r"\[(\d{1,4}:\d{2}(?:\.\d{1,3})?)\]")
_ENHANCED_WORD_RE = re.compile(r"<(\d{1,4}:\d{2}(?:\.\d{1,3})?)>")


def parse_lrc(body: str) -> list[LyricLine]:
    if not body:
        return []
    body = body.lstrip("\ufeff")
    offset_ms = 0
    lines: list[LyricLine] = []

    for raw in body.splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.lower().startswith("[offset:") and s.endswith("]"):
            try:
                offset_ms = max(-86_400_000, min(86_400_000, int(s[8:-1].strip().lstrip("+"))))
            except ValueError:
                pass
            continue

        # Collect leading [mm:ss.xx] tags
        pos = 0
        times: list[int] = []
        while pos < len(raw) and raw[pos] == "[":
            end_br = raw.find("]", pos)
            if end_br == -1:
                break
            t_ms = _parse_lrc_timestamp(raw[pos + 1 : end_br])
            if t_ms is None:
                break
            times.append(t_ms)
            pos = end_br + 1

        if not times:
            continue

        lyric_raw = raw[pos:].lstrip(" \t")
        # Check for enhanced LRC <mm:ss.xx> inline word timings
        word_matches = list(_ENHANCED_WORD_RE.finditer(lyric_raw))
        if word_matches and len(times) == 1:
            clean_parts: list[str] = []
            raw_words: list[tuple[int, int, str]] = []
            cursor = 0
            cur_time = times[0]
            for wm in word_matches:
                seg = lyric_raw[cursor : wm.start()]
                if seg:
                    raw_words.append((cur_time, _parse_lrc_timestamp(wm.group(1)) or cur_time, seg))
                    clean_parts.append(seg)
                t_val = _parse_lrc_timestamp(wm.group(1))
                if t_val is not None:
                    cur_time = t_val
                cursor = wm.end()
            tail = lyric_raw[cursor:]
            if tail:
                raw_words.append((cur_time, cur_time + 350, tail))
                clean_parts.append(tail)
            full_text = "".join(clean_parts).strip()
            words: list[LyricWord] = []
            char_pos = 0
            for st, en, seg_text in raw_words:
                idx = full_text.find(seg_text, char_pos)
                if idx == -1:
                    continue
                words.append(LyricWord(text=seg_text, first=idx, last=idx + len(seg_text), start_ms=st, end_ms=max(st + 40, en)))
                char_pos = idx + len(seg_text)
            lines.append(LyricLine(time_ms=times[0], end_ms=words[-1].end_ms if words else None, text=full_text, words=words))
        else:
            clean_text = _ENHANCED_WORD_RE.sub("", lyric_raw).strip()
            for t_ms in times:
                lines.append(LyricLine(time_ms=t_ms, end_ms=None, text=clean_text, words=[]))

    if offset_ms != 0:
        for ln in lines:
            ln.time_ms = max(0, ln.time_ms - offset_ms)
            if ln.end_ms is not None:
                ln.end_ms = max(ln.time_ms, ln.end_ms - offset_ms)
            for w in ln.words:
                w.start_ms = max(0, w.start_ms - offset_ms)
                w.end_ms = max(w.start_ms, w.end_ms - offset_ms)

    lines.sort(key=lambda x: x.time_ms)
    return lines


def _is_credit_line(text: str) -> bool:
    low = text.strip().lower()
    for p in _CREDIT_PREFIXES:
        if low.startswith(p):
            rest = low[len(p) :].lstrip()
            if rest.startswith(":") or rest.startswith("："):
                return True
    return False


def _score_candidate(
    target_title: str,
    target_artist: str,
    target_duration_ms: int,
    cand_title: str,
    cand_artist: str,
    cand_duration_ms: int,
) -> tuple[int, int, int] | None:
    t_key = normalize_key(target_title)
    c_key = normalize_key(cand_title)
    t_clean = normalize_key(clean_search_title(target_title))
    c_clean = normalize_key(clean_search_title(cand_title))

    if c_key == t_key:
        title_conf = 3
    elif c_clean and t_clean and c_clean == t_clean:
        title_conf = 2
    elif t_clean and c_clean and (t_clean in c_clean or c_clean in t_clean):
        title_conf = 1
    else:
        return None

    # Artist token overlap
    a_tokens = set(tokens(target_artist))
    ca_tokens = set(tokens(cand_artist))
    if a_tokens and ca_tokens and not (a_tokens & ca_tokens):
        return None

    dur_diff = abs(cand_duration_ms - target_duration_ms) if (target_duration_ms > 0 and cand_duration_ms > 0) else 5000
    if target_duration_ms > 0 and cand_duration_ms > 0:
        if dur_diff <= 1500:
            dur_conf = 3
        elif dur_diff <= DURATION_TOLERANCE_MS:
            dur_conf = 2
        elif dur_diff <= 6000:
            dur_conf = 1
        else:
            return None
    else:
        dur_conf = 1

    return (dur_conf, title_conf, -dur_diff)


def _lookup_deezer_isrc(title: str, artist: str, duration_ms: int) -> tuple[str, int]:
    q = f'track:"{clean_search_title(title)}" artist:"{artist}"'
    status, body = _http_get(f"https://api.deezer.com/search?limit=15&q={quote(q)}")
    if status != 200 or not body:
        return "", 0
    try:
        data = json.loads(body).get("data", [])
    except Exception:
        return "", 0

    best = None
    best_score = None
    for item in data:
        cand_id = item.get("id")
        cand_dur = int(item.get("duration", 0)) * 1000
        cand_title = item.get("title", "")
        cand_artist = (item.get("artist") or {}).get("name", "")
        sc = _score_candidate(title, artist, duration_ms, cand_title, cand_artist, cand_dur)
        if sc is not None and (best_score is None or sc > best_score):
            best_score = sc
            best = (cand_id, cand_dur)

    if not best:
        return "", 0
    track_id, cand_dur = best
    st2, b2 = _http_get(f"https://api.deezer.com/track/{track_id}")
    if st2 == 200 and b2:
        try:
            rec = json.loads(b2)
            isrc = (rec.get("isrc") or "").strip().upper()
            if len(isrc) == 12:
                return isrc, cand_dur
        except Exception:
            pass
    return "", cand_dur


def _fetch_lrcmux(title: str, artist: str, album: str, duration_ms: int, isrc: str) -> LyricsResult | None:
    url = "https://api.lrcmux.dev/get?format=json&level=word"
    if isrc:
        url += f"&isrc={quote(isrc)}"
    else:
        url += f"&title={quote(title)}&artist={quote(artist)}"
        if album:
            url += f"&album={quote(album)}"
        if duration_ms > 0:
            url += f"&duration={round(duration_ms / 1000)}"

    status, body = _http_get(url)
    if status != 200 or not body:
        return None
    try:
        data = json.loads(body)
        rec = data.get("track") or {}
        if isrc and (rec.get("isrc") or "").upper() != isrc:
            return None
        dur_ms = int(round(float(rec.get("duration") or 0) * 1000))
        if not isrc and duration_ms > 0 and dur_ms > 0 and abs(dur_ms - duration_ms) > DURATION_TOLERANCE_MS:
            return None

        level = (data.get("meta") or {}).get("level", "none")
        lines: list[LyricLine] = []
        plain: list[str] = []
        for item in data.get("lines") or []:
            txt = item.get("text") or ""
            plain.append(txt)
            if level == "none":
                continue
            start = int(item.get("start") or 0)
            end = item.get("end")
            end_i = int(end) if isinstance(end, (int, float)) and end > start else None
            words: list[LyricWord] = []
            offset = 0
            for w in item.get("words") or []:
                wt = w.get("text") or ""
                idx = txt.find(wt, offset) if wt else -1
                if idx == -1:
                    continue
                ws = int(w.get("start") or start)
                we = int(w.get("end") or ws)
                words.append(LyricWord(text=wt, first=idx, last=idx + len(wt), start_ms=ws, end_ms=max(ws + 30, we)))
                offset = idx + len(wt)
            lines.append(LyricLine(time_ms=start, end_ms=end_i, text=txt, words=words))

        lines.sort(key=lambda x: x.time_ms)
        if lines or plain:
            return LyricsResult(status="ready", source="lrcmux", recording_duration_ms=dur_ms, lines=lines, plain=plain)
    except Exception:
        return None
    return None


def _fetch_lyricsplus(title: str, artist: str, album: str, duration_ms: int) -> LyricsResult | None:
    url = f"https://lyricsplus.binimum.org/v2/lyrics/get?title={quote(title)}&artist={quote(artist)}"
    if album:
        url += f"&album={quote(album)}"
    if duration_ms > 0:
        url += f"&duration={round(duration_ms / 1000)}"
    status, body = _http_get(url)
    if status != 200 or not body:
        return None
    try:
        data = json.loads(body)
        raw_lyrics = data.get("lyrics")
        if not isinstance(raw_lyrics, list) or not raw_lyrics:
            return None
        meta = data.get("metadata") or {}
        dur_ms = int(meta.get("durationMs") or 0)
        if duration_ms > 0 and dur_ms > 0 and abs(dur_ms - duration_ms) > DURATION_TOLERANCE_MS:
            return None

        lines: list[LyricLine] = []
        plain: list[str] = []
        for item in raw_lyrics:
            txt = (item.get("text") or "").strip()
            if not txt:
                continue
            plain.append(txt)
            t_ms = int(item.get("time") or 0)
            dur = int(item.get("duration") or 0)
            end_ms = t_ms + dur if dur > 0 else None
            words: list[LyricWord] = []
            syllables = item.get("syllabus") or []
            if isinstance(syllables, list) and syllables:
                # Reconstruct text or align syllables against txt
                built: list[str] = []
                offset = 0
                for syl in syllables:
                    st_txt = syl.get("text") or ""
                    st_ms = int(syl.get("time") or t_ms)
                    s_dur = int(syl.get("duration") or 0)
                    idx = txt.find(st_txt, offset) if st_txt else -1
                    if idx != -1:
                        words.append(
                            LyricWord(
                                text=st_txt,
                                first=idx,
                                last=idx + len(st_txt),
                                start_ms=st_ms,
                                end_ms=st_ms + max(30, s_dur),
                            )
                        )
                        offset = idx + len(st_txt)
                    built.append(st_txt)
            lines.append(LyricLine(time_ms=t_ms, end_ms=end_ms, text=txt, words=words))
        lines.sort(key=lambda x: x.time_ms)
        if lines:
            return LyricsResult(status="ready", source="LyricsPlus", recording_duration_ms=dur_ms, lines=lines, plain=plain)
    except Exception:
        return None
    return None


def _fetch_lrclib(title: str, artist: str, album: str, duration_ms: int) -> LyricsResult | None:
    # Try exact get first, then search
    queries = [(title, artist)]
    cleaned = clean_search_title(title)
    if cleaned != title:
        queries.append((cleaned, artist))

    for q_title, q_artist in queries:
        if duration_ms > 0:
            url = (
                f"https://lrclib.net/api/get?track_name={quote(q_title)}"
                f"&artist_name={quote(q_artist)}&duration={round(duration_ms / 1000)}"
            )
            if album:
                url += f"&album_name={quote(album)}"
            status, body = _http_get(url)
            if status == 200 and body:
                try:
                    c = json.loads(body)
                    synced = c.get("syncedLyrics") or ""
                    plain = (c.get("plainLyrics") or "").splitlines()
                    lines = parse_lrc(synced)
                    if lines:
                        return LyricsResult(
                            status="ready",
                            source="LRCLIB",
                            instrumental=bool(c.get("instrumental")),
                            recording_duration_ms=int(round(float(c.get("duration") or 0) * 1000)),
                            lines=lines,
                            plain=plain,
                        )
                except Exception:
                    pass

        search_url = f"https://lrclib.net/api/search?q={quote(f'{q_artist} {q_title}')}"
        status, body = _http_get(search_url)
        if status != 200 or not body:
            continue
        try:
            candidates = json.loads(body)
            if not isinstance(candidates, list):
                continue
            best_res: LyricsResult | None = None
            best_score: tuple[int, int, int, int] | None = None
            for c in candidates:
                c_dur_ms = int(round(float(c.get("duration") or 0) * 1000))
                sc = _score_candidate(
                    q_title, q_artist, duration_ms,
                    c.get("trackName") or "", c.get("artistName") or "", c_dur_ms
                )
                if sc is None:
                    continue
                synced = c.get("syncedLyrics") or ""
                plain = (c.get("plainLyrics") or "").splitlines()
                lines = parse_lrc(synced)
                inst = bool(c.get("instrumental"))
                quality = 2 if lines else (1 if plain else 0)
                if quality == 0 and not inst:
                    continue
                full_sc = (sc[0], quality, sc[1], sc[2])
                if best_score is None or full_sc > best_score:
                    best_score = full_sc
                    best_res = LyricsResult(
                        status="ready",
                        source="LRCLIB",
                        instrumental=inst,
                        recording_duration_ms=c_dur_ms,
                        lines=lines,
                        plain=plain,
                    )
            if best_res is not None:
                return best_res
        except Exception:
            continue
    return None


def _parse_yrc_line(raw: str) -> LyricLine | None:
    m = re.match(r"^\[(\d+),(\d+)\](.*)$", raw)
    if not m:
        return None
    line_start = int(m.group(1))
    line_dur = int(m.group(2))
    rest = m.group(3)
    parts: list[str] = []
    words: list[LyricWord] = []
    pos = 0
    tag_re = re.compile(r"\((\d+),(\d+),\d+\)")
    matches = list(tag_re.finditer(rest))
    if not matches:
        return None
    offset = 0
    for idx_m, tm in enumerate(matches):
        w_start = int(tm.group(1))
        w_dur = int(tm.group(2))
        text_start = tm.end()
        text_end = matches[idx_m + 1].start() if idx_m + 1 < len(matches) else len(rest)
        tok = rest[text_start:text_end]
        if tok:
            words.append(LyricWord(text=tok, first=offset, last=offset + len(tok), start_ms=w_start, end_ms=max(w_start + 30, w_start + w_dur)))
            parts.append(tok)
            offset += len(tok)
    full_text = "".join(parts)
    if not words or _is_credit_line(full_text):
        return None
    return LyricLine(time_ms=line_start, end_ms=line_start + line_dur, text=full_text, words=words)


def _fetch_netease(title: str, artist: str, duration_ms: int) -> LyricsResult | None:
    q = f"{clean_search_title(title)} {artist}"
    status, body = _http_get(f"https://music.163.com/api/search/get?type=1&limit=8&s={quote(q)}")
    if status != 200 or not body:
        return None
    try:
        songs = (json.loads(body).get("result") or {}).get("songs") or []
    except Exception:
        return None

    best_id = None
    best_dur = 0
    best_score = None
    for s in songs:
        c_dur = int(s.get("duration") or 0)
        c_artists = " ".join(a.get("name", "") for a in (s.get("artists") or []))
        sc = _score_candidate(title, artist, duration_ms, s.get("name") or "", c_artists, c_dur)
        if sc is not None and (best_score is None or sc > best_score):
            best_score = sc
            best_id = s.get("id")
            best_dur = c_dur
    if not best_id:
        return None

    st2, b2 = _http_get(f"https://music.163.com/api/song/lyric/v1?id={best_id}&lv=1&yv=1&tv=-1")
    if st2 != 200 or not b2:
        return None
    try:
        data = json.loads(b2)
        if data.get("pureMusic"):
            return LyricsResult(status="ready", source="NetEase", instrumental=True, recording_duration_ms=best_dur)
        yrc_raw = ((data.get("yrc") or {}).get("lyric")) or ""
        if yrc_raw:
            yrc_lines: list[LyricLine] = []
            for ln in yrc_raw.splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("{"):
                    continue
                parsed = _parse_yrc_line(ln)
                if parsed:
                    yrc_lines.append(parsed)
            if yrc_lines:
                yrc_lines.sort(key=lambda x: x.time_ms)
                return LyricsResult(
                    status="ready",
                    source="NetEase",
                    recording_duration_ms=best_dur,
                    lines=yrc_lines,
                    plain=[l.text for l in yrc_lines],
                )
        lrc_raw = ((data.get("lrc") or {}).get("lyric")) or ""
        lines = [l for l in parse_lrc(lrc_raw) if not _is_credit_line(l.text)]
        if lines:
            return LyricsResult(status="ready", source="NetEase", recording_duration_ms=best_dur, lines=lines, plain=[l.text for l in lines])
    except Exception:
        return None
    return None


def _fetch_kugou(title: str, artist: str, duration_ms: int) -> LyricsResult | None:
    q = f"{artist} - {clean_search_title(title)}"
    status, body = _http_get(
        f"https://mobileservice.kugou.com/api/v3/search/song?version=9108&plat=0&pagesize=6&showtype=0&keyword={quote(q)}"
    )
    if status != 200 or not body:
        return None
    try:
        items = (json.loads(body).get("data") or {}).get("info") or []
    except Exception:
        return None
    best_hash = None
    best_dur = 0
    best_score = None
    for it in items:
        c_dur = int(it.get("duration") or 0) * 1000
        sc = _score_candidate(title, artist, duration_ms, it.get("songname") or "", it.get("singername") or "", c_dur)
        if sc is not None and (best_score is None or sc > best_score):
            best_score = sc
            best_hash = it.get("hash")
            best_dur = c_dur
    if not best_hash:
        return None

    st2, b2 = _http_get(f"https://lyrics.kugou.com/search?ver=1&man=yes&client=pc&hash={quote(best_hash)}")
    if st2 != 200 or not b2:
        return None
    try:
        cands = json.loads(b2).get("candidates") or []
        if not cands:
            return None
        cand = cands[0]
        st3, b3 = _http_get(
            f"https://lyrics.kugou.com/download?ver=1&client=pc&charset=utf8&fmt=lrc&id={cand['id']}&accesskey={cand['accesskey']}"
        )
        if st3 != 200 or not b3:
            return None
        content_b64 = json.loads(b3).get("content") or ""
        lrc_text = html.unescape(base64.b64decode(content_b64).decode("utf-8", errors="replace"))
        lines = [l for l in parse_lrc(lrc_text) if not _is_credit_line(l.text)]
        if lines:
            return LyricsResult(status="ready", source="KuGou", recording_duration_ms=best_dur, lines=lines, plain=[l.text for l in lines])
    except Exception:
        return None
    return None


class LyricsEngine:
    """Thread-safe lyrics lookup with disk cache and per-track offsets."""

    def __init__(self, cache_dir: Path, data_dir: Path) -> None:
        self.cache_dir = cache_dir / "lyrics"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.offsets_path = data_dir / "offsets.json"
        self.offsets: dict[str, int] = self._load_offsets()

    def _load_offsets(self) -> dict[str, int]:
        try:
            data = json.loads(self.offsets_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): int(v) for k, v in data.items()}
        except Exception:
            pass
        return {}

    def _save_offsets(self) -> None:
        try:
            self.offsets_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.offsets_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.offsets, indent=2), encoding="utf-8")
            tmp.replace(self.offsets_path)
        except Exception:
            pass

    @staticmethod
    def track_key(title: str, artist: str, duration_ms: int) -> str:
        raw = f"{normalize_key(title)}|{normalize_key(artist)}|{round(duration_ms / 1000)}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def get_offset(self, key: str) -> int:
        return self.offsets.get(key, 0)

    def adjust_offset(self, key: str, delta_ms: int) -> int:
        new_val = max(-5000, min(5000, self.offsets.get(key, 0) + delta_ms))
        self.offsets[key] = new_val
        self._save_offsets()
        return new_val

    def reset_offset(self, key: str) -> int:
        self.offsets.pop(key, None)
        self._save_offsets()
        return 0

    def _cache_file(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def _load_cache(self, key: str) -> LyricsResult | None:
        p = self._cache_file(key)
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            age = time.time() - float(data.get("cached_at", 0))
            status = data.get("status", "not_found")
            ttl = CACHE_TTL_READY_S if status == "ready" else CACHE_TTL_NOT_FOUND_S
            if age > ttl:
                return None
            lines = []
            for ln in data.get("lines", []):
                words = [
                    LyricWord(
                        text=w["text"],
                        first=w["first"],
                        last=w["last"],
                        start_ms=w["start_ms"],
                        end_ms=w["end_ms"],
                    )
                    for w in ln.get("words", [])
                ]
                lines.append(
                    LyricLine(
                        time_ms=ln["time_ms"],
                        end_ms=ln.get("end_ms"),
                        text=ln["text"],
                        words=words,
                    )
                )
            return LyricsResult(
                status=status,
                source=data.get("source", ""),
                instrumental=bool(data.get("instrumental", False)),
                recording_duration_ms=int(data.get("recording_duration_ms", 0)),
                lines=lines,
                plain=list(data.get("plain", [])),
                offset_ms=self.get_offset(key),
            )
        except Exception:
            return None

    def _save_cache(self, key: str, res: LyricsResult) -> None:
        try:
            payload = {
                "cached_at": time.time(),
                "status": res.status,
                "source": res.source,
                "instrumental": res.instrumental,
                "recording_duration_ms": res.recording_duration_ms,
                "plain": res.plain,
                "lines": [
                    {
                        "time_ms": ln.time_ms,
                        "end_ms": ln.end_ms,
                        "text": ln.text,
                        "words": [
                            {
                                "text": w.text,
                                "first": w.first,
                                "last": w.last,
                                "start_ms": w.start_ms,
                                "end_ms": w.end_ms,
                            }
                            for w in ln.words
                        ],
                    }
                    for ln in res.lines
                ],
            }
            p = self._cache_file(key)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(p)
        except Exception:
            pass

    def lookup(self, title: str, artist: str, album: str, duration_ms: int, force_refresh: bool = False) -> LyricsResult:
        key = self.track_key(title, artist, duration_ms)
        if not force_refresh:
            cached = self._load_cache(key)
            if cached is not None:
                return cached

        isrc, _ = _lookup_deezer_isrc(title, artist, duration_ms)

        # 1. Word-synced providers first
        res = _fetch_lrcmux(title, artist, album, duration_ms, isrc)
        if res and res.lines:
            res.offset_ms = self.get_offset(key)
            self._save_cache(key, res)
            return res

        res = _fetch_lyricsplus(title, artist, album, duration_ms)
        if res and res.lines:
            res.offset_ms = self.get_offset(key)
            self._save_cache(key, res)
            return res

        # 2. Exact-duration LRCLIB
        res = _fetch_lrclib(title, artist, album, duration_ms)
        if res and (res.lines or res.instrumental):
            res.offset_ms = self.get_offset(key)
            self._save_cache(key, res)
            return res

        # 3. NetEase (supports yrc word-level!) & KuGou
        res = _fetch_netease(title, artist, duration_ms)
        if res and (res.lines or res.instrumental):
            res.offset_ms = self.get_offset(key)
            self._save_cache(key, res)
            return res

        res = _fetch_kugou(title, artist, duration_ms)
        if res and res.lines:
            res.offset_ms = self.get_offset(key)
            self._save_cache(key, res)
            return res

        not_found = LyricsResult(status="not_found", offset_ms=self.get_offset(key))
        self._save_cache(key, not_found)
        return not_found
