# Wake-word fixtures

Amazon Polly speech from the held-out test voices of `clients/ios/scripts/wakeword/corpus.json`
(never used to train `HeyMeridian.mlmodel`), 16 kHz mono 16-bit, padded with 0.8 s of silence each side.
Read by `WakeWordListenerTests` through `#filePath`.

| File | Voice | Text |
|---|---|---|
| `positive-alone.wav` | Joanna (neural, en-US) | Hey Meridian. |
| `positive-question.wav` | Joanna (neural, en-US) | Hey Meridian, Is it safe to keep driving? (corpus text, capital I) |
| `negative-conversation.wav` | Stephen (neural, en-US) | Are we still meeting them at the theater? |
| `negative-meridian-of-portland.wav` | Arthur (neural, en-GB) | I booked the brakes at Meridian of Portland for Tuesday. |
| `negative-sound-alike.wav` | Olivia (neural, en-AU) | Hey Miriam, are you awake? |
