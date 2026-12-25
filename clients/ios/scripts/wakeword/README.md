# "Hey Meridian" keyword model

How `MeridianMotorsCompanion/Resources/HeyMeridian.mlmodel` is made and measured. The app runs it on
the phone with Core ML (`Voice/WakeWordListener.swift`): every 0.1 s it scores the last 0.975 s of
16 kHz microphone audio, and `Voice/WakeWordDecision.swift` turns the scores into a wake. Nothing in
that path uses the network. Why this engine: `clients/ios/docs/tech.md` § "Wake word" and the spec's
`decisions.md` (`.kiro/specs/2026-11-12-hey-meridian/`).

The model is a small depthwise-separable CNN trained with PyTorch and exported with coremltools. Its
log-mel front end is part of the exported model, so the app feeds raw samples and the features can't
differ between training and the phone. Model input `audio` [1, 15600] float32; output `scores` with
one softmax score per label, in the order stored in the model's metadata (`labels`); the app refuses
a model without it.

All speech is synthesized with Amazon Polly; there is no recorded or third-party audio, so there is
no dataset licence to carry. Voices are split three ways: training voices, five validation voices
(held out with `--held-out`; the decision threshold is chosen on them) and the ten test voices in
`corpus.json` (reported on; never used to train or choose anything).
<!-- verify: python3 -c "import json;d=json.load(open('corpus.json'));print(len(d['voices']['train']),len(d['voices']['test']))"; the five validation voices are VAL below -->

## Steps

Run from this directory. Outputs go under `clients/ios/build/` (git-ignored): about 1 GB of audio and
2 GB of windows, so check free disk first. Training runs on the Mac's GPU (MPS) in a few minutes.

```bash
# 0. One-time: two venvs. Polly synthesis (needs AWS credentials allowed polly:SynthesizeSpeech):
python3 -m venv ../../build/wakeword-venv
../../build/wakeword-venv/bin/pip install --no-input -r requirements.txt
#    Training/export (Python 3.13; coremltools 9.0 has no 3.14 wheels):
/opt/homebrew/bin/python3.13 -m venv ../../build/wakeword-ml-venv
../../build/wakeword-ml-venv/bin/pip install --no-input -r requirements-ml.txt

# 1. Synthesize (cached: a re-run only fills what's missing; --dry-run prints counts).
../../build/wakeword-venv/bin/python synth.py --corpus corpus.json --out ../../build/wakeword-corpus --split train
../../build/wakeword-venv/bin/python synth.py --corpus corpus.json --out ../../build/wakeword-corpus --split test

# 2. Cut labeled 0.975 s windows (macOS Swift tool), holding the validation voices out.
mkdir -p ../../build/wakeword-bin
swiftc -O windows.swift -o ../../build/wakeword-bin/windows
VAL="Brian/neural,Kendra/neural,Aria/neural,Raveena/standard,Joey/neural"
../../build/wakeword-bin/windows ../../build/wakeword-corpus ../../build/wakeword-windows 468 "$VAL"

PY=../../build/wakeword-ml-venv/bin/python
# 3. First model, then hard negatives: windows of training-voice speech it scores high.
$PY kws.py train ../../build/wakeword-windows ../../build/wakeword-corpus ../../build/kws-a.pt --held-out "$VAL" --epochs 14
$PY kws.py mine  ../../build/wakeword-windows ../../build/wakeword-corpus ../../build/kws-a.pt --held-out "$VAL"
# 4. The model that ships, trained with the mined windows.
$PY kws.py train ../../build/wakeword-windows ../../build/wakeword-corpus ../../build/kws-b.pt --held-out "$VAL" --epochs 20

# 5. Choose the decision (threshold, consecutive windows) on the validation voices, then report on
#    the test voices (clean, and road noise at 10 and 5 dB SNR).
$PY kws.py tune ../../build/wakeword-corpus ../../build/kws-b.pt --voices "$VAL" --thresholds 0.5,0.7,0.8,0.9,0.95 --consecutive 1,2,3,4
$PY kws.py test ../../build/wakeword-corpus ../../build/kws-b.pt --thresholds 0.9 --consecutive 2

# 6. Export to Core ML (prints a Core ML vs PyTorch parity check on the test fixtures' windows).
$PY kws.py export ../../build/kws-b.pt ../../MeridianMotorsCompanion/Resources/HeyMeridian.mlmodel --version <next number>
```

Then set `WakeWordDecision.Config.standard` to the chosen row (and its pin in
`WakeWordDecisionTests`), and run the simulator accuracy check, which uses the app's own pipeline:

```bash
cd ../.. && xcodebuild test -project MeridianMotorsCompanion.xcodeproj -scheme MeridianMotorsCompanion \
  -destination "id=<simulator udid>" -only-testing:MeridianMotorsCompanionTests/WakeWordAccuracyTests \
  TEST_RUNNER_WAKEWORD_EVAL_CORPUS="$PWD/build/wakeword-corpus" TEST_RUNNER_WAKEWORD_EVAL_OUT=/tmp/sim-accuracy.json
```

Record both results in the spec's `decisions.md`.

## Files

| File | What it does |
|---|---|
| `corpus.json` | Voices per split, rates, wake phrases, near misses ("… Meridian of Portland", "Hey Miriam"), conversation |
| `synth.py` | Polly synthesis: a 16 kHz WAV per utterance plus word speech marks (not available for generative voices) |
| `windows.swift` | Labeled windows: `hey_meridian` (ending around the phrase end), `other_speech`, `background`; noise and gain augmentation |
| `kws.py` | `train`, `mine` (hard negatives), `tune`, `test` (streaming detection, latency, near misses, false accepts per hour of speech) and `export` (Core ML) |
| `requirements.txt` | `boto3` for `synth.py` |
| `requirements-ml.txt` | `torch`, `coremltools`, `numpy` for `kws.py` (development only; nothing ships in the app) |

## Known limits

- Synthetic voices only. Real voices, cabin noise and a phone's microphone (in `.voiceChat` mode) are
  unmeasured until a phone test.
- Positive windows that end 0.35-0.5 s after the phrase start up to 0.625 s before its end, so for a
  phrase longer than that (most are: a median of 0.85 s) they cut off "Hey". That teaches part of the model that
  "…ridian" plus a pause is the wake word; "Meridian" without "hey" fired 7 of 80 times on the simulator.
  <!-- verify: grep -n "Meridian\" without \"hey\"\|Phrase length" ../../../../.kiro/specs/2026-11-12-hey-meridian/decisions.md -->
  Capping the offsets by the phrase length is the next training change.
