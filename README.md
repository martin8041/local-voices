# Local Voices

Extra text-to-speech voices for Twitch donations that run on your own GPU and play inside your normal **TTS.Monster** overlay. Viewers use them like any TTS.Monster voice (`narrator: hello chat`) in a Bits cheer, a resub message or a Streamlabs tip, and one message can mix TTS.Monster voices, local voices and sound effects.

[![Support on Ko-fi](https://img.shields.io/badge/Support%20on-Ko--fi-FF5E5B?logo=ko-fi&logoColor=white)](https://ko-fi.com/martin8041)

![Local Voices dashboard](docs/img/dashboard.png)

## How it works

- OBS loads your TTS.Monster overlay through Local Voices (`https://tts.monster/overlay/...` becomes `http://127.0.0.1:7861/overlay/...`). The overlay is TTS.Monster's own page with a small hook added, so the queue, skip/pause, thresholds, banned words and Streamlabs all keep working.
- Message parts tagged with one of your local voices are generated on your PC with [Chatterbox](https://github.com/resemble-ai/chatterbox) (the original June 2025 English model, MIT, vendored in `app/chatterbox`). Everything else goes to TTS.Monster untouched.
- If a local part fails or the GPU falls behind, a TTS.Monster stand-in voice reads it, so a donation is never lost.

## Features

- **Add a voice** from an audio file or a YouTube / Twitch link (10-60 s of one person talking). Tune energy, pace, variety and top-p, add effects (pitch, speed, bass/treble, reverb, echo, radio, de-hiss) and test lines with a take history.
- **Mixed messages:** TTS.Monster voices, local voices and sound effects in one message, played in order. Custom sound effects (`(name)` in a message) work in plain TTS.Monster messages too.
- **Word filter** in three layers: text (confusables, leetspeak, spaced letters), sound-alike rewrites, and a listen-back check of every generated line with faster-whisper. Each built-in list can be switched off.
- **Pronunciations** for names and Twitch slang.
- **Auto-clips:** each TTS becomes a Twitch clip posted to a Discord channel.
- **Public voices page:** a static Cloudflare Pages site listing every voice with a preview, so viewers know what they can use.
- **History** of every TTS with its audio, kept for a set number of days.
- **Self-updating** packages and a one-click restore of the previous version.

## Requirements

- Windows 10 or 11
- An NVIDIA GPU with 8 GB of VRAM (RTX 3060 Ti / 3070 or better) and a 2025 driver (570+)
- About 7 GB of disk
- A TTS.Monster overlay (Local Voices adds to it; it doesn't replace it)

## Install

1. Download **`LocalVoices-x.y.z.zip`** from the [latest release](https://github.com/martin8041/local-voices/releases/latest) and unzip it somewhere with 7 GB free.
2. Double-click **`START.bat`**. The first run downloads Python, PyTorch, the model weights and `cloudflared` into the folder (about 6 GB, 10-20 minutes) and checks they work.
3. The dashboard opens at `http://127.0.0.1:7861/__local/`. Its "Getting started" box converts your OBS overlay URL and walks you through the rest.

Full usage notes (voices, effects, clips, the word filter, updates) are in [README.txt](README.txt).

**No voices are included.** Add your own, and only clone voices you have permission to use.

## Tests

```
runtime\venv\Scripts\python -m pytest -q tests
```

Set `LV_SELFTEST=1` to serve `/__local/selftest`, which runs the real overlay hook against a fake TTS.Monster and a fake Streamlabs socket.

## Notes

- This is an unofficial add-on. It isn't made by or affiliated with TTS.Monster, and it depends on how their overlay works today, so an update on their side can break it.
- Optional: set the environment variable `LV_MOD_WEBHOOK` to a Discord webhook to have the current remote-dashboard link posted to your mod channel.

## Support the project

If Local Voices made your stream better, you can [buy me a coffee on Ko-fi](https://ko-fi.com/martin8041).

## Licence

MIT, see [LICENSE](LICENSE). Chatterbox is MIT-licensed by Resemble AI (`app/chatterbox/LICENSE`).
