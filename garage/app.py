"""Livetext SR prototype. SR audio is decoded and transcribed in memory."""
import base64
import hmac
import itertools
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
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
    "p4-stockholm": (
        "https://ljud1-cdn.sr.se/lc/p4sth.m3u8",
        "https://sverigesradio.se/topsy/direkt/srapi/701.hls",
    ),
    "p4-goteborg": (
        "https://ljud1-cdn.sr.se/lc/p4gbg.m3u8",
        "https://sverigesradio.se/topsy/direkt/srapi/212.hls",
    ),
    "ekot-direkt": (
        "https://ljud1-cdn.sr.se/lc/ekotdirekt.m3u8",
        "https://sverigesradio.se/topsy/direkt/srapi/4540.hls",
    ),
}
TEST_CHANNEL = "testkanal"
SVT_TEST = "svt-test"
CHANNELS[TEST_CHANNEL] = CHANNELS["p3"]
CHANNELS[SVT_TEST] = ()
CHANNEL_LABELS = {SVT_TEST: "SVT Play (test)", TEST_CHANNEL: "Testkanal", "ekot-direkt": "Ekot sänder direkt", "p4-stockholm": "P4 Stockholm", "p4-goteborg": "P4 Göteborg"}
MODEL = os.environ.get("LIVETEXT_MODEL", "KBLab/kb-whisper-base")
DATABASE = Path(os.environ.get("LIVETEXT_DB", "data/livetext.sqlite3"))
PASSWORD = os.environ.get("LIVETEXT_PASSWORD", "")
HOST = os.environ.get("LIVETEXT_HOST", "127.0.0.1")
PORT = int(os.environ.get("LIVETEXT_PORT", "8765"))
BLOCK_SECONDS = 30
DRAFT_SECONDS = 5
SAMPLE_RATE = 16000
RETENTION = 48 * 3600
PAGE = Path(__file__).with_name("index.html")
lock = threading.Lock()
stop = threading.Event()
worker = None
active_channel = None
status = "Stoppad"
draft = None
episode_blocks = []
episode_run = 0
episode_url = None


class UnusableBlock(Exception):
    pass


def set_status(message):
    global status
    with lock:
        status = message


def set_draft(value):
    global draft
    with lock:
        draft = value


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


def read_block(parts, start, duration=BLOCK_SECONDS):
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
         "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "pipe:1"],
        input=audio, capture_output=True, check=True, timeout=20,
    )
    samples = np.frombuffer(result.stdout, dtype="<f4")
    if samples.size < SAMPLE_RATE * (duration - (1 if duration == BLOCK_SECONDS else 0.25)):
        raise UnusableBlock("Det avkodade ljudblocket är för kort")
    return samples


def prune(db):
    db.execute("DELETE FROM blocks WHERE start < ?", (time.time() - RETENTION,))


def maintain_database():
    while True:
        with sqlite3.connect(DATABASE) as db:
            prune(db)
        time.sleep(60)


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


def recognize(model, samples):
    segments, _ = model.transcribe(
        samples, language="sv", beam_size=1, vad_filter=True,
        condition_on_previous_text=False,
    )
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


def svt_media(url):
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
    if info.get("has_drm") or info.get("is_live"):
        raise ValueError("Välj ett inspelat avsnitt som går att spela på SVT Play.")
    media_url = info.get("url") or ""
    if urlsplit(media_url).scheme != "https":
        raise ValueError("SVT gav ingen spelbar ljudadress.")
    duration = info.get("duration") or 0
    if not math.isfinite(duration) or duration < 1:
        raise ValueError("Kunde inte läsa avsnittets längd från SVT.")
    return media_url, duration


