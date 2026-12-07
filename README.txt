LOCAL VOICES
============
Extra TTS voices that run on your own PC and play inside your normal TTS.Monster TTS.
It uses the same model family as TTS.Monster's English v3: the original Chatterbox, MIT licence.
Viewers use them like any TTS.Monster voice ("gassy: hello chat") in a Bits cheer, a resub message or a
Streamlabs tip. One message can mix TTS.Monster voices, local voices and sound effects.

Needs: Windows 10/11, an NVIDIA GPU with 8 GB (RTX 3060 Ti / 3070 or better), about 7 GB of disk,
and an NVIDIA driver from 2025 or newer (version 570+; setup says so if it's too old).


START
-----
Double-click START.bat.
 - The first run downloads everything into this folder (about 6 GB, 10-20 minutes) and checks that it works.
 - After that it starts in under a minute and opens the dashboard: http://127.0.0.1:7861/__local/
 - Keep the black window open while you stream. Close it to stop.
 - The dashboard's "Getting started" box walks you through the rest and disappears once it's done.


OBS (one time)
--------------
The dashboard converts your TTS.Monster overlay URL for you:
    https://tts.monster/overlay/....   ->   http://127.0.0.1:7861/overlay/....
Queue, skip and pause, thresholds, banned words and Streamlabs all keep working. Messages without a
local voice go to TTS.Monster untouched. If Local Voices isn't running, the overlay won't load, so put
the old URL back on days you don't use it.


ADDING AND TUNING VOICES
------------------------
Voices -> pick a file or paste a YouTube/Twitch link -> Add voice. Use 10-60 s of one person talking, with
no music. Then click Edit on the voice:
 - Test any line. Tests use the sliders as they are on screen, saved or not, and keep a short take
   history. "use settings" brings a take's settings back.
 - Voice: energy, pace, variety, glitch guard (lower = more runaway glitches), top-p.
 - Effects: volume, pitch, speed, bass, treble, reverb, echo, radio/phone, hiss removal.
 - Clip: drag across the waveform to pick which part of the recording the voice learns from.
 - Duplicate: the same clip with its own settings (e.g. gassy + gassy_echo).
To add a lot at once, drop audio files into voices\_inbox (the file name becomes the tag).
Untick "On" to stop viewers using a voice without deleting it.
The voice list has search, filters (on/off, copies, still making a preview, unsaved changes), groups and
sorting. You can also turn every shown voice on or off at once. Give voices a group in their editor
(e.g. "Sloppy Sleepover"), and the public page shows them in those groups.


RULES (same as TTS.Monster)
---------------------------
Each voice part can be 256 characters including the tag. Viewers keep going by repeating the tag
("gassy: ... gassy: ..."). A message plays at most 10 sound effects like (fart).


WORD FILTER
-----------
Local voices are checked for slurs before they play. The check covers:
 - spaced-out letters, symbols and lookalike or emoji letters ("n 1 g g a")
 - respellings that sound the same ("kneegah")
 - real words that sound like slurs ("nicker", "Niger", "snigger")
 - words split across voices or sound effects ("gassy: nig guptill: ger", "nig (fart) ger")
 - NATO-alphabet spelling, and hate slogans and number codes ("1488")
Each generated line is also listened back to on the CPU. A hit drops the whole TTS, the same way
TTS.Monster's banned words do (those still apply to the whole message too).
Open "Built-in list" in the Word filter box to read every entry (the words are blurred until you hover)
and untick any you don't want. Add your own words, or allow single words, in the same box.


HISTORY
-------
Every TTS that goes through the overlay is saved: who sent it, the message, the voices, when, whether it
played, was skipped, blocked (and why) or failed, its clip link, and the audio exactly as it played (MP3,
about 1 MB per minute). Search it, filter it, replay or download any of it in the History box.
Everything is deleted automatically after 1 week; change that (1 day ... 90 days, or never) or switch off
saving the audio in the same box. "Delete all" wipes it at once.


CUSTOM SOUND EFFECTS
--------------------
Dashboard -> Sound effects: add a clip from a file or a YouTube/Twitch/TikTok link and give it a name, e.g.
airhorn. Viewers then write (airhorn) anywhere in a message, with any voice: local or TTS.Monster. For a
plain TTS.Monster message, Local Voices splits it around the sound and stitches it in, and the voice carries
on afterwards. Up to 30 s each; silence is trimmed and loudness is matched, and each sound has a volume
slider. A sound named like one of TTS.Monster's own (fart...) replaces it on this stream. Custom sounds count
toward the 10-per-message limit, and they're listed (with previews) on the public voices page.
They also play when the graphics card is busy or the voice model is down, since they need no generation.


PRONUNCIATIONS
--------------
If a voice says a word wrong, add it to Pronunciations with how it should sound (creo -> kree oh). It applies
to every local voice. It starts with common Twitch slang and emotes (gg, KEKW, OMEGALUL, W, L, ...); edit or
remove any of them. Press play to hear it before adding. Mods can edit this list from the mod link too.


MAKING SURE EVERY TTS PLAYS
---------------------------
TTS.Monster's overlay gives each TTS about 60 seconds to start. Local Voices works inside that:
 1. Local parts start generating when the donation arrives, not when it reaches the front of the queue.
 2. If a part fails (graphics card out of memory, a crash), its stand-in starts at once: TTS.Monster
    reads just that part in the voice's stand-in voice (set in its editor), or in TTS.Monster's default.
 3. A part that still isn't ready after 36 s gets its stand-in too. Whichever is ready first plays.
 4. If the graphics card is already far behind, stand-ins start right away as insurance.
 5. If the voice model isn't running, the whole TTS goes to TTS.Monster with stand-in voices.
 6. If the graphics card stops responding, Local Voices restarts itself. If it crashes, it restarts up to
    3 times (details in data\server.log).
Stand-ins use TTS.Monster characters like any TTS. The Live list shows when one was used.
To never use TTS.Monster for local parts, change it under Advanced (parts that can't make it are dropped).
If Local Voices isn't running at all, the OBS overlay won't load: start it, or put the old URL back.


COPYING TTS.MONSTER VOICES
--------------------------
Voices -> "Copy from TTS.Monster": tick voices and press Copy. Each voice says 4 sample lines on
TTS.Monster (about 330 characters of credit) and gets cloned here. Copies start switched off, with the
original as their stand-in. Open one to play each original line next to the copy, tune the sliders, then
tick On. TTS.Monster may use a different engine for some voices, so some copies come out closer than others.
New TTS.Monster voices show up in the list on their own. The list includes your custom voices.
Voice quirks carried over from Sloppy Sleepover's TTS.Monster setup:
 - gassy, gordon and dagoth are requested as "brian: <voice>: ..." to sound like they do on stream
 - diana, tate and megan can't be used through the overlay link
 - krabs, pirate and rocket get swears respelled so they aren't silently dropped
Requests stay under TTS.Monster's 30-a-minute limit.


PUBLIC VOICES PAGE
------------------
<name>.pages.dev lists every voice with a preview, the sound effects, TTS.Monster's voices and how to send
TTS, including the stream's real minimums. There's no visitor limit and it stays up when this PC is off.
It updates itself after voices change. Setup is under Advanced.


AUTO-CLIPS
----------
Every TTS can become a Twitch clip from 1 s before it played to 1.5 s after it finished, timed off when the
audio actually played in OBS, and posted to your Discord clips channel. Set it up in the Auto-clips box; the
steps are shown right next to each field. If clips start a little early or late, change "Fine-tune".


MOD LINK
--------
Mods get a link to this dashboard in their Discord channel automatically, and a fresh one every time this app
starts. Twitch login, tokens, webhooks and the word filter can only be changed on the stream PC.


UPDATES
-------
An update is one file: "Update Local Voices 1.0.4.bat" (sometimes inside a small zip). Double-click it, even
straight from inside the zip; there's nothing to extract. It finds this folder, checks every file, stops the
app, backs up what it replaces, installs and starts the app again. Your settings, login and voices are
never touched. "Restore previous version.bat" undoes the last update.
Windows may warn that the file came from the internet: choose "Run" (or "More info" -> "Run anyway").
(For whoever makes updates: "Make update.bat" builds it.)


FILES
-----
voices\   your voices (source.wav = the full recording, ref.wav = the part it learns from, voice.json, preview.wav)
data\     settings, Twitch login, filter, logs. Don't send this folder to anyone.
runtime\, weights\, bin\   downloaded by setup. Delete runtime\installed.ok to re-run setup.
