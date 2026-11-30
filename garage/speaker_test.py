"""Test speaker paragraphs on recent P1 audio, without touching the live app."""
import argparse
import logging
import math
import os
import time
from datetime import datetime, timezone

import numpy as np

from app import (BLOCK_SECONDS, MODEL, SAMPLE_RATE, SOURCES, WhisperModel,
                 playlist, read_block, timed_segments)


def recent_blocks(count):
    for source in SOURCES:
        try:
            manifest = playlist(source)
            if manifest.is_variant:
                variant = max(manifest.playlists, key=lambda item: item.stream_info.bandwidth)
                manifest = playlist(variant.absolute_uri)
            parts = timed_segments(manifest)
            if not parts:
                raise ValueError("Spellistan saknar tidskoder")
            end = math.floor(parts[-1][1] / BLOCK_SECONDS) * BLOCK_SECONDS
            start = end - count * BLOCK_SECONDS
            if start < parts[0][0]:
                raise ValueError("Spellistan innehåller för lite historik")
            blocks = [read_block(parts, at) for at in range(start, end, BLOCK_SECONDS)]
            length = SAMPLE_RATE * BLOCK_SECONDS
            # Keep offsets on the source timeline if FFmpeg returned slightly short audio.
            return start, [np.pad(block[:length], (0, max(0, length - len(block)))) for block in blocks]
        except Exception as error:
            logging.warning("Kunde inte hämta testljudet från %s: %s", source, error)
    raise SystemExit("Kunde inte läsa sammanhängande P1-ljud. Prova --blocks 1.")


def speaker_paragraphs(words, turns):
    """Match words to overlapping turns and open a new paragraph at each change."""
    paragraphs = []
    previous = None
    for start, end, text in words:
        match = None
        best_overlap = 0.0
        for index, (left, right, speaker) in enumerate(turns):
            overlap = min(end, right) - max(start, left)
            if overlap > best_overlap:
                match = (speaker, index)
                best_overlap = overlap
        if match is None:
            match = (None, None)
        # Merge adjacent intervals for the same known voice, but preserve a
        # change when a turn is separated from it by another speaker.
        if not paragraphs or match[0] != previous[0] or (
            match[1] is not None and previous[1] is not None and
            any(turn[2] != match[0] for turn in turns[previous[1] + 1:match[1]])
        ):
            paragraphs.append((start, match[0], [text]))
        else:
            paragraphs[-1][2].append(text)
        previous = match
    return paragraphs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blocks", type=int, choices=range(1, 21), default=4,
                        metavar="1–20", help="Antal 30-sekundersblock (standard: 4).")
    options = parser.parse_args()
    token = os.environ.get("HF_TOKEN")
    if not token:
        parser.error("Sätt HF_TOKEN enligt installationsguiden för Community-1.")

    os.environ["PYANNOTE_METRICS_ENABLED"] = "0"
    import torch
    from pyannote.audio import Pipeline

    print("Laddar lokala modeller …", flush=True)
    diarizer = Pipeline.from_pretrained(
        "pyannote/speaker-diarization-community-1", token=token
    )
    if diarizer is None:
        raise SystemExit("Kontrollera modellåtkomst och HF_TOKEN.")
    diarizer.to(torch.device("cpu"))
    whisper = WhisperModel(MODEL, device="cpu", compute_type="int8")
    print("Hämtar P1-ljud till minnet …", flush=True)
    source_start, blocks = recent_blocks(options.blocks)

    began = time.monotonic()
    waveform = torch.from_numpy(np.concatenate(blocks)).unsqueeze(0)
    result = diarizer({"waveform": waveform, "sample_rate": SAMPLE_RATE})
    turns = [(turn.start, turn.end, speaker)
             for turn, _, speaker in result.exclusive_speaker_diarization.itertracks(yield_label=True)]
    diarization_seconds = time.monotonic() - began
    labels = {}
    for _, _, speaker in turns:
        if speaker not in labels:
            labels[speaker] = len(labels) + 1

    for index, samples in enumerate(blocks):
        started = time.monotonic()
        offset = index * BLOCK_SECONDS
        segments, _ = whisper.transcribe(
            samples, language="sv", beam_size=1, vad_filter=True,
            condition_on_previous_text=False, word_timestamps=True,
        )
        words = [(offset + word.start, offset + word.end, word.word)
                 for segment in segments for word in (segment.words or [])]
        elapsed = time.monotonic() - started
        stamp = datetime.fromtimestamp(source_start + offset, timezone.utc).isoformat()
        print(f"\nBlock {index + 1} · {stamp} · KB-Whisper {elapsed:.1f} s", flush=True)
        for start, speaker, text in speaker_paragraphs(words, turns):
            label = f"Talare {labels[speaker]}" if speaker is not None else "Okänd talare"
            print(f"\n[{start - offset:05.1f}s] {label}\n{''.join(text).strip()}", flush=True)
        if not words:
            print("Inget tal identifierades.", flush=True)

    print(f"\nTalaranalys: {diarization_seconds:.1f} s för {len(blocks) * BLOCK_SECONDS} s P1-ljud.")
    print("Etiketterna gäller hela testet. De börjar om nästa gång du kör kommandot.")


if __name__ == "__main__":
    main()