def svt_sample_offsets(duration):
    latest = max(0, math.floor(duration) - BLOCK_SECONDS)
    middle = max(0, (math.floor(duration) - BLOCK_SECONDS) // 2)
    if duration < 2 * BLOCK_SECONDS:
        return [0]
    if duration < 3 * BLOCK_SECONDS:
        return sorted({0, latest})
    return [0, middle, latest]


def svt_decode_command(media_url, start=None):
    command = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-protocol_whitelist", "https,tls,tcp,crypto", "-rw_timeout", "15000000",
    ]
    if start is not None:
        command.extend(["-ss", str(start)])
    command.extend(["-i", media_url, "-map", "0:a:0"])
    if start is not None:
        command.extend(["-t", str(BLOCK_SECONDS)])
    return command + ["-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "pipe:1"]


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


def stream_svt_blocks(media_url):
    with subprocess.Popen(svt_decode_command(media_url), stdout=subprocess.PIPE) as process:
        try:
            start = 0
            block_bytes = BLOCK_SECONDS * SAMPLE_RATE * 4
            while not stop.is_set():
                data = process.stdout.read(block_bytes)
                if not data:
                    code = process.wait(timeout=20)
                    if code:
                        raise subprocess.CalledProcessError(code, process.args)
                    break
                yield start, np.frombuffer(data, dtype="<f4")
                start += BLOCK_SECONDS
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def transcribe_svt(url, full_program=False):
    try:
        set_status("Läser avsnittet på SVT Play …")
        media_url, duration = svt_media(url)
        if stop.is_set():
            set_status("Stoppad")
            return
        set_status("Laddar KB-Whisper för SVT …")
        model = WhisperModel(MODEL, device="cpu", compute_type="int8")
        offsets = svt_sample_offsets(duration)
        if full_program:
            audio_blocks = stream_svt_blocks(media_url)
        else:
            audio_blocks = ((start, read_svt_sample(media_url, start)) for start in offsets)
        decoded_until = 0
        with closing(audio_blocks):
            for index in itertools.count(1):
                if stop.is_set():
                    break
                if full_program:
                    set_status(f"Bearbetar hela programmet · block {index} …")
                else:
                    if index > len(offsets):
                        break
                    set_status(f"Bearbetar SVT-prov {index} av {len(offsets)} …")
                began = time.monotonic()
                block = next(audio_blocks, None)
                if block is None or stop.is_set():
                    break
                start, samples = block
                text = recognize(model, samples)
                seconds = len(samples) / SAMPLE_RATE
                with lock:
                    if stop.is_set():
                        break
                    episode_blocks.append({
                        "start": start, "transcript": text,
                        "elapsed": round(time.monotonic() - began, 1),
                        "duration": round(seconds, 2),
                    })
                decoded_until = start + seconds
        if stop.is_set():
            set_status("Stoppad")
        elif not episode_blocks:
            set_status("SVT gav inget avkodat ljud.")
        elif full_program and decoded_until < duration - 2:
            set_status(f"Ljudströmmen tog slut vid {decoded_until:.1f} av {duration:.1f} s. Delresultatet visas.")
        elif full_program:
            set_status(f"Programmet är klart. {len(episode_blocks)} block bearbetade.")
        else:
            set_status(f"SVT-test klart. {len(episode_blocks)} prov bearbetade.")
    except ImportError:
        set_status("Installera requirements-svt.txt och försök igen.")
    except ValueError as error:
        logging.warning("SVT-testet: %s", error)
        set_status(str(error))
    except subprocess.CalledProcessError as error:
        logging.error("FFmpeg kunde inte avkoda SVT:s ljud (kod %s).", error.returncode)
        set_status("Kunde inte avkoda ljudspåret från SVT.")
    except Exception as error:
        logging.error("SVT-testet misslyckades: %s", error)
        set_status("SVT-testet misslyckades. Se serverloggen för detaljer.")


def transcribe(channel, svt_url=None, full_program=False):
    if channel == SVT_TEST:
        transcribe_svt(svt_url, full_program)
        return
    sources = CHANNELS[channel]
    label = CHANNEL_LABELS.get(channel, channel.upper())
    music_filter = None
    if channel == TEST_CHANNEL:
        try:
            from music_filter import MusicFilter

            set_status("Laddar Testkanalens musikfilter …")
            music_filter = MusicFilter()
        except ImportError:
            logging.exception("Musikfiltrets beroenden saknas")
            set_status("Installera requirements-test.txt för att starta Testkanalen.")
            return
        except Exception:
            logging.exception("Musikfiltret kunde inte laddas")
            set_status("Testkanalens musikfilter kunde inte laddas. Se serverloggen.")
            return
    try:
        set_status("Laddar KB-Whisper …")
        model = WhisperModel(MODEL, device="cpu", compute_type="int8")
    except Exception:
        logging.exception("Kunde inte ladda KB-Whisper")
        set_status("KB-Whisper kunde inte laddas. Se serverloggen.")
        return
    source_index = 0
    media_url = sources[source_index]
    start = None
    draft_start = None
    draft_next = 0
    draft_text = []
    first_draft_at = None
    draft_cost = 2.0
    while not stop.is_set():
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
            edge = parts[-1][1]
            latest = int(edge // BLOCK_SECONDS) * BLOCK_SECONDS - BLOCK_SECONDS
            earliest = math.ceil(parts[0][0] / BLOCK_SECONDS) * BLOCK_SECONDS
            if latest < earliest:
                set_status("Väntar på ett helt ljudblock från SR …")
                stop.wait(2)
                continue
            if start is None or start < earliest:
                start = latest
            if draft_start != start:
                draft_start = start
                draft_next = start
                draft_text = []
                first_draft_at = None
                if music_filter is not None:
                    set_draft(None)

            if start > latest:
                # A ready final block always takes priority. Leave time for
                # the next manifest refresh and the estimated cost of a draft.
                if (music_filter is not None and draft_next + DRAFT_SECONDS <= edge
                        and edge + draft_cost + 2 < start + BLOCK_SECONDS):
                    began_draft = time.monotonic()
                    try:
                        samples = read_block(parts, draft_next, DRAFT_SECONDS)
                        if not music_filter.is_music_only(samples):
                            text = recognize(model, samples)
                            if text and not stop.is_set():
                                draft_text.append(text)
                                if first_draft_at is None:
                                    first_draft_at = time.monotonic()
                                set_draft({"start": start, "text": " ".join(draft_text)})
                    except Exception:
                        logging.warning("Kunde inte skapa preliminär text", exc_info=True)
                    draft_next += DRAFT_SECONDS
                    draft_cost = max(1.0, time.monotonic() - began_draft)
                stop.wait(1 if music_filter is not None else 2)
                continue

            with sqlite3.connect(DATABASE) as db:
                exists = db.execute("SELECT 1 FROM blocks WHERE channel = ? AND start = ?", (channel, start)).fetchone()
            if not exists:
                began = time.monotonic()
                set_status(f"Transkriberar {label} …")
                samples = read_block(parts, start)
                music_filtered = music_filter is not None and music_filter.is_music_only(samples)
                transcript = ""
                if not music_filtered:
                    transcript = recognize(model, samples)
                if stop.is_set():
                    break
                elapsed = round(time.monotonic() - began, 1)
                delay = round(max(0, time.time() - start - BLOCK_SECONDS), 1)
                with sqlite3.connect(DATABASE) as db:
                    db.execute(
                        "INSERT OR IGNORE INTO blocks "
                        "(channel, start, transcript, elapsed, delay, music_filtered) VALUES (?, ?, ?, ?, ?, ?)",
                        (channel, start, transcript, elapsed, delay, int(music_filtered)),
                    )
                set_status(f"{label} pågår. Senaste blocket tog {elapsed:g} s, eftersläpning {delay:g} s.")
            if first_draft_at is not None:
                logging.info("Testkanalens första utkast var %.1f s före slutblocket",
                             time.monotonic() - first_draft_at)
            if music_filter is not None:
                set_draft(None)
            start += BLOCK_SECONDS
        except UnusableBlock as error:
            if music_filter is not None:
                set_draft(None)
            logging.warning("%s", error)
            set_status(str(error))
            if start is not None:
                start += BLOCK_SECONDS
            stop.wait(2)
        except Exception:
            logging.exception("%s-blocket kunde inte behandlas", label)
            set_status("Tillfälligt fel. Försöker igen …")
            source_index = (source_index + 1) % len(sources)
            media_url = sources[source_index]
            stop.wait(5)
    if music_filter is not None:
        set_draft(None)
    set_status("Stoppad")


class Handler(BaseHTTPRequestHandler):
    def send_body(self, code, content_type, body):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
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

    def do_GET(self):
        if not self.authorized():
            return
        request = urlsplit(self.path)
        if request.path == "/":
            self.send_body(200, "text/html; charset=utf-8", PAGE.read_bytes())
        elif request.path == "/state":
            channel = parse_qs(request.query).get("channel", ["p1"])[0]
            if channel not in CHANNELS:
                self.send_error(400)
                return
            with sqlite3.connect(DATABASE) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute(
                    "SELECT * FROM blocks WHERE channel = ? AND start >= ? ORDER BY start",
                    (channel, time.time() - RETENTION),
                ).fetchall()
            with lock:
                active = worker is not None and worker.is_alive()
                snapshot = {
                    "active": active,
                    "stopping": stop.is_set(),
                    "active_channel": active_channel if active else None,
                    "status": status,
                    "sources": CHANNELS[channel],
                    "episode_url": episode_url if channel == SVT_TEST else None,
                    "episode_run": episode_run if channel == SVT_TEST else None,
                    "draft": draft if active and channel == TEST_CHANNEL and not stop.is_set() else None,
                    "blocks": list(episode_blocks) if channel == SVT_TEST else [dict(row) for row in rows],
                }
            self.send_body(200, "application/json", json.dumps(snapshot).encode())
        else:
            self.send_error(404)

    def do_POST(self):
        global worker, status, active_channel, episode_run, episode_url
        if not self.authorized():
            return
        # Require an app-specific header so another origin cannot post a form.
        if self.headers.get("X-Livetext") != "1":
            self.send_error(403)
            return
        request = urlsplit(self.path)
        if request.path not in ("/start", "/stop"):
            self.send_error(404)
            return
        query = parse_qs(request.query)
        channel = query.get("channel", ["p1"])[0]
        if request.path == "/start" and channel not in CHANNELS:
            self.send_error(400)
            return
        svt_url = None
        if request.path == "/start" and channel == SVT_TEST:
            svt_url = normalize_svt_url(query.get("url", [""])[0])
            if not svt_url:
                self.send_body(400, "application/json", json.dumps({
                    "error": "Klistra in en HTTPS-länk till ett avsnitt på SVT Play."
                }).encode())
                return
        response = 200
        with lock:
            active = worker is not None and worker.is_alive()
            if request.path == "/start" and active and active_channel != channel:
                response = 409
            elif request.path == "/start" and not active:
                stop.clear()
                active_channel = channel
                if channel == SVT_TEST:
                    episode_url = svt_url
                    episode_blocks.clear()
                    episode_run += 1
                status = f"Startar {CHANNEL_LABELS.get(channel, channel.upper())} …"
                worker = threading.Thread(target=transcribe, args=(channel, svt_url, query.get("mode") == ["full"]), daemon=True)
                worker.start()
            elif request.path == "/stop" and active:
                stop.set()
                status = f"Stoppar {CHANNEL_LABELS.get(active_channel, active_channel.upper())} …"
        self.send_body(response, "application/json", b"{}")


def init_database(db):
    db.execute("BEGIN IMMEDIATE")
    columns = {row[1] for row in db.execute("PRAGMA table_info(blocks)")}
    legacy = bool(columns) and "channel" not in columns
    if legacy:
        db.execute("ALTER TABLE blocks RENAME TO blocks_p1")
    db.execute("CREATE TABLE IF NOT EXISTS blocks ("
               "channel TEXT NOT NULL, start INTEGER NOT NULL, transcript TEXT, "
               "elapsed REAL, delay REAL, PRIMARY KEY (channel, start))")
    if "music_filtered" not in columns:
        db.execute("ALTER TABLE blocks ADD COLUMN music_filtered INTEGER NOT NULL DEFAULT 0")
    if legacy:
        db.execute("INSERT INTO blocks (channel, start, transcript, elapsed, delay) "
                   "SELECT 'p1', start, transcript, elapsed, delay FROM blocks_p1")
        db.execute("DROP TABLE blocks_p1")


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

