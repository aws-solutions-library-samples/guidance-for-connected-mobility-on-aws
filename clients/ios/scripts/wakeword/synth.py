#!/usr/bin/env python3
"""Synthesize the "Hey Meridian" keyword corpus with Amazon Polly.

Every utterance is Polly speech (no recorded or third-party audio). Output per
utterance: a 16 kHz mono 16-bit WAV and, for engines that support them, Polly
word speech marks. A manifest (`utterances.jsonl`) lists every utterance with
its split, voice, engine, rate, category, text and word times.

Split rule: voices listed under `voices.test` in corpus.json are never used for
training (`make_windows.py` reads only `split == "train"` rows for training).

Usage:
  python synth.py --corpus corpus.json --out ../../build/wakeword-corpus --split train
  python synth.py --corpus corpus.json --out ../../build/wakeword-corpus --split test
  python synth.py ... --dry-run      # print counts, call nothing

Needs AWS credentials allowed to call polly:SynthesizeSpeech (read-only API; it
creates no resources). Results are cached by (voice, engine, ssml) hash, so a
re-run only synthesizes what is missing.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import time
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

SAMPLE_RATE = 16000
MAX_ATTEMPTS = 6


def escape_ssml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_items(corpus: dict, split: str, seed: int) -> list[dict]:
    """Every utterance to synthesize for one split, deterministic for a seed."""
    rng = random.Random(f"{seed}:{split}")
    voices = corpus["voices"][split]
    rates = corpus["rates"][split]
    wake_texts = list(corpus["wake_alone"])
    for prefix in corpus["wake_utterance_prefixes"]:
        for cont in corpus["continuations"][split]:
            wake_texts.append(prefix + cont)
    near = []
    for cat, texts in corpus["near_miss"].items():
        near += [(cat, t) for t in texts]
    tmpl = corpus["conversation_templates"]
    combos = [f"{s} {v} {o}." for s in tmpl["subjects"] for v in tmpl["verbs"] for o in tmpl["objects"]]
    trng = random.Random(f"{seed}:templates")
    trng.shuffle(combos)
    # Disjoint template sentences per split.
    templated = combos[:120] if split == "train" else combos[120:220]
    conversation = list(corpus["conversation"][split]) + templated

    items = []
    for voice, engine in voices:
        if split == "train":
            wake_pick = rng.sample(wake_texts, k=min(14, len(wake_texts)))
            conv_pick = rng.sample(conversation, k=min(30, len(conversation)))
        else:
            wake_pick = wake_texts
            conv_pick = conversation
        for text in wake_pick:
            for rate in rates:
                items.append({"category": "wake", "text": text, "voice": voice, "engine": engine, "rate": rate})
        for cat, text in near:
            items.append({"category": cat, "text": text, "voice": voice, "engine": engine, "rate": "100%"})
        for text in conv_pick:
            items.append({"category": "conversation", "text": text, "voice": voice, "engine": engine, "rate": "100%"})
    for it in items:
        it["split"] = split
        it["ssml"] = f'<speak><prosody rate="{it["rate"]}">{escape_ssml(it["text"])}</prosody></speak>'
        key = f'{it["voice"]}|{it["engine"]}|{it["ssml"]}'
        it["id"] = hashlib.sha256(key.encode()).hexdigest()[:16]
    return items


def synth_one(polly, it: dict, audio_dir: Path) -> dict:
    wav_path = audio_dir / f'{it["id"]}.wav'
    marks_path = audio_dir / f'{it["id"]}.marks.json'
    if not wav_path.exists():
        resp = call(lambda: polly.synthesize_speech(
            Engine=it["engine"], VoiceId=it["voice"], OutputFormat="pcm", SampleRate=str(SAMPLE_RATE),
            TextType="ssml", Text=it["ssml"]))
        pcm = resp["AudioStream"].read()
        tmp = wav_path.with_suffix(".tmp")
        with wave.open(str(tmp), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            w.writeframes(pcm)
        tmp.rename(wav_path)
    words = None
    if it["engine"] != "generative":  # Polly: word speech marks are not supported for generative.
        if not marks_path.exists():
            resp = call(lambda: polly.synthesize_speech(
                Engine=it["engine"], VoiceId=it["voice"], OutputFormat="json", SpeechMarkTypes=["word"],
                TextType="ssml", Text=it["ssml"]))
            lines = resp["AudioStream"].read().decode().splitlines()
            marks = [json.loads(line) for line in lines if line.strip()]
            marks_path.write_text(json.dumps(marks))
        marks = json.loads(marks_path.read_text())
        words = [{"word": m["value"], "t": m["time"] / 1000.0} for m in marks if m.get("type") == "word"]
    with wave.open(str(wav_path), "rb") as w:
        seconds = w.getnframes() / w.getframerate()
    out = {k: v for k, v in it.items()}
    out.update({"wav": wav_path.name, "seconds": round(seconds, 3), "words": words})
    return out


def call(fn):
    delay = 0.5
    for attempt in range(MAX_ATTEMPTS):
        try:
            return fn()
        except Exception as exc:  # throttling and transient errors: back off and retry
            name = type(exc).__name__
            text = str(exc)
            retryable = "Throttl" in text or "Throttl" in name or "ServiceFailure" in text or "Timeout" in name
            if not retryable or attempt == MAX_ATTEMPTS - 1:
                raise
            time.sleep(delay)
            delay *= 2


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--corpus", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--split", required=True, choices=["train", "test"])
    ap.add_argument("--seed", type=int, default=468)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--region", default="us-west-2")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    corpus = json.loads(args.corpus.read_text())
    items = build_items(corpus, args.split, args.seed)
    counts: dict[str, int] = {}
    for it in items:
        counts[it["category"]] = counts.get(it["category"], 0) + 1
    print(f"split={args.split} utterances={len(items)} by category={counts}")
    if args.dry_run:
        return 0

    import boto3  # imported late so --dry-run and tests need no AWS SDK

    audio_dir = args.out / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    polly = boto3.client("polly", region_name=args.region)
    done, failed = [], []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(synth_one, polly, it, audio_dir): it for it in items}
        for n, fut in enumerate(as_completed(futures), 1):
            try:
                done.append(fut.result())
            except Exception as exc:
                failed.append({"id": futures[fut]["id"], "error": f"{type(exc).__name__}: {exc}"[:300]})
            if n % 200 == 0:
                print(f"  {n}/{len(items)}", flush=True)
    done.sort(key=lambda r: r["id"])
    manifest = args.out / f"utterances-{args.split}.jsonl"
    manifest.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in done))
    print(f"wrote {manifest} ({len(done)} rows); failed={len(failed)}")
    for f in failed[:10]:
        print("  FAILED", f)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
