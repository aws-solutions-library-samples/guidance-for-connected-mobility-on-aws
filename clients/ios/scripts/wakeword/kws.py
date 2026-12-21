#!/usr/bin/env python3
"""Train, tune and export the "Hey Meridian" keyword model (PyTorch -> Core ML).

The model takes 15,600 raw samples (0.975 s at 16 kHz) and returns softmax scores for
`LABELS`. Its log-mel front end (an STFT written as a fixed convolution, a mel filterbank, a
log and a per-window mean subtraction) is part of the exported model, so the app feeds raw
microphone samples and the features can't drift between training and the phone.

Subcommands (run from this directory; see README.md):
  train   <windows dir> <corpus dir> <out .pt> [--held-out V/E,...]
  tune    <corpus dir> <model .pt> --voices V/E,... [--manifest utterances-train.jsonl]
  test    <corpus dir> <model .pt>           # the held-out test voices
  export  <model .pt> <out .mlmodel>

Data: windows written by `windows` (labels from the directory names); only positive windows
ending 0..0.5 s after the phrase end are used (the later ones can cut off "Hey"; see README Known
limits). Voices passed as held out are excluded from training and used by `tune` to choose the
decision threshold.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
import wave
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

SR = 16000
WINDOW = 15600          # 0.975 s, the length the app feeds
N_FFT, HOP, N_MELS = 400, 160, 40
LABELS = ["background", "hey_meridian", "other_speech"]   # output order, pinned by the app
WAKE = LABELS.index("hey_meridian")
SEED = 468

# Offsets `windows.swift` cuts positives at, by index in the file name (`<id>_p<j>`).
ALONE_OFFSETS = [-0.15, -0.075, 0, 0.075, 0.15, 0.25, 0.35, 0.5]
CONT_OFFSETS = [-0.15, -0.075, 0, 0.075, 0.15, 0.25]
ALONE_TEXTS = {"Hey Meridian.", "Hey, Meridian.", "Hey Meridian?", "Hey Meridian!"}


def mel_filterbank(n_mels: int, n_fft: int, sr: int) -> np.ndarray:
    """HTK-style triangular mel filters, shape [n_mels, n_fft // 2 + 1]."""
    def hz_to_mel(f): return 2595.0 * np.log10(1.0 + f / 700.0)
    def mel_to_hz(m): return 700.0 * (10 ** (m / 2595.0) - 1.0)
    bins = n_fft // 2 + 1
    freqs = np.linspace(0, sr / 2, bins)
    mels = np.linspace(hz_to_mel(20.0), hz_to_mel(sr / 2 * 0.95), n_mels + 2)
    hz = mel_to_hz(mels)
    fb = np.zeros((n_mels, bins), dtype=np.float32)
    for i in range(n_mels):
        lo, mid, hi = hz[i], hz[i + 1], hz[i + 2]
        up = (freqs - lo) / (mid - lo)
        down = (hi - freqs) / (hi - mid)
        fb[i] = np.maximum(0, np.minimum(up, down))
    return fb


class FrontEnd(nn.Module):
    """Raw audio [B, WINDOW] -> mean-normalised log-mel [B, 1, N_MELS, frames]. No trainable weights."""

    def __init__(self):
        super().__init__()
        win = torch.hann_window(N_FFT, periodic=True)
        k = torch.arange(N_FFT // 2 + 1, dtype=torch.float32)[:, None]
        n = torch.arange(N_FFT, dtype=torch.float32)[None, :]
        ang = 2 * math.pi * k * n / N_FFT
        kernels = torch.cat([torch.cos(ang) * win, -torch.sin(ang) * win], 0)[:, None, :]
        self.register_buffer("dft", kernels)                          # [2F, 1, N_FFT]
        self.register_buffer("mel", torch.from_numpy(mel_filterbank(N_MELS, N_FFT, SR)))  # [M, F]
        self.bins = N_FFT // 2 + 1

    def forward(self, x):
        y = F.conv1d(x[:, None, :], self.dft, stride=HOP)              # [B, 2F, T]
        re, im = y[:, : self.bins], y[:, self.bins:]
        power = re * re + im * im
        m = torch.matmul(self.mel, power)                              # [B, M, T]
        logm = torch.log(m + 1e-6)
        logm = logm - logm.mean(dim=(1, 2), keepdim=True)              # level-independent
        return logm[:, None]


def ds_block(cin, cout, stride):
    return nn.Sequential(
        nn.Conv2d(cin, cin, 3, stride=stride, padding=1, groups=cin, bias=False), nn.BatchNorm2d(cin), nn.ReLU(),
        nn.Conv2d(cin, cout, 1, bias=False), nn.BatchNorm2d(cout), nn.ReLU(),
    )


class KWS(nn.Module):
    """Small depthwise-separable CNN over log-mel frames."""

    def __init__(self):
        super().__init__()
        self.net = nn.Sequential(
            nn.Conv2d(1, 32, 3, stride=(1, 2), padding=1, bias=False), nn.BatchNorm2d(32), nn.ReLU(),
            ds_block(32, 64, 2), ds_block(64, 64, 1), ds_block(64, 96, 2), ds_block(96, 96, 1),
            nn.AdaptiveAvgPool2d(1), nn.Flatten(), nn.Dropout(0.2), nn.Linear(96, len(LABELS)),
        )

    def forward(self, feats):
        return self.net(feats)


class Exported(nn.Module):
    def __init__(self, front: FrontEnd, kws: KWS):
        super().__init__()
        self.front, self.kws = front, kws

    def forward(self, audio):
        return torch.softmax(self.kws(self.front(audio)), dim=1)


# ---------------------------------------------------------------- data

def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == SR and w.getnchannels() == 1 and w.getsampwidth() == 2, path
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    return x


def fit(x: np.ndarray) -> np.ndarray:
    if len(x) >= WINDOW:
        return x[-WINDOW:]
    return np.concatenate([np.zeros(WINDOW - len(x), dtype=np.float32), x])


def manifest(corpus: Path, name: str) -> list[dict]:
    return [json.loads(l) for l in (corpus / name).read_text().splitlines() if l.strip()]


def positive_offset(name: str, alone: bool) -> float | None:
    stem = name.removesuffix(".wav").removesuffix("_n")
    tag = stem.rsplit("_", 1)[-1]
    if not tag.startswith("p"):
        return None
    j = int(tag[1:])
    offsets = ALONE_OFFSETS if alone else CONT_OFFSETS
    return offsets[j] if j < len(offsets) else None


def load_windows(windows: Path, corpus: Path, held_out: set[str]) -> tuple[list[Path], np.ndarray]:
    """(files, labels) for training; the audio is read later, a batch at a time."""
    rows = {r["id"]: r for r in manifest(corpus, "utterances-train.jsonl")}
    xs, ys = [], []
    skipped = {"held_out": 0, "early_positive": 0}
    for label in LABELS:
        for f in sorted((windows / label).glob("*.wav")):
            uid = f.name.split("_", 1)[0]
            r = rows.get(uid)
            if r and f"{r['voice']}/{r['engine']}" in held_out:
                skipped["held_out"] += 1
                continue
            if label == "hey_meridian":
                off = positive_offset(f.name, alone=(r or {}).get("text") in ALONE_TEXTS)
                if off is None or off < 0:
                    skipped["early_positive"] += 1   # the window may cut the end of the phrase
                    continue
            xs.append(f)
            ys.append(LABELS.index(label))
    print(f"windows: {len(xs)} by label {np.bincount(ys, minlength=len(LABELS)).tolist()} skipped {skipped}", flush=True)
    return xs, np.array(ys, dtype=np.int64)


def features(front: FrontEnd, files: list[Path], batch=512) -> torch.Tensor:
    """Log-mel features (float16) for every file, through the same front end the model exports."""
    out = []
    with torch.no_grad():
        for i in range(0, len(files), batch):
            audio = np.stack([fit(read_wav(f)) for f in files[i:i + batch]])
            out.append(front(torch.from_numpy(audio)).half())
            if (i // batch) % 20 == 0:
                print(f"  features {i}/{len(files)}", flush=True)
    return torch.cat(out)


# ---------------------------------------------------------------- train

def train(args) -> int:
    torch.manual_seed(SEED); random.seed(SEED); np.random.seed(SEED)
    held = set(args.held_out.split(",")) if args.held_out else set()
    files, labels = load_windows(Path(args.windows), Path(args.corpus), held)
    front = FrontEnd().eval()
    feats = features(front, files)
    y = torch.from_numpy(labels)
    idx = torch.randperm(len(y))
    n_val = max(500, len(y) // 20)
    val_idx, tr_idx = idx[:n_val], idx[n_val:]
    counts = torch.bincount(y[tr_idx], minlength=len(LABELS)).float()
    weight = (counts.sum() / (len(LABELS) * counts)).clamp(max=10.0)
    dev = torch.device("mps" if torch.backends.mps.is_available() else "cpu")
    print(f"training on {dev}", flush=True)
    model = KWS().to(dev)
    opt = torch.optim.AdamW(model.parameters(), lr=2e-3, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=3e-3, total_steps=args.epochs * (len(tr_idx) // 256 + 1))
    lossf = nn.CrossEntropyLoss(weight=weight.to(dev))
    for epoch in range(args.epochs):
        model.train()
        perm = tr_idx[torch.randperm(len(tr_idx))]
        total = 0.0
        for i in range(0, len(perm), 256):
            b = perm[i:i + 256]
            x = feats[b].float().to(dev)
            # SpecAugment-style masks: one time and one frequency band.
            t0 = random.randrange(0, x.shape[3] - 12); x[:, :, :, t0:t0 + random.randrange(0, 12)] = 0
            f0 = random.randrange(0, x.shape[2] - 6); x[:, :, f0:f0 + random.randrange(0, 6), :] = 0
            loss = lossf(model(x), y[b].to(dev))
            opt.zero_grad(); loss.backward(); opt.step(); sched.step()
            total += loss.item() * len(b)
        model.eval()
        with torch.no_grad():
            pred = torch.cat([model(feats[val_idx[i:i + 1024]].float().to(dev)).argmax(1).cpu() for i in range(0, len(val_idx), 1024)])
        acc = (pred == y[val_idx]).float().mean().item()
        fp = ((pred == WAKE) & (y[val_idx] != WAKE)).sum().item()
        fn = ((pred != WAKE) & (y[val_idx] == WAKE)).sum().item()
        print(f"epoch {epoch + 1}/{args.epochs} loss {total / len(perm):.4f} val acc {acc:.4f} wake fp {fp} fn {fn}", flush=True)
    model = model.cpu()
    torch.save({"kws": model.state_dict(), "labels": LABELS, "held_out": sorted(held)}, args.out)
    print(f"wrote {args.out}")
    return 0


def load_model(path: str) -> Exported:
    state = torch.load(path, map_location="cpu")
    assert state["labels"] == LABELS
    kws = KWS(); kws.load_state_dict(state["kws"])
    return Exported(FrontEnd(), kws).eval()


# ---------------------------------------------------------------- streaming evaluation

def phrase_end(x: np.ndarray, words: list | None, text: str) -> float | None:
    """End of "Hey Meridian" in seconds: word marks plus energy, as windows.swift does."""
    rms = np.sqrt(np.convolve(x * x, np.ones(160) / 160, mode="valid")[::160] + 1e-12)
    thr = max(rms.max() * 0.06, 0.004)
    voiced = np.nonzero(rms >= thr)[0]
    speech_end = (voiced[-1] + 1) / 100 if len(voiced) else len(x) / SR
    if words:
        m = next((i for i, w in enumerate(words) if w["word"].lower().startswith("meridian")), None)
        if m is not None:
            cap = words[m + 1]["t"] if m + 1 < len(words) else speech_end
            i, cap_i = int((words[m]["t"] + 0.25) * 100), min(len(rms), int(cap * 100))
            while i < cap_i:
                if rms[i] < thr:
                    j = i
                    while j < cap_i and rms[j] < thr:
                        j += 1
                    if j - i >= 6:
                        return i / 100
                    i = j
                else:
                    i += 1
            return cap
    return speech_end if text in ALONE_TEXTS else None


def stream_scores(model: Exported, x: np.ndarray, hop_s: float, lead: float = 1.0, tail: float = 1.2):
    padded = np.concatenate([np.zeros(int(lead * SR), np.float32), x, np.zeros(int(tail * SR), np.float32)])
    hop = int(hop_s * SR)
    ends = list(range(WINDOW, len(padded) + 1, hop))
    batch = np.stack([padded[e - WINDOW:e] for e in ends])
    with torch.no_grad():
        p = model(torch.from_numpy(batch))[:, WAKE].numpy()
    return [(e / SR - lead, float(s)) for e, s in zip(ends, p)]


def decide(scores, threshold: float, consecutive: int, refractory: float = 2.0) -> list[float]:
    """Port of WakeWordDecision.observe (the Swift rule is authoritative; WakeWordAccuracyTests uses it)."""
    run, last, fires = 0, None, []
    for t, s in scores:
        if last is not None and t - last < refractory:
            run = 0
            continue
        run = run + 1 if s >= threshold else 0
        if run >= max(1, consecutive):
            run, last = 0, t
            fires.append(t)
    return fires


def road_noise(n: int, rng: np.random.Generator) -> np.ndarray:
    b = np.zeros(n, np.float32); v = 0.0
    white = rng.uniform(-1, 1, n).astype(np.float32)
    for i in range(n):
        v = 0.985 * v + white[i] * 0.05
        b[i] = v
    f0 = rng.uniform(28, 95)
    t = np.arange(n) / SR
    return b * 0.6 + np.sin(2 * np.pi * f0 * t).astype(np.float32) * 0.08


def evaluate(model: Exported, corpus: Path, rows: list[dict], thresholds, consecutives, hop_s: float, snrs=(None, 10.0)):
    rng = np.random.default_rng(SEED)
    cache = []
    for n, r in enumerate(rows):
        x = read_wav(corpus / "audio" / r["wav"])
        pe = phrase_end(x, r.get("words"), r["text"]) if r["category"] == "wake" else None
        rms = np.sqrt(np.mean(x * x)) + 1e-9
        for snr in snrs:
            if r["category"] == "conversation" and snr is not None and snr < 10:
                continue
            xin = x
            if snr is not None:
                noise = road_noise(len(x) + int(2.2 * SR), rng)[: len(x)]
                xin = x + noise * (rms / (np.sqrt(np.mean(noise * noise)) * 10 ** (snr / 20)))
            cache.append((r, snr, pe, stream_scores(model, xin.astype(np.float32), hop_s)))
        if n % 300 == 0:
            print(f"  scored {n}/{len(rows)}", flush=True)
    results = []
    for th in thresholds:
        for k in consecutives:
            for snr in snrs:
                det = pos = 0; lat = []; near = {}; conv_f = 0; conv_s = 0.0
                for r, s_snr, pe, sc in cache:
                    if s_snr != snr:
                        continue
                    f = decide(sc, th, k)
                    if r["category"] == "wake":
                        pos += 1
                        bound = (pe if pe is not None else r["seconds"]) + 1.2
                        good = [t for t in f if 0.3 <= t <= bound]
                        if good:
                            det += 1
                            if pe is not None:
                                lat.append(good[0] - pe)
                    elif r["category"] == "conversation":
                        conv_f += len(f); conv_s += r["seconds"]   # speech only, not the zero padding
                    else:
                        a, b = near.get(r["category"], (0, 0)); near[r["category"]] = (a + (1 if f else 0), b + 1)
                lat.sort()
                pct = lambda p: lat[min(len(lat) - 1, int(len(lat) * p))] if lat else -1
                res = {"threshold": th, "consecutive": k, "snr": snr, "detected": det, "positives": pos,
                       "latency_p50": pct(0.5), "latency_p90": pct(0.9), "fa_per_hour": conv_f / (conv_s / 3600) if conv_s else -1,
                       "conversation_fires": conv_f, "conversation_hours": conv_s / 3600, "near_miss": near}
                results.append(res)
                print(f"th {th:.2f} k {k} snr {snr}  detect {det}/{pos}  lat p50 {pct(0.5):.2f} p90 {pct(0.9):.2f}  "
                      f"FA {conv_f} in {conv_s / 3600:.2f} h = {res['fa_per_hour']:.1f}/h  near {near}", flush=True)
    return results


def tune(args) -> int:
    voices = set(args.voices.split(","))
    rows = [r for r in manifest(Path(args.corpus), args.manifest) if f"{r['voice']}/{r['engine']}" in voices]
    print(f"tuning on {len(rows)} utterances from {sorted(voices)}")
    res = evaluate(load_model(args.model), Path(args.corpus), rows, args.thresholds, args.consecutive, args.hop)
    Path(args.out).write_text(json.dumps(res, indent=1)) if args.out else None
    return 0


def test(args) -> int:
    rows = [r for r in manifest(Path(args.corpus), "utterances-test.jsonl") if r["split"] == "test"]
    res = evaluate(load_model(args.model), Path(args.corpus), rows, args.thresholds, args.consecutive, args.hop, snrs=(None, 10.0, 5.0))
    Path(args.out).write_text(json.dumps(res, indent=1)) if args.out else None
    return 0


def mine(args) -> int:
    """Hard negatives: windows of training-voice speech that isn't the wake phrase but scores
    high. Written as `other_speech/<id>_mined_<ms>.wav` so the next `train` learns them."""
    held = set(args.held_out.split(",")) if args.held_out else set()
    rows = [r for r in manifest(Path(args.corpus), "utterances-train.jsonl")
            if f"{r['voice']}/{r['engine']}" not in held]
    model = load_model(args.model)
    out = Path(args.windows) / "other_speech"
    written = 0
    for n, r in enumerate(rows):
        x = read_wav(Path(args.corpus) / "audio" / r["wav"])
        lead = 1.0
        padded = np.concatenate([np.zeros(int(lead * SR), np.float32), x, np.zeros(int(1.2 * SR), np.float32)])
        scores = stream_scores(model, x, args.hop)
        if r["category"] == "wake":
            pe = phrase_end(x, r.get("words"), r["text"])
            if pe is None or r["text"] in ALONE_TEXTS:
                continue
            allowed = lambda t: t >= pe + 0.6 + 0.975        # the question only, no part of the phrase
        elif r["category"] == "hey_meridian_of":
            words = r.get("words") or []
            m = next((i for i, w in enumerate(words) if w["word"].lower().startswith("meridian")), None)
            if m is None or m + 1 >= len(words):
                continue
            of_t = words[m + 1]["t"]
            allowed = lambda t, of_t=of_t: t >= of_t + 0.25   # past the vetoing word only
        else:
            allowed = lambda t: True
        last = -10.0
        for t, sc in scores:
            if sc >= args.min_score and allowed(t) and t - last >= 0.3:
                end = int((t + lead) * SR)
                if end - WINDOW < 0 or end > len(padded):
                    continue
                w = (padded[end - WINDOW:end] * 32767).clip(-32768, 32767).astype(np.int16)
                # Utterance id first, so `train`'s held-out filter sees it.
                with wave.open(str(out / f"{r['id']}_mined_{int(t * 1000)}.wav"), "wb") as f:
                    f.setnchannels(1); f.setsampwidth(2); f.setframerate(SR); f.writeframes(w.tobytes())
                written += 1
                last = t
        if n % 500 == 0:
            print(f"  mined {n}/{len(rows)}: {written} windows", flush=True)
    print(f"wrote {written} hard-negative windows to {out}")
    return 0


def export(args) -> int:
    import coremltools as ct
    model = load_model(args.model)
    example = torch.zeros(1, WINDOW)
    traced = torch.jit.trace(model, example)
    ml = ct.convert(traced, convert_to="neuralnetwork", minimum_deployment_target=ct.target.iOS14,
                    inputs=[ct.TensorType(name="audio", shape=(1, WINDOW))],
                    outputs=[ct.TensorType(name="scores")])
    ml.author = "Guidance for Connected Mobility on AWS"
    ml.short_description = ('Scores 0.975 s of 16 kHz audio for "Hey Meridian". Trained only on Amazon Polly speech. '
                            "Output order: " + ",".join(LABELS))
    ml.version = args.version
    ml.user_defined_metadata["labels"] = ",".join(LABELS)
    ml.user_defined_metadata["window_samples"] = str(WINDOW)
    ml.save(args.out)
    # Parity: Core ML vs PyTorch on real windows (the test fixtures), where scores sit near the
    # threshold, not on noise where the softmax saturates.
    fixtures = sorted((Path(__file__).resolve().parents[2] / "MeridianMotorsCompanionTests/Fixtures/wakeword").glob("*.wav"))
    windows = []
    for f in fixtures:
        a = read_wav(f)
        for end in range(WINDOW, len(a) + 1, SR // 5):
            windows.append(a[end - WINDOW:end])
    x = np.stack(windows).astype(np.float32)
    with torch.no_grad():
        ref = model(torch.from_numpy(x)).numpy()
    got = np.concatenate([ml.predict({"audio": x[i:i + 1]})["scores"] for i in range(len(x))])
    near = (ref[:, WAKE] > 0.05) & (ref[:, WAKE] < 0.995)
    print(f"wrote {args.out}; {len(x)} fixture windows ({near.sum()} with a wake score in (0.05, 0.995)); "
          f"max |coreml - torch| = {np.abs(ref - got).max():.2e}")
    return 0


def main(argv) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("train"); t.add_argument("windows"); t.add_argument("corpus"); t.add_argument("out")
    t.add_argument("--held-out", default=""); t.add_argument("--epochs", type=int, default=18)
    for name in ("tune", "test"):
        p = sub.add_parser(name); p.add_argument("corpus"); p.add_argument("model")
        p.add_argument("--thresholds", type=lambda s: [float(v) for v in s.split(",")], default=[0.5, 0.7, 0.8, 0.9, 0.95, 0.98])
        p.add_argument("--consecutive", type=lambda s: [int(v) for v in s.split(",")], default=[1, 2, 3])
        p.add_argument("--hop", type=float, default=0.1); p.add_argument("--out", default="")
        if name == "tune":
            p.add_argument("--voices", required=True); p.add_argument("--manifest", default="utterances-train.jsonl")
    m = sub.add_parser("mine"); m.add_argument("windows"); m.add_argument("corpus"); m.add_argument("model")
    m.add_argument("--held-out", default=""); m.add_argument("--hop", type=float, default=0.1)
    m.add_argument("--min-score", type=float, default=0.3)
    e = sub.add_parser("export"); e.add_argument("model"); e.add_argument("out"); e.add_argument("--version", default="1")
    args = ap.parse_args(argv)
    return {"train": train, "tune": tune, "test": test, "mine": mine, "export": export}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
