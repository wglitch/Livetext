"""Livetext SR prototype. SR audio is decoded and transcribed in memory."""
import base64
import hmac
import io
import itertools
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import wave
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

import m3u8
import numpy as np
from faster_whisper import WhisperModel

SOURCES = (
    "https://ljud1-cdn.sr.se/lc/p1.m3u8",
    "https://sverigesradio.se/topsy/direkt/srapi/132.hls",
)
CHANNELS = {
    "p1": SOURCES,
    "p3": (
        "https://ljud1-cdn.sr.se/lc/p3.m3u8",
        "https://sverigesradio.se/topsy/direkt/srapi/164.hls",
    ),
    "ekot-direkt": (
        "https://ljud1-cdn.sr.se/lc/ekotdirekt.m3u8",
        "https://sverigesradio.se/topsy/direkt/srapi/4540.hls",
    ),
}
P4_CHANNELS = (
    ("p4-blekinge", "P4 Blekinge", "p4blek", 213),
    ("p4-dalarna", "P4 Dalarna", "p4dala", 223),
    ("p4-gotland", "P4 Gotland", "p4gotl", 205),
    ("p4-gavleborg", "P4 Gävleborg", "p4gavl", 210),
    ("p4-goteborg", "P4 Göteborg", "p4gbg", 212),
    ("p4-halland", "P4 Halland", "p4hall", 220),
    ("p4-jamtland", "P4 Jämtland", "p4jmtl", 200),
    ("p4-jonkoping", "P4 Jönköping", "p4jkpg", 203),
    ("p4-kalmar", "P4 Kalmar", "p4kalm", 201),
    ("p4-kristianstad", "P4 Kristianstad", "p4krist", 211),
    ("p4-kronoberg", "P4 Kronoberg", "p4kron", 214),
    ("p4-malmohus", "P4 Malmöhus", "p4malm", 207),
    ("p4-norrbotten", "P4 Norrbotten", "p4nbtn", 209),
    ("p4-sjuharad", "P4 Sjuhärad", "p4sju", 206),
    ("p4-skaraborg", "P4 Skaraborg", "p4skbg", 208),
    ("p4-stockholm", "P4 Stockholm", "p4sth", 701),
    ("p4-sormland", "P4 Sörmland", "p4sorm", 202),
    ("p4-uppland", "P4 Uppland", "p4uppl", 218),
    ("p4-varmland", "P4 Värmland", "p4vrml", 204),
    ("p4-vast", "P4 Väst", "p4vast", 219),
    ("p4-vasterbotten", "P4 Västerbotten", "p4vbtn", 215),
    ("p4-vasternorrland", "P4 Västernorrland", "p4vnrl", 216),
    ("p4-vastmanland", "P4 Västmanland", "p4vstm", 217),
    ("p4-orebro", "P4 Örebro", "p4oreb", 221),
    ("p4-ostergotland", "P4 Östergötland", "p4ostg", 222),
)
SVT_TEST = "svt-test"
YOUTUBE = "youtube"
CHANNEL_LABELS = {"p1": "P1", "p3": "P3", "ekot-direkt": "Ekot sänder direkt",
                  SVT_TEST: "SVT Play", YOUTUBE: "YouTube", "testkanal": "Testkanal"}
for channel, label, slug, sr_id in P4_CHANNELS:
    CHANNEL_LABELS[channel] = label
    CHANNELS[channel] = (
        f"https://ljud1-cdn.sr.se/lc/{slug}.m3u8",
        f"https://sverigesradio.se/topsy/direkt/srapi/{sr_id}.hls",
    )
CHANNELS["testkanal"] = CHANNELS["p3"]
CHANNELS[SVT_TEST] = CHANNELS[YOUTUBE] = ()
MODEL = os.environ.get("LIVETEXT_MODEL", "KBLab/kb-whisper-base")
DATABASE = Path(os.environ.get("LIVETEXT_DB", "data/livetext.sqlite3"))
PASSWORD = os.environ.get("LIVETEXT_PASSWORD", "")
HOST = os.environ.get("LIVETEXT_HOST", "127.0.0.1")
PORT = int(os.environ.get("LIVETEXT_PORT", "8765"))
BLOCK_SECONDS = 30
SAMPLE_RATE = 16000
RETENTION = 24 * 3600
TAB_CHANNEL = 'tab-audio'
TAB_PART_BLOCKS = 6 * 3600 // BLOCK_SECONDS
TAB_RATE = 48000
TAB_LEASE_SECONDS = 120
shared_tabs = {}
PAGE = Path(__file__).with_name("index.html")
lock = threading.Lock()
MAX_ACTIVE_JOBS = 3
active_jobs = {}
model_lock = threading.Lock()
model = None
english_model = None
inference = threading.Condition()
waiting_blocks = set()
inferencing = False


@dataclass
class ActiveJob:
    channel: str
    stop: threading.Event = field(default_factory=threading.Event)
    status: str = "Startar …"
    is_live: bool | None = None
    sentence_timing: bool = True
    language: str = "sv"


class UnusableBlock(Exception):
    pass


def set_status(job, message):
    with lock:
        if not job.stop.is_set():
            job.status = message


def get_model(language="sv"):
    global model, english_model
    with model_lock:
        if language == "en":
            if english_model is None:
                english_model = WhisperModel("base.en", device="cpu", compute_type="int8")
            return english_model
        if model is None:
            model = WhisperModel(MODEL, device="cpu", compute_type="int8")
        return model


def recognize_block(model, samples, job_id, stop, sentence_timing=False, language="sv"):
    global inferencing
    ticket = (time.monotonic_ns(), job_id)
    with inference:
        waiting_blocks.add(ticket)
        try:
            while not stop.is_set():
                if not inferencing:
                    with lock:
                        primary = next(
                            (active_id for active_id, job in active_jobs.items()
                             if not job.stop.is_set() and job.channel != TAB_CHANNEL),
                            None,
                        )
                        next_ticket = min(
                            waiting_blocks,
                            key=lambda pending: (pending[1] != primary, pending),
                        )
                        if ticket == next_ticket:
                            inferencing = True
                            break
                inference.wait(timeout=0.25)
            else:
                return None
        finally:
            waiting_blocks.remove(ticket)
            inference.notify_all()
    try:
        options = {"sentence_timing": True} if sentence_timing else {}
        if language != "sv":
            options["language"] = language
        return recognize(model, samples, **options)
    finally:
        with inference:
            inferencing = False
            inference.notify_all()


def fetch(url):
    with urlopen(url, timeout=12) as response:
        return response.read(), response.geturl()


def playlist(url):
    data, final_url = fetch(url)
    return m3u8.loads(data.decode("utf-8-sig"), uri=final_url)


def timed_segments(manifest):
    parts = []
    for segment in manifest.segments:
        date = segment.current_program_date_time
        if date is not None:
            start = date.timestamp()
            parts.append((start, start + segment.duration, segment))
    return parts


def decode_sr_audio(parts, start, duration, output_args):
    end = start + duration
    selected = [(a, b, s) for a, b, s in parts if b > start and a < end]
    if not selected or selected[0][0] > start or selected[-1][1] < end:
        raise UnusableBlock("Ljudet täcker inte hela blocket")
    for previous, following in zip(selected, selected[1:]):
        if abs(previous[1] - following[0]) > 0.25 or following[2].discontinuity:
            raise UnusableBlock("Avbrott i SR-strömmen")
    audio = bytearray()
    init_uri = None
    for _, _, segment in selected:
        if segment.byterange or (segment.key and segment.key.method != "NONE"):
            raise UnusableBlock("Ljudsegmentets format stöds inte")
        init = segment.init_section
        if init and init.absolute_uri != init_uri:
            if init.byterange:
                raise UnusableBlock("Initsegmentets format stöds inte")
            init_uri = init.absolute_uri
            audio.extend(fetch(init_uri)[0])
        audio.extend(fetch(segment.absolute_uri)[0])
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
         "-i", "pipe:0", "-ss", str(start - selected[0][0]), "-t", str(duration),
         "-vn", *output_args, "pipe:1"],
        input=audio, capture_output=True, check=True, timeout=20,
    )
    return result.stdout


def read_block(parts, start, duration=BLOCK_SECONDS):
    data = decode_sr_audio(parts, start, duration,
                           ["-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le"])
    samples = np.frombuffer(data, dtype="<f4")
    if samples.size < SAMPLE_RATE * (duration - (1 if duration == BLOCK_SECONDS else 0.25)):
        raise UnusableBlock("Det avkodade ljudblocket är för kort")
    return samples


def clip_window(parts, block, block_duration=BLOCK_SECONDS):
    block_end = block + block_duration
    ranges = []
    for start, end, segment in parts:
        if ranges and not segment.discontinuity and abs(start - ranges[-1][1]) <= 0.25:
            ranges[-1] = (ranges[-1][0], end)
        else:
            ranges.append((start, end))
    first, last = max(ranges, key=lambda span: min(span[1], block_end) - max(span[0], block),
                      default=(block, block))
    if min(last, block_end) - max(first, block) < 0.5:
        raise UnusableBlock("Blocket ligger utanför spolbufferten")
    return max(first, block - 10), min(last, block_end + 10)


def clip_wav(parts, start, duration):
    rate = 48000
    pcm = decode_sr_audio(parts, start, duration, ["-ac", "2", "-ar", str(rate), "-f", "s16le"])
    if len(pcm) < (duration - 0.05) * rate * 4:
        raise UnusableBlock("Ljudet täcker inte hela klippet")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((2, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return output.getvalue()


def media_playlist(url):
    manifest = playlist(url)
    if manifest.is_variant:
        variant = max(manifest.playlists, key=lambda item: item.stream_info.bandwidth)
        manifest = playlist(variant.absolute_uri)
    return manifest


def sr_clip(channel, start, duration, window_block=None):
    for url in CHANNELS[channel]:
        try:
            parts = timed_segments(media_playlist(url))
            if window_block is not None:
                start, end = clip_window(parts, window_block)
                duration = end - start
            wav = clip_wav(parts, start, duration)
        except (OSError, ValueError, UnusableBlock, subprocess.SubprocessError) as error:
            logging.warning("Kunde inte hämta SR-klipp (%s): %s", channel, type(error).__name__)
            continue
        return (wav, start) if window_block is not None else wav
    raise UnusableBlock("Det valda ljudet finns inte i SR:s tillgängliga spolbuffert. Prova ett nyare eller kortare klipp.")


def end_shared_tab(db, token, message):
    tab = shared_tabs.pop(token)
    active_jobs.pop(tab["job"], None)
    db.execute("UPDATE jobs SET ended = ?, status = ? WHERE id = ?", (time.time(), message, tab["job"]))


def new_tab_job(db, title, part, created):
    status = "Ljud från webbläsare delas med redaktionen."
    return db.execute(
        "INSERT INTO jobs (channel, title, created, updated, status) VALUES (?, ?, ?, ?, ?)",
        (TAB_CHANNEL, f"{title} · del {part + 1}", created, created, status),
    ).lastrowid


def tab_opus(pcm, rate=TAB_RATE):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar", str(rate),
         "-ac", "1", "-i", "pipe:0", "-ar", str(TAB_RATE), "-c:a", "libopus", "-b:a", "68k", "-vbr", "constrained", "-f", "ogg", "pipe:1"],
        input=pcm, capture_output=True, check=True, timeout=15,
    ).stdout


def tab_pcm(opus):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "ogg", "-i", "pipe:0",
         "-ac", "1", "-ar", str(TAB_RATE), "-f", "s16le", "pipe:1"],
        input=opus, capture_output=True, check=True, timeout=15,
    ).stdout


def tab_wav(db, job_id, block, window):
    radius = BLOCK_SECONDS if window else 0
    rows = {
        row[0]: row[1] for row in db.execute(
            "SELECT start, opus FROM tab_audio WHERE job_id = ? AND captured >= ? AND start BETWEEN ? AND ?",
            (job_id, time.time() - RETENTION, block - radius, block + radius),
        )
    }
    if block not in rows:
        raise UnusableBlock("Ljudblocket finns inte längre.")
    before = min(rows) if window else block
    pcm = bytearray()
    for start, opus in sorted(rows.items()):
        decoded = tab_pcm(opus)
        # Match the clipping UI's stereo PCM16 format, while the archive stays mono.
        samples = np.frombuffer(decoded, dtype="<i2").reshape(-1, 1)
        if window:
            left = max(0, (block - 10 - start) * TAB_RATE)
            right = max(0, (block + BLOCK_SECONDS + 10 - start) * TAB_RATE)
            samples = samples[left:right]
        pcm.extend(np.repeat(samples, 2, axis=1).tobytes())
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((2, 2, TAB_RATE, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return output.getvalue(), max(block - 10, before)


def prune(db):
    cutoff = time.time() - RETENTION
    db.execute("DELETE FROM local_share WHERE updated < ?", (cutoff,))
    db.execute("DELETE FROM job_blocks WHERE (job_id, start) IN (SELECT job_id, start FROM tab_audio WHERE captured < ?)", (cutoff,))
    db.execute("DELETE FROM tab_audio WHERE captured < ?", (cutoff,))
    db.execute("DELETE FROM job_blocks WHERE saved_at < ?", (cutoff,))
    db.execute("DELETE FROM job_blocks WHERE job_id IN (SELECT id FROM jobs WHERE ended < ?)", (cutoff,))
    db.execute("DELETE FROM jobs WHERE ended < ?", (cutoff,))


def maintain_database():
    while True:
        with lock, sqlite3.connect(DATABASE) as db:
            for token, tab in list(shared_tabs.items()):
                if time.monotonic() - tab["seen"] >= TAB_LEASE_SECONDS:
                    end_shared_tab(db, token, "Flikdelningen upphörde.")
            prune(db)
        time.sleep(30)


def format_transcript(segments):
    paragraphs = []
    words = []
    previous_end = None
    for segment in segments:
        text = segment.text.strip()
        if not text:
            continue
        if previous_end is not None:
            pause = round(segment.start - previous_end, 3)
            ending = words[-1].rstrip('"”»’\')]}')
            if ending.endswith("?") or pause >= 0.75 or (ending.endswith((".", "!")) and pause >= 0.3):
                paragraphs.append(" ".join(words))
                words = []
        words.append(text)
        previous_end = segment.end
    if words:
        paragraphs.append(" ".join(words))
    return "\n\n".join(paragraphs)


SENTENCE_ABBREVIATIONS = {"bl.a.", "dvs.", "d.v.s.", "dr.", "etc.", "fr.o.m.", "kl.", "m.fl.", "m.m.", "t.ex.", "t.o.m.", "ca."}


def timed_sentences(segments, duration):
    sentences = []
    words = []
    start = None
    previous_end = None
    paragraph = False
    for segment in segments:
        if segment.text.strip() and not segment.words:
            return []
        for word in segment.words or ():
            text = word.word.strip()
            if not text:
                continue
            if not words:
                if word.start is None or not math.isfinite(word.start) or not 0 <= word.start < duration:
                    return []
                # Normalize model scalars before persisting timestamps and flags as JSON.
                start = round(float(word.start), 3)
                paragraph = previous_end is not None and float(word.start) - previous_end >= 0.75
            words.append(text)
            previous_end = float(word.end) if word.end is not None and math.isfinite(word.end) else None
            ending = text.rstrip('"”»’\')]}')
            terminal = ending.endswith(("!", "?")) or (
                ending.endswith(".") and ending.casefold() not in SENTENCE_ABBREVIATIONS
                and not re.fullmatch(r"[A-Za-zÅÄÖåäö0-9]\.", ending)
            )
            if terminal:
                sentences.append({"text": " ".join(words), "offset": start,
                                  "end": max(start, min(duration, previous_end)) if previous_end is not None else None, "paragraph": paragraph})
                words = []
    if words:
        sentences.append({"text": " ".join(words), "offset": start,
                          "end": max(start, min(duration, previous_end)) if previous_end is not None else None, "paragraph": paragraph})
    return sentences


def recognize(model, samples, sentence_timing=False, language="sv"):
    options = dict(language=language, task="transcribe", beam_size=1, vad_filter=True, condition_on_previous_text=False)
    if sentence_timing:
        try:
            segments, _ = model.transcribe(samples, word_timestamps=True, **options)
            segments = list(segments)
        except Exception:
            logging.exception("Ordtidsstämplarna misslyckades. Försöker transkribera blocket utan dem.")
        else:
            transcript = format_transcript(segments)
            try:
                return transcript, timed_sentences(segments, len(samples) / SAMPLE_RATE)
            except Exception:
                logging.exception("Kunde inte skapa meningstider. Sparar blockets transkribering.")
                return transcript, []
    segments, _ = model.transcribe(samples, word_timestamps=False, **options)
    return format_transcript(segments)


def normalize_svt_url(value):
    try:
        url = urlsplit(value.strip())
    except ValueError:
        return None
    if (url.scheme != "https" or url.netloc.lower() not in ("svtplay.se", "www.svtplay.se")
            or not re.fullmatch(r"/video/[A-Za-z0-9]+(?:/[\w%-]+)*/?", url.path)):
        return None
    return "https://www.svtplay.se" + url.path


def normalize_youtube_url(value):
    try:
        url = urlsplit(value.strip())
    except ValueError:
        return None
    if url.scheme != "https":
        return None
    host = url.netloc.lower()
    parts = url.path.strip("/").split("/")
    if host == "youtu.be" and len(parts) == 1:
        video = parts[0]
    elif host in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        if parts == ["watch"]:
            video = parse_qs(url.query).get("v", [""])[0]
        elif len(parts) == 2 and parts[0] in {"live", "shorts"}:
            video = parts[1]
        else:
            return None
    else:
        return None
    return "https://www.youtube.com/watch?v=" + video if re.fullmatch(r"[A-Za-z0-9_-]{11}", video) else None


def youtube_media(url):
    from yt_dlp import YoutubeDL

    with YoutubeDL({"format": "bestaudio/best", "noplaylist": True, "quiet": True,
                    "socket_timeout": 15, "retries": 1, "cachedir": False}) as extractor:
        info = extractor.extract_info(url, download=False, ie_key="Youtube")
    media = info.get("url") or ""
    if info.get("has_drm") or urlsplit(media).scheme != "https":
        raise ValueError("YouTube gav inget spelbart ljudspår.")
    return (media, info.get("title") or "YouTube", bool(info.get("is_live")),
            info.get("duration"), (info.get("protocol") or "").startswith("m3u8"))


def playback_time(seconds):
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes:02d}:{rest:02d}"


def transcribe_youtube(job_id, job, url):
    try:
        set_status(job, "Hämtar ljud från YouTube …")
        media, title, job.is_live, duration, is_hls = youtube_media(url)
        with sqlite3.connect(DATABASE) as db:
            db.execute("UPDATE jobs SET title = ?, youtube_live = ? WHERE id = ?", (title, job.is_live, job_id))
        if job.stop.is_set():
            return
        set_status(job, "Laddar den engelska talmodellen …" if job.language == "en" else "Laddar KB-Whisper …")
        model = get_model("en") if job.language == "en" else get_model()
        manifest = None
        if job.is_live and is_hls:
            try:
                candidate = media_playlist(media)
                if timed_segments(candidate):
                    manifest = candidate
            except (OSError, ValueError):
                logging.warning("YouTubes tidsstämplade spellista kunde inte läsas.")
        if manifest is not None:
            blocks = stream_timed_svt_blocks(media, manifest, job.stop)
        else:
            blocks = ((start, samples, None) for start, samples in stream_svt_blocks(media, job.stop))
        completed = 0
        progress = ""
        with closing(blocks):
            for start, samples, timestamp in blocks:
                if job.stop.is_set():
                    break
                set_status(job, f"Transkriberar YouTube · block {completed + 1}{progress} …")
                began = time.monotonic()
                options = {"language": job.language} if job.language == "en" else {}
                result = recognize_block(model, samples, job_id, job.stop, True, **options)
                elapsed = round(time.monotonic() - began, 1)
                if job.stop.is_set():
                    break
                text, sentences = result if isinstance(result, tuple) else (result, None)
                seconds = len(samples) / SAMPLE_RATE
                pcm = (np.clip(samples, -1, 32767 / 32768) * 32768).astype("<i2").tobytes()
                opus = tab_opus(pcm, SAMPLE_RATE)
                delay = round(max(0, time.time() - timestamp - seconds), 1) if timestamp is not None else None
                save_block(job_id, start, text, elapsed, seconds, delay=delay, sentences=sentences, opus=opus)
                completed += 1
                if not job.is_live:
                    progress = f" · Bearbetat {playback_time(start + seconds)}"
                    if isinstance(duration, (int, float)) and math.isfinite(duration) and duration > 0:
                        progress += f" av {playback_time(duration)}"
                set_status(job, f"YouTube · {completed} block{progress}")
        set_status(job, f"YouTube klart · {completed} block{progress}." if completed else "YouTube gav inget ljud.")
    except ImportError:
        set_status(job, "Installera yt-dlp på servern för att använda YouTube.")
    except Exception as error:
        logging.warning("YouTube kunde inte läsas: %s", error)
        set_status(job, "Kunde inte läsa ljudet från YouTube. Prova Annat ljud (via webbläsare).")


def svt_info(url):
    from yt_dlp import YoutubeDL

    with YoutubeDL({
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "socket_timeout": 15,
        "retries": 1,
        "cachedir": False,
    }) as extractor:
        info = extractor.extract_info(url, download=False, ie_key="SVTPlay")
    if info.get("has_drm"):
        raise ValueError("SVT-sändningen är DRM-skyddad.")
    return info


def svt_hls_audio(info, format_id=None):
    return next((
        entry for entry in reversed(info.get("formats") or [])
        if entry.get("protocol", "").startswith("m3u8")
        and entry.get("vcodec") == "none"
        and entry.get("acodec") != "none"
        and not entry.get("has_drm")
        and urlsplit(entry.get("url") or "").scheme == "https"
        and entry.get("format_id")
        and (format_id is None or entry["format_id"] == format_id)
    ), None)


def svt_media(url):
    info = svt_info(url)
    live_status = info.get("live_status")
    if live_status == "is_upcoming":
        raise ValueError("SVT-sändningen har inte börjat än.")
    is_live = bool(info.get("is_live") or live_status == "is_live")
    media_url = info.get("url") or ""
    if urlsplit(media_url).scheme != "https":
        raise ValueError("SVT gav ingen spelbar ljudadress.")
    duration = info.get("duration") or 0
    if not is_live and (not math.isfinite(duration) or duration < 1):
        raise ValueError("Kunde inte läsa avsnittets längd från SVT.")
    title = info.get('title') or 'SVT Play'
    series = info.get('series')
    if series and series.casefold() not in title.casefold():
        title = f'{series} – {title}'
    return media_url, duration, title, is_live, svt_hls_audio(info) if is_live else None


def svt_sample_offsets(duration):
    latest = max(0, math.floor(duration) - BLOCK_SECONDS)
    middle = max(0, (math.floor(duration) - BLOCK_SECONDS) // 2)
    if duration < 2 * BLOCK_SECONDS:
        return [0]
    if duration < 3 * BLOCK_SECONDS:
        return sorted({0, latest})
    return [0, middle, latest]


def svt_decode_command(media_url, start=None, duration=BLOCK_SECONDS, output_args=None):
    command = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-protocol_whitelist", "https,tls,tcp,crypto", "-rw_timeout", "15000000",
    ]
    if start is not None:
        command.extend(["-ss", str(start)])
    command.extend(["-i", media_url, "-map", "0:a:0"])
    if start is not None:
        command.extend(["-t", str(duration)])
    return command + ["-vn", *(output_args or ["-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le"]), "pipe:1"]


def svt_recording_clip(url, start, duration):
    media_url, total, _, is_live, _ = svt_media(url)
    first, last = max(0, start - 10), min(total, start + duration + 10)
    if is_live or last <= start:
        raise UnusableBlock("Avsnittets ljud är inte tillgängligt.")
    rate = 48000
    pcm = subprocess.run(svt_decode_command(media_url, first, last - first,
                                          ["-ac", "2", "-ar", str(rate), "-f", "s16le"]),
                         capture_output=True, check=True, timeout=60).stdout
    if len(pcm) < (start - first + 0.1) * rate * 4:
        raise UnusableBlock("Avsnittets ljud är för kort.")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((2, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return output.getvalue(), first


def read_svt_sample(media_url, start):
    result = subprocess.run(
        svt_decode_command(media_url, start),
        capture_output=True, check=True, timeout=90,
    )
    samples = np.frombuffer(result.stdout, dtype="<f4")
    duration = len(samples) / SAMPLE_RATE
    logging.info("SVT: FFmpeg avkodade %.2f s från position %d.", duration, start)
    if duration < 1:
        raise ValueError(f"SVT gav bara {duration:.2f} s avkodat ljud vid {start} s.")
    return samples


def stream_svt_blocks(media_url, stop):
    with subprocess.Popen(svt_decode_command(media_url), stdout=subprocess.PIPE) as process:
        finished = threading.Event()

        def stop_decoder():
            while not finished.wait(0.25):
                if stop.is_set():
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            process.kill()
                    return

        watcher = threading.Thread(target=stop_decoder, daemon=True)
        watcher.start()
        try:
            start = 0
            block_bytes = BLOCK_SECONDS * SAMPLE_RATE * 4
            while not stop.is_set():
                data = process.stdout.read(block_bytes)
                if stop.is_set():
                    break
                if not data:
                    code = process.wait(timeout=20)
                    if code:
                        raise subprocess.CalledProcessError(code, process.args)
                    break
                yield start, np.frombuffer(data, dtype="<f4")
                start += BLOCK_SECONDS
        finally:
            finished.set()
            watcher.join()
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def stream_timed_svt_blocks(url, manifest, stop):
    start = origin = None
    last_end = None
    last_update = time.monotonic()
    while not stop.is_set():
        parts = timed_segments(manifest)
        if parts:
            if last_end is None or parts[-1][1] > last_end:
                last_end = parts[-1][1]
                last_update = time.monotonic()
            earliest = math.ceil(parts[0][0] / BLOCK_SECONDS) * BLOCK_SECONDS
            latest = math.floor(parts[-1][1] / BLOCK_SECONDS) * BLOCK_SECONDS - BLOCK_SECONDS
            if earliest <= latest and (start is None or start <= latest):
                if start is None or start < earliest:
                    start = latest if origin is None else earliest
                    if origin is None:
                        origin = start
                try:
                    samples = read_block(parts, start)
                except (UnusableBlock, OSError, subprocess.SubprocessError) as error:
                    logging.warning("Hoppar över SVT-block: %s", type(error).__name__)
                else:
                    yield start - origin, samples, start
                start += BLOCK_SECONDS
                continue
            if manifest.is_endlist:
                if start is not None and parts[-1][1] - start >= 1:
                    try:
                        samples = read_block(parts, start, parts[-1][1] - start)
                        yield start - origin, samples, start
                    except UnusableBlock:
                        pass
                return
        if time.monotonic() - last_update >= 90 or stop.wait(2):
            return
        try:
            manifest = media_playlist(url)
        except (OSError, ValueError) as error:
            logging.warning("Kunde inte uppdatera SVT-strömmen: %s", type(error).__name__)


def transcribe_svt(job_id, job, url, full_program=False):
    stop = job.stop
    try:
        set_status(job, "Läser avsnittet på SVT Play …")
        media_url, duration, title, is_live, hls = svt_media(url)
        manifest = None
        if hls:
            try:
                candidate = media_playlist(hls["url"])
                if timed_segments(candidate):
                    manifest = candidate
            except (OSError, ValueError):
                logging.warning("SVT:s tidsstämplade ljudspår kunde inte läsas.")
        with lock:
            job.is_live = is_live
        with sqlite3.connect(DATABASE) as db:
            db.execute("UPDATE jobs SET title = ?, svt_audio_format = ?, svt_recording = ? WHERE id = ?",
                       (title, hls["format_id"] if manifest is not None else None, int(not is_live), job_id))
        if stop.is_set():
            set_status(job, "Stoppad")
            return
        set_status(job, "Laddar KB-Whisper för SVT …")
        model = get_model()
        full_program = full_program or is_live
        offsets = [] if full_program else svt_sample_offsets(duration)
        if manifest is not None:
            audio_blocks = stream_timed_svt_blocks(hls["url"], manifest, stop)
        elif full_program:
            audio_blocks = ((start, samples, None) for start, samples in stream_svt_blocks(media_url, stop))
        else:
            audio_blocks = ((start, read_svt_sample(media_url, start), None) for start in offsets)
        decoded_until = 0
        completed = 0
        with closing(audio_blocks):
            for index in itertools.count(1):
                if stop.is_set():
                    break
                if is_live:
                    set_status(job, f"Transkriberar SVT live · block {index} …")
                elif full_program:
                    set_status(job, f"Bearbetar hela programmet · block {index} …")
                else:
                    if index > len(offsets):
                        break
                    set_status(job, f"Bearbetar SVT-prov {index} av {len(offsets)} …")
                began = time.monotonic()
                block = next(audio_blocks, None)
                if block is None or stop.is_set():
                    break
                start, samples, audio_start = block
                result = recognize_block(model, samples, job_id, stop,
                                         job.sentence_timing and (not is_live or audio_start is not None))
                text, sentences = result if isinstance(result, tuple) else (result, None)
                seconds = len(samples) / SAMPLE_RATE
                if stop.is_set():
                    break
                save_block(job_id, start, text, round(time.monotonic() - began, 1), round(seconds, 2),
                           audio_start=audio_start, sentences=sentences)
                completed += 1
                decoded_until = start + seconds
        if stop.is_set():
            set_status(job, "Stoppad")
        elif not completed:
            set_status(job, "SVT gav inget avkodat ljud.")
        elif is_live:
            set_status(job, f"SVT:s liveström tog slut. {completed} block bearbetade.")
        elif full_program and decoded_until < duration - 2:
            set_status(job, f"Ljudströmmen tog slut vid {decoded_until:.1f} av {duration:.1f} s. Delresultatet visas.")
        elif full_program:
            set_status(job, f"Programmet är klart. {completed} block bearbetade.")
        else:
            set_status(job, f"SVT-test klart. {completed} prov bearbetade.")
    except ImportError:
        set_status(job, "Installera requirements-svt.txt och försök igen.")
    except ValueError as error:
        logging.warning("SVT-testet: %s", error)
        set_status(job, str(error))
    except subprocess.CalledProcessError as error:
        logging.error("FFmpeg kunde inte avkoda SVT:s ljud (kod %s).", error.returncode)
        set_status(job, "Kunde inte avkoda ljudspåret från SVT.")
    except Exception as error:
        logging.error("SVT-testet misslyckades: %s", error)
        set_status(job, "SVT-testet misslyckades. Se serverloggen för detaljer.")


def save_block(job_id, start, transcript, elapsed, duration=30, delay=None, music_filtered=False, audio_start=None, sentences=None, opus=None):
    with sqlite3.connect(DATABASE) as db:
        db.execute(
            "INSERT INTO job_blocks (job_id, start, transcript, elapsed, duration, delay, music_filtered, audio_start, saved_at, sentences) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, start, transcript, elapsed, duration, delay, int(music_filtered), audio_start, time.time(),
             json.dumps(sentences, ensure_ascii=False) if sentences else None),
        )
        db.execute("UPDATE jobs SET updated = ? WHERE id = ?", (time.time(), job_id))
        if opus is not None:
            db.execute("INSERT INTO tab_audio VALUES (?, ?, ?, ?)", (job_id, start, time.time(), opus))


def transcribe_radio(job_id, job):
    channel = job.channel
    stop = job.stop
    from music_filter import MusicFilter

    sources = CHANNELS[channel]
    label = CHANNEL_LABELS[channel]
    set_status(job, "Laddar musikfiltret och KB-Whisper …")
    music_filter = MusicFilter()
    model = get_model()
    source_index = 0
    media_url = sources[0]
    start = None
    while not stop.is_set():
        stage = "ljudhämtningen"
        try:
            manifest = playlist(media_url)
            if manifest.is_variant:
                media_url = max(
                    manifest.playlists, key=lambda item: item.stream_info.bandwidth
                ).absolute_uri
                manifest = playlist(media_url)
            parts = timed_segments(manifest)
            if not parts:
                raise ValueError("SR:s spellista saknar tidskoder")
            latest = math.floor(parts[-1][1] / BLOCK_SECONDS) * BLOCK_SECONDS - BLOCK_SECONDS
            earliest = math.ceil(parts[0][0] / BLOCK_SECONDS) * BLOCK_SECONDS
            if latest < earliest or (start is not None and start > latest):
                stop.wait(2)
                continue
            if start is None or start < earliest:
                start = latest

            began = time.monotonic()
            set_status(job, f"Transkriberar {label} …")
            samples = read_block(parts, start)
            stage = "musikfiltret"
            music_filtered = music_filter.is_music_only(samples)
            stage = "talmodellen"
            result = "" if music_filtered else recognize_block(model, samples, job_id, stop, job.sentence_timing)
            if stop.is_set():
                break
            transcript, sentences = result if isinstance(result, tuple) else (result, None)
            elapsed = round(time.monotonic() - began, 1)
            delay = round(max(0, time.time() - start - BLOCK_SECONDS), 1)
            stage = "sparandet"
            save_block(job_id, start, transcript, elapsed, delay=delay, music_filtered=music_filtered,
                       sentences=sentences)
            set_status(job, f"{label} pågår. Senaste blocket tog {elapsed:g} s, eftersläpning {delay:g} s.")
            start += BLOCK_SECONDS
        except UnusableBlock as error:
            logging.warning("%s", error)
            set_status(job, str(error))
            start += BLOCK_SECONDS
            stop.wait(2)
        except Exception:
            logging.exception("%s: fel i %s för block %s", label, stage, start)
            set_status(job, f"Tillfälligt fel i {stage}. Försöker igen …")
            if stage == "ljudhämtningen":
                source_index = (source_index + 1) % len(sources)
                media_url = sources[source_index]
            stop.wait(5)
    set_status(job, "Stoppad")


def run_job(job_id, job, svt_url, full_program):
    try:
        if job.channel == SVT_TEST:
            transcribe_svt(job_id, job, svt_url, full_program)
        elif job.channel == YOUTUBE:
            transcribe_youtube(job_id, job, svt_url)
        else:
            transcribe_radio(job_id, job)
    except ImportError:
        logging.exception("Ett beroende saknas")
        set_status(job, "Installera paketen från requirements.txt och starta om Livetext.")
    except Exception:
        logging.exception("Transkriberingen kunde inte starta")
        set_status(job, "Transkriberingen kunde inte starta. Se serverloggen.")
    finally:
        with lock:
            with sqlite3.connect(DATABASE) as db:
                db.execute("UPDATE jobs SET ended = ?, status = ? WHERE id = ?",
                           (time.time(), "Stoppad" if job.stop.is_set() else job.status, job_id))
            active_jobs.pop(job_id, None)


class Handler(BaseHTTPRequestHandler):
    def send_body(self, code, content_type, body, content_security_policy=None, audio_start=None):
        range_header = self.headers.get("Range") if code == 200 and content_type == "audio/wav" and self.command == "GET" else None
        total = len(body)
        content_range = None
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
            if match and (match[1] or match[2]) and len(range_header) < 70:
                first = int(match[1]) if match[1] else max(0, total - int(match[2]))
                last = min(total - 1, int(match[2])) if match[1] and match[2] else total - 1
                if first <= last:
                    body = body[first:last + 1]
                    content_range = f"bytes {first}-{last}/{total}"
                    code = 206
            if content_range is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        if content_type == "audio/wav" and self.command == "GET":
            self.send_header("Accept-Ranges", "bytes")
        if content_range is not None:
            self.send_header("Content-Range", content_range)
        if content_security_policy:
            self.send_header("Content-Security-Policy", content_security_policy)
        self.send_header("Cache-Control", "no-store")
        if audio_start is not None:
            self.send_header("X-Livetext-Audio-Start", str(audio_start))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        if not PASSWORD:
            return True
        expected = b"Basic " + base64.b64encode(f"livetext:{PASSWORD}".encode())
        if hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected):
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Livetext"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def json_response(self, code, payload):
        self.send_body(code, "application/json; charset=utf-8", json.dumps(payload).encode())

    def do_GET(self):
        if not self.authorized():
            return
        request = urlsplit(self.path)
        if request.path in ("/", "/transkribera-ljudfil", "/jamfor-ljudfiler", "/bevakning", "/flikljud", "/sa-gor-du", "/diktering"):
            policy = None
            if request.path in ("/transkribera-ljudfil", "/jamfor-ljudfiler", "/flikljud", "/diktering"):
                policy = (
                    "default-src 'none'; script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval' blob: https://cdn.jsdelivr.net; "
                    "worker-src 'self' blob:; media-src blob:; img-src 'self'; style-src 'unsafe-inline'; "
                    "connect-src 'self' https://cdn.jsdelivr.net https://huggingface.co https://*.huggingface.co https://*.hf.co; "
                    "form-action 'none'; base-uri 'none'"
                )
            self.send_body(200, "text/html; charset=utf-8", PAGE.read_bytes(), policy)
            return
        if request.path in ("/livetext-icon-32.png", "/livetext-icon-180.png"):
            self.send_body(200, "image/png", PAGE.with_name(request.path[1:]).read_bytes())
            return
        if request.path in ("/local-transcription.js", "/audio-comparison.js", "/watch.js", "/tab-audio.js", "/tab-audio-worklet.js", "/dictation.js"):
            self.send_body(200, "text/javascript; charset=utf-8", PAGE.with_name(request.path[1:]).read_bytes())
            return
        if request.path == "/tab-audio-wav":
            self.send_tab_audio(parse_qs(request.query))
            return
        if request.path not in ("/jobs", "/state", "/watch-state"):
            self.send_error(404)
            return
        cutoff = time.time() - RETENTION
        query = parse_qs(request.query)
        with lock, sqlite3.connect(DATABASE) as db:
            db.row_factory = sqlite3.Row
            if request.path == "/watch-state":
                primary = next((job_id for job_id, job in active_jobs.items() if not job.stop.is_set() and job.channel != TAB_CHANNEL), None)
                payload = []
                for job_id, job in active_jobs.items():
                    if job.stop.is_set():
                        continue
                    entry = db.execute("SELECT title, episode_url, svt_recording FROM jobs WHERE id = ?", (job_id,)).fetchone()
                    if entry is None:
                        continue
                    blocks = db.execute(
                        "SELECT start, transcript, duration, delay, elapsed, music_filtered, bookmarked, audio_start, sentences FROM job_blocks "
                        "WHERE job_id = ? ORDER BY start DESC LIMIT 60", (job_id,),
                    ).fetchall()
                    payload.append({
                        "id": job_id, "channel": job.channel, "title": entry["title"],
                        "episode_url": entry["episode_url"], "svt_recording": entry["svt_recording"], "is_live": job.is_live, "primary": job_id == primary,
                        "status": job.status, "sources": CHANNELS.get(job.channel, ()),
                        "blocks": [dict(row) for row in reversed(blocks)],
                    })
            elif request.path == "/jobs":
                jobs = db.execute(
                    "SELECT * FROM jobs WHERE ended IS NULL OR ended >= ? ORDER BY id DESC", (cutoff,),
                ).fetchall()
                payload = {
                    "jobs": [dict(row) for row in jobs],
                    "max_radio_jobs": MAX_ACTIVE_JOBS,
                    "channels": [
                        {"key": key, "label": CHANNEL_LABELS[key]}
                        for key in ("p1", "p3", "ekot-direkt", SVT_TEST)
                    ],
                    "p4": [{"key": key, "label": label} for key, label, _, _ in P4_CHANNELS],
                }
            else:
                job = db.execute(
                    "SELECT * FROM jobs WHERE id = ? AND (ended IS NULL OR ended >= ?)",
                    (query.get("job", [""])[0], cutoff),
                ).fetchone()
                if job is None:
                    payload = None
                else:
                    running = active_jobs.get(job["id"])
                    payload = {
                        "job": dict(job),
                        "active": running is not None,
                        "stopping": running is not None and running.stop.is_set(),
                        "is_live": running.is_live if running is not None else job["youtube_live"],
                        "status": running.status if running is not None else job["status"],
                        "sources": CHANNELS.get(job["channel"], ()),
                        "episode_url": job["episode_url"],
                        "blocks": [dict(row) for row in db.execute(
                            "SELECT * FROM job_blocks WHERE job_id = ? ORDER BY start", (job["id"],),
                        )],
                    }
        if payload is None:
            self.json_response(404, {"error": "Transkriberingen finns inte längre."})
        else:
            self.json_response(200, payload)

    def do_POST(self):
        if not self.authorized():
            return
        if self.headers.get("X-Livetext") != "1":
            self.send_error(403)
            return
        request = urlsplit(self.path)
        query = parse_qs(request.query)
        if request.path == "/share-local":
            self.share_local(query)
            return
        if request.path.startswith("/shared-tab/"):
            self.handle_shared_tab(request.path.removeprefix("/shared-tab/"), query)
            return
        if request.path in ("/sr-clip", "/svt-clip"):
            self.send_live_clip(query, svt=request.path == "/svt-clip")
            return
        if request.path == "/bookmark":
            self.save_bookmark(query)
            return
        if request.path not in ("/start", "/stop"):
            self.send_error(404)
            return
        if request.path == "/stop":
            with lock:
                requested = query.get("job", [""])[0]
                for job_id, job in active_jobs.items():
                    if requested == str(job_id):
                        if job.channel == TAB_CHANNEL:
                            token = next(token for token, tab in shared_tabs.items() if tab["job"] == job_id)
                            with sqlite3.connect(DATABASE) as db:
                                end_shared_tab(db, token, "Flikdelningen stoppades av redaktionen.")
                        else:
                            job.stop.set()
                            job.status = "Stoppar transkriberingen …"
                        break
            self.json_response(200, {})
            return
        channel = query.get("channel", ["p1"])[0]
        if channel not in CHANNELS or channel == "testkanal":
            self.json_response(400, {"error": "Välj en kanal eller SVT Play."})
            return
        svt_url = None
        if channel == SVT_TEST:
            svt_url = normalize_svt_url(query.get("url", [""])[0])
            if not svt_url:
                self.json_response(400, {"error": "Klistra in en HTTPS-länk till ett avsnitt på SVT Play."})
                return
        language = "sv"
        if channel == YOUTUBE:
            language = query.get("language", ["sv"])[0]
            if language not in {"sv", "en"}:
                self.json_response(400, {"error": "Välj svenska eller engelska."})
                return
            svt_url = normalize_youtube_url(query.get("url", [""])[0])
            if not svt_url:
                self.json_response(400, {"error": "Klistra in en HTTPS-länk till en YouTube-video eller livesändning."})
                return
        with lock:
            same_channel = next((job_id for job_id, job in active_jobs.items()
                                 if job.channel == channel), None)
            if same_channel is not None:
                response, payload = 409, {"job": same_channel}
            elif len(active_jobs) >= MAX_ACTIVE_JOBS:
                response, payload = 409, {"error": f"{MAX_ACTIVE_JOBS} källor kör redan."}
            else:
                now = time.time()
                job = ActiveJob(channel, language=language)
                with sqlite3.connect(DATABASE) as db:
                    job_id = db.execute(
                        "INSERT INTO jobs (channel, title, created, updated, status, episode_url) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (channel, CHANNEL_LABELS[channel], now, now, job.status, svt_url),
                    ).lastrowid
                active_jobs[job_id] = job
                threading.Thread(
                    target=run_job, args=(job_id, job, svt_url, query.get("mode") != ["sample"]),
                    daemon=True,
                ).start()
                response, payload = 201, {"job": job_id}
        self.json_response(response, payload)

    def share_local(self, query):
        key = query.get("key", [""])[0]
        if not re.fullmatch(r"[a-f0-9-]{36}", key):
            self.json_response(400, {"error": "Ogiltig delning."})
            return
        try:
            if query.get("finish") == ["1"]:
                count = int(query.get("count", [""])[0])
                if count < 1:
                    raise ValueError
                now = time.time()
                with sqlite3.connect(DATABASE) as db:
                    db.execute("BEGIN IMMEDIATE")
                    existing = db.execute("SELECT id FROM jobs WHERE share_key = ?", (key,)).fetchone()
                    if existing:
                        job_id = existing[0]
                    else:
                        staged = db.execute("SELECT COUNT(*), MAX(start), MIN(title) FROM local_share WHERE share_key = ?",
                                            (key,)).fetchone()
                        if staged[:2] != (count, (count - 1) * BLOCK_SECONDS):
                            self.json_response(409, {"error": "Både text och ljud måste vara uppladdade för att jobbet ska delas."})
                            return
                        job_id = db.execute(
                            "INSERT INTO jobs (channel,title,created,updated,ended,status,share_key) VALUES (?,?,?,?,?,?,?)",
                            (TAB_CHANNEL, staged[2], now, now, now, "Delat från ett lokalt jobb", key),
                        ).lastrowid
                        db.execute("INSERT INTO job_blocks (job_id,start,duration,transcript,bookmarked,sentences,saved_at) "
                                   "SELECT ?,start,duration,transcript,bookmarked,sentences,? FROM local_share WHERE share_key = ?",
                                   (job_id, now, key))
                        db.execute("INSERT INTO tab_audio SELECT ?,start,?,opus FROM local_share WHERE share_key = ?",
                                   (job_id, now, key))
                        db.execute("DELETE FROM local_share WHERE share_key = ?", (key,))
                self.json_response(200, {"job": job_id})
                return

            start = int(query.get("start", [""])[0])
            length = int(self.headers.get("Content-Length", "0"))
            if start < 0 or start % BLOCK_SECONDS:
                raise ValueError
            if not 6 <= length <= TAB_RATE * BLOCK_SECONDS * 2 + 64004:
                raise ValueError
            size = int.from_bytes(self.rfile.read(4), "little")
            if not 2 <= size <= 64000 or not 0 < length - 4 - size <= TAB_RATE * BLOCK_SECONDS * 2:
                raise ValueError
            meta = json.loads(self.rfile.read(size))
            pcm = self.rfile.read(length - 4 - size)
            if len(pcm) != length - 4 - size or len(pcm) % 2:
                raise ValueError
            title, transcript = meta["title"].strip()[:150], meta["text"]
            if not title or not isinstance(transcript, str):
                raise ValueError
            duration = len(pcm) / (TAB_RATE * 2)
            sentences = []
            for item in meta.get("sentences") or []:
                offset, end = item["offset"], item.get("end")
                if offset is not None and not 0 <= float(offset) < duration:
                    raise ValueError
                if end is not None and (offset is None or not float(offset) < float(end) <= duration + .01):
                    raise ValueError
                if not isinstance(item["text"], str):
                    raise ValueError
                sentences.append({"text": item["text"], "offset": float(offset) if offset is not None else None,
                                  "end": min(float(end), duration) if end is not None else None,
                                  "paragraph": bool(item.get("paragraph")), "bookmarked": bool(item.get("bookmarked"))})
            opus = tab_opus(pcm)
            with sqlite3.connect(DATABASE) as db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM jobs WHERE share_key = ?", (key,)).fetchone():
                    db.execute("INSERT INTO local_share VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(share_key,start) DO UPDATE SET "
                               "title=excluded.title,duration=excluded.duration,transcript=excluded.transcript,"
                               "bookmarked=excluded.bookmarked,sentences=excluded.sentences,opus=excluded.opus,updated=excluded.updated",
                               (key, start, title, duration, transcript, int(bool(meta.get("bookmarked"))),
                                json.dumps(sentences, ensure_ascii=False) if sentences else None, opus, time.time()))
        except (ValueError, KeyError, AttributeError, TypeError, OverflowError):
            self.json_response(400, {"error": "Kunde inte läsa det lokala ljudet eller texten."})
            return
        except (OSError, sqlite3.Error, subprocess.SubprocessError):
            logging.exception("Lokal delning misslyckades")
            self.json_response(502, {"error": "Servern kunde inte spara det lokala jobbet."})
            return
        self.json_response(200, {})

    def send_tab_audio(self, query):
        try:
            job_id = int(query.get("job", [""])[0])
            block = int(query.get("block", [""])[0])
            with sqlite3.connect(DATABASE) as db:
                wav, audio_start = tab_wav(db, job_id, block, query.get("window") == ["1"])
        except (ValueError, UnusableBlock, OSError, subprocess.SubprocessError):
            self.json_response(404, {"error": "Det sparade ljudet kunde inte hämtas."})
            return
        self.send_body(200, "audio/wav", wav, audio_start=audio_start)

    def handle_shared_tab(self, action, query):
        if action == "start":
            title = query.get("title", [""])[0].strip()[:100] or "Ljud från webbläsare"
            with lock, sqlite3.connect(DATABASE) as db:
                if len(active_jobs) >= MAX_ACTIVE_JOBS:
                    self.json_response(409, {"error": "Tre källor kör redan."})
                    return
                token = secrets.token_urlsafe(24)
                created = time.time()
                job_id = new_tab_job(db, title, 0, created)
                db.commit()
                shared_tabs[token] = {"title": title, "created": created, "job": job_id,
                                      "parts": {0: job_id}, "last": -1, "seen": time.monotonic()}
                active_jobs[job_id] = ActiveJob(TAB_CHANNEL, status="Ljud från webbläsare delas med redaktionen.", is_live=True)
            self.json_response(201, {"job": job_id, "token": token})
            return

        token = self.headers.get("X-Livetext-Tab", "")
        with lock:
            tab = shared_tabs.get(token)
            if tab is None:
                self.json_response(409, {"error": "Det delade flikjobbet har avslutats."})
                return
            if action == "stop":
                with sqlite3.connect(DATABASE) as db:
                    end_shared_tab(db, token, "Flikdelningen avslutades.")
                self.json_response(200, {})
                return
            tab["seen"] = time.monotonic()

        try:
            number = int(query.get("number", [""])[0])
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= number < 100000:
                raise ValueError
            part, within = divmod(number, TAB_PART_BLOCKS)
            start = within * BLOCK_SECONDS
            if action == "audio":
                if length != TAB_RATE * BLOCK_SECONDS * 2:
                    raise ValueError
                pcm = self.rfile.read(length)
                if len(pcm) != length:
                    raise ValueError
                with lock:
                    if number > tab["last"] + 1:
                        raise ValueError
                    duplicate_job = tab["parts"].get(part) if number <= tab["last"] else None
                if duplicate_job is not None:
                    self.json_response(200, {"job": duplicate_job, "part": part})
                    return
                opus = tab_opus(pcm)
            elif action == "text":
                if not 0 <= length <= 32000:
                    raise ValueError
                transcript = self.rfile.read(length).decode("utf-8")
                sentences = None
                if self.headers.get("Content-Type") == "application/json":
                    data = json.loads(transcript)
                    transcript = data["text"]
                    if not isinstance(transcript, str) or not isinstance(data["sentences"], list):
                        raise ValueError
                    sentences = []
                    for item in data["sentences"]:
                        offset, end = item["offset"], item["end"]
                        if offset is not None or end is not None:
                            offset, end = float(offset), float(end)
                            if not 0 <= offset < end <= BLOCK_SECONDS:
                                raise ValueError
                        if not isinstance(item["text"], str):
                            raise ValueError
                        sentences.append({"text": item["text"], "offset": offset, "end": end,
                                          "paragraph": bool(item.get("paragraph"))})
            else:
                self.send_error(404)
                return
        except (ValueError, KeyError, TypeError, OverflowError):
            self.json_response(400, {"error": "Ogiltigt ljudblock från webbläsaren."})
            return
        except (OSError, subprocess.SubprocessError):
            self.json_response(502, {"error": "Kunde inte spara webbläsarljudet som Opus."})
            return

        with lock, sqlite3.connect(DATABASE) as db:
            if shared_tabs.get(token) is not tab:
                self.json_response(409, {"error": "Det delade flikjobbet har avslutats."})
                return
            job_id = tab["parts"].get(part)
            if action == "audio" and number == tab["last"] + 1:
                captured = tab["created"] + number * BLOCK_SECONDS
                previous = tab["job"]
                if job_id is None:
                    job_id = new_tab_job(db, tab["title"], part, captured)
                    db.execute("UPDATE jobs SET ended = ?, status = ? WHERE id = ?",
                               (captured, "Fortsätter i nästa del.", previous))
                db.execute("INSERT INTO tab_audio VALUES (?, ?, ?, ?)", (job_id, start, captured, opus))
                db.execute("INSERT INTO job_blocks (job_id, start, duration) VALUES (?, ?, ?)",
                           (job_id, start, BLOCK_SECONDS))
                db.execute("UPDATE jobs SET updated = ? WHERE id = ?", (time.time(), job_id))
                db.commit()
                if previous != job_id:
                    active_jobs[job_id] = active_jobs.pop(previous)
                    tab["job"] = tab["parts"][part] = job_id
                tab["last"] = number
            elif action == "text":
                row = db.execute("SELECT transcript FROM job_blocks WHERE job_id = ? AND start = ?",
                                 (job_id, start)).fetchone()
                if row is None:
                    self.json_response(404, {"error": "Ljudblocket är inte tillgängligt."})
                    return
                if row[0] is None:
                    db.execute("UPDATE job_blocks SET transcript = ?, sentences = ? WHERE job_id = ? AND start = ?",
                               (transcript, json.dumps(sentences, ensure_ascii=False) if sentences else None, job_id, start))
            elif job_id is None:
                self.json_response(409, {"error": "Ljudblock från webbläsaren kom i fel ordning."})
                return
        self.json_response(200, {"job": job_id, "part": part})

    def send_live_clip(self, query, svt):
        try:
            job_id = int(query.get("job", [""])[0])
            block = int(query.get("block", [""])[0])
            window = query.get("window") == ["1"]
            if job_id <= 0 or block < 0 or (svt and not window):
                raise ValueError
            if not window:
                start = float(query.get("start", [""])[0])
                end = float(query.get("end", [""])[0])
                if not (block - 30 <= start < end <= block + 60 and end - start >= 0.5):
                    raise ValueError
        except ValueError:
            self.json_response(400, {"error": "Ogiltiga klipptider."})
            return
        with sqlite3.connect(DATABASE) as db:
            row = db.execute(
                "SELECT jobs.channel, jobs.episode_url, jobs.svt_audio_format, job_blocks.audio_start, job_blocks.duration, jobs.svt_recording "
                "FROM jobs JOIN job_blocks ON job_blocks.job_id = jobs.id "
                "WHERE jobs.id = ? AND job_blocks.start = ? "
                "AND (jobs.ended IS NULL OR jobs.ended >= ?)",
                (job_id, block, time.time() - RETENTION),
            ).fetchone()
        if row is None or row[0] not in CHANNELS or row[0] == "testkanal" or svt != (row[0] == SVT_TEST):
            self.json_response(404, {"error": "Ljudblocket finns inte längre."})
            return
        try:
            audio_start = None
            if svt:
                _, episode_url, format_id, block_time, block_duration, recording = row
                if not recording and (block_time is None or not format_id or not episode_url):
                    raise UnusableBlock("Blocket saknar tidsstämpel från SVT:s liveström.")
                try:
                    if recording:
                        wav, audio_start = svt_recording_clip(episode_url, block, block_duration)
                    else:
                        track = svt_hls_audio(svt_info(episode_url), format_id)
                        if not track:
                            raise ValueError("Ljudspåret saknas")
                        parts = timed_segments(media_playlist(track["url"]))
                        audio_start, audio_end = clip_window(parts, block_time, block_duration)
                        wav = clip_wav(parts, audio_start, audio_end - audio_start)
                except Exception as error:
                    logging.warning("Kunde inte hämta SVT-klipp: %s", type(error).__name__)
                    message = "Kunde inte hämta ljudet från SVT-avsnittet." if recording else "Ljudet går inte längre att hämta ur SVT:s spolbuffert."
                    raise UnusableBlock(message) from error
            elif window:
                wav, audio_start = sr_clip(row[0], block, BLOCK_SECONDS, window_block=block)
            else:
                wav = sr_clip(row[0], start, end - start)
        except UnusableBlock as error:
            self.json_response(409, {"error": str(error)})
            return
        self.send_body(200, "audio/wav", wav, audio_start=audio_start)

    def save_bookmark(self, query):
        try:
            job_id = int(query.get("job", [""])[0])
            start = int(query.get("start", [""])[0])
            marked = query.get("marked", [""])[0]
            sentence = int(query["sentence"][0]) if "sentence" in query else None
            if sentence is not None and sentence < 0:
                raise ValueError
            if job_id <= 0 or start < 0 or marked not in ("0", "1"):
                raise ValueError
        except ValueError:
            self.json_response(400, {"error": "Ogiltigt bokmärke."})
            return
        if sentence is not None:
            self.save_sentence_bookmark(job_id, start, sentence, marked == "1")
            return
        with sqlite3.connect(DATABASE) as db:
            changed = db.execute(
                "UPDATE job_blocks SET bookmarked = ? WHERE job_id = ? AND start = ? "
                "AND EXISTS (SELECT 1 FROM jobs WHERE id = ? AND (ended IS NULL OR ended >= ?))",
                (int(marked), job_id, start, job_id, time.time() - RETENTION),
            ).rowcount
        if not changed:
            self.json_response(404, {"error": "Blocket finns inte längre."})
            return
        self.json_response(200, {"bookmarked": marked == "1"})


    def save_sentence_bookmark(self, job_id, start, index, marked):
        with sqlite3.connect(DATABASE) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT sentences FROM job_blocks JOIN jobs ON jobs.id = job_blocks.job_id "
                "WHERE job_id = ? AND start = ? AND (ended IS NULL OR ended >= ?)",
                (job_id, start, time.time() - RETENTION),
            ).fetchone()
            sentences = json.loads(row[0]) if row and row[0] else []
            if index >= len(sentences):
                self.json_response(404, {"error": "Meningen finns inte längre."})
                return
            sentences[index]["bookmarked"] = marked
            db.execute("UPDATE job_blocks SET sentences = ? WHERE job_id = ? AND start = ?",
                       (json.dumps(sentences, ensure_ascii=False), job_id, start))
        self.json_response(200, {"bookmarked": marked})


def init_database(db):
    db.execute("BEGIN IMMEDIATE")
    db.execute(
        "CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, "
        "title TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, ended REAL, "
        "status TEXT NOT NULL, episode_url TEXT)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS job_blocks (job_id INTEGER NOT NULL, start INTEGER NOT NULL, "
        "transcript TEXT, elapsed REAL, duration REAL NOT NULL, delay REAL, "
        "music_filtered INTEGER NOT NULL DEFAULT 0, bookmarked INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY (job_id, start))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS tab_audio (job_id INTEGER NOT NULL, start INTEGER NOT NULL, "
        "captured REAL NOT NULL, opus BLOB NOT NULL, PRIMARY KEY (job_id, start))"
    )
    db.execute("CREATE INDEX IF NOT EXISTS tab_audio_captured ON tab_audio(captured)")
    block_columns = {row[1] for row in db.execute("PRAGMA table_info(job_blocks)")}
    if "sentences" not in block_columns:
        db.execute("ALTER TABLE job_blocks ADD COLUMN sentences TEXT")
    if "saved_at" not in block_columns:
        db.execute("ALTER TABLE job_blocks ADD COLUMN saved_at REAL")
        db.execute("UPDATE job_blocks SET saved_at = (SELECT updated FROM jobs WHERE id = job_blocks.job_id)")
    if "audio_start" not in block_columns:
        db.execute("ALTER TABLE job_blocks ADD COLUMN audio_start REAL")
    job_columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
    if "svt_recording" not in job_columns:
        db.execute("ALTER TABLE jobs ADD COLUMN svt_recording INTEGER NOT NULL DEFAULT 0")
    if "svt_audio_format" not in job_columns:
        db.execute("ALTER TABLE jobs ADD COLUMN svt_audio_format TEXT")
    if "bookmarked" not in block_columns:
        db.execute("ALTER TABLE job_blocks ADD COLUMN bookmarked INTEGER NOT NULL DEFAULT 0")
    if "youtube_live" not in job_columns:
        db.execute("ALTER TABLE jobs ADD COLUMN youtube_live INTEGER")
    if "share_key" not in job_columns:
        db.execute("ALTER TABLE jobs ADD COLUMN share_key TEXT")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS jobs_share_key ON jobs(share_key)")
    db.execute("CREATE TABLE IF NOT EXISTS local_share (share_key TEXT NOT NULL, start INTEGER NOT NULL, "
               "title TEXT NOT NULL, duration REAL NOT NULL, transcript TEXT NOT NULL, bookmarked INTEGER NOT NULL, "
               "sentences TEXT, opus BLOB NOT NULL, updated REAL NOT NULL, PRIMARY KEY (share_key,start))")
    db.execute("UPDATE jobs SET ended = updated, status = 'Avbruten vid omstart' WHERE ended IS NULL")
    columns = {row[1] for row in db.execute("PRAGMA table_info(blocks)")}
    if columns:
        channel_column = "channel" if "channel" in columns else "'p1'"
        music_column = "music_filtered" if "music_filtered" in columns else "0"
        cutoff = time.time() - RETENTION
        # Older versions did not record starting and stopping jobs.
        for channel, first, last in db.execute(
            f"SELECT {channel_column}, MIN(start), MAX(start) FROM blocks "
            f"WHERE start >= ? GROUP BY {channel_column}", (cutoff,),
        ).fetchall():
            title = CHANNEL_LABELS.get(channel, channel) + " · tidigare historik"
            job_id = db.execute(
                "INSERT INTO jobs (channel, title, created, updated, ended, status) "
                "VALUES (?, ?, ?, ?, ?, 'Tidigare historik')",
                (channel, title, first, last, last),
            ).lastrowid
            db.execute(
                "INSERT INTO job_blocks (job_id, start, transcript, elapsed, duration, delay, music_filtered) "
                f"SELECT ?, start, transcript, elapsed, 30, delay, {music_column} FROM blocks "
                f"WHERE {channel_column} = ? AND start >= ?", (job_id, channel, cutoff),
            )
        db.execute("DROP TABLE blocks")
    prune(db)


def main():
    if HOST not in ("127.0.0.1", "localhost") and not PASSWORD:
        raise SystemExit("Ange LIVETEXT_PASSWORD för att lyssna utanför localhost")
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DATABASE) as db:
        init_database(db)
    threading.Thread(target=maintain_database, daemon=True).start()
    logging.basicConfig(level=logging.INFO)
    print(f"Livetext: http://{HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
