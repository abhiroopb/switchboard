---
name: making-demo-videos
description: "Turns a narrated screen recording into a finished demo video: title and closing cards from a brand profile, slow click-driven zooms, cleaned and leveled voice, a music bed under the narration, captions, a 1080p 30 fps constant-frame-rate MP4 (optional 4K master), and QA evidence. Runs locally with ffmpeg, OpenCV and Pillow. Use when asked to make, edit, polish, or rebuild a demo video or product walkthrough from a screen recording, or to cut a sound-off companion clip."
---

# Making demo videos

The scripts do the media work. Your job is the judgment: the approved title, which clicks earn a zoom, whether the narration matches the screen, and an honest review. Nothing is uploaded or published, and a finished render is never a release approval.

## Before a run

1. **Check the tools.** Run `python3 scripts/ffmpeg_tools.py`. It finds ffmpeg and ffprobe on PATH, in `FFMPEG` / `FFPROBE`, or in common install folders, and prints the version. ffmpeg 4.4 or newer works; no other install is needed. Speech-to-text captions need the optional `faster-whisper` package (a large download): without it, pass a reviewed SRT with `--captions`, or ship without captions and say so.
2. **Pick the brand profile.** Pass `--profile <file>` (or set `DEMO_VIDEO_PROFILE`). Start from `assets/profile.example.json`. Paths inside a profile are relative to it. The profile holds the logo, `logo_text`, fonts, colors, the optional body `footer` word, `outro_title`, `outro_url`, `disclosure`, `screen_rect`, music choice, and optional prepared cards or icon animation. No brand asset ships with this skill. Use only assets the owner has cleared.
3. **Get the title approved.** The title is used exactly. `Category: Headline` splits into an eyebrow and a headline on the intro card.
4. **Plan the zooms.** Watch the recording. Write `zooms.json` from observed events only (format below). Use `[]` for none.
5. **Choose the output folder.** Write videos outside any git repository and outside synced folders when they are large. Pass `--out-dir`.

## Run

```
python3 scripts/produce.py RECORDING --title "Approved title" --zooms zooms.json \
  --profile profile.json --out-dir <video folder> [--narration aligned.wav] [--captions reviewed.srt] \
  [--canvas 1080|2160] [--crop-right N]
```

- **Narration.** The recording's own audio by default. A separate `--narration` file must cover the whole recording within 0.1 s.
- **Canvas.** 1080 composes at 1920x1080 and is the light default. 2160 composes at 4K, keeps `work/master-4k.mp4`, and delivers a 1080p downscale: use it when UI text must stay sharp in zooms and the machine has the memory.
- **Scrollbar.** `--crop-right` (or `source_crop_right` in the profile) trims a constant whole-pixel strip from the right edge. Measure the outer scrollbar in several source frames first, and crop only that strip.
- **Rebuilds.** A new run in the same folder moves the previous export into `work/previous-vN`.

The pipeline: optional local transcription, in-place silencing of fillers and pauses over 1 s, voice cleanup (denoise, high-pass, de-ess, compression), two-pass loudness to -16 LUFS and -1 dBTP, card rendering, frame composition on one 30 fps grid, H.264 encode, captions, QA frames at full size, 720p and 390 px, a thumbnail, a manifest with hashes, `qa.json`, `review.md` and a `quality-review.md` to fill in.

## zooms.json

```json
[{"start": 6.0, "interaction_end": 6.3, "kind": "click", "scale": 1.6, "cx": 0.85, "cy": 0.8,
  "reason": "Cursor presses Create report at 6.0 s; seen in frames 178-181."}]
```

- **Only real interactions.** `kind` is `click`, `selection` or `focus-typing`. Hover, scrolling, waiting, loading and narration never trigger a zoom.
- **Event time, not zoom time.** `start` is the observed event. The ease begins 1.8 s earlier and lands 0.3 s before the event. `interaction_end` ends the interaction (not the narration). `end` is computed: max(start + 1.5, interaction_end) + 2.5.
- **Center and depth.** `cx`, `cy` are the click point as fractions of the original source frame. `scale` is above 1 and at most 1.8. Choose a depth that keeps the control, its container and the result in view; reduce depth rather than pan.
- **Spacing.** Each cycle lasts 4 to 33 s plus the lead and stays clear of both 1.6 s card fades. Cycles whose lead overlaps the previous ease-out merge into one still crop, widened to hold every click.
- **Evidence.** Every entry needs a `reason` naming what you saw and how sure the timing is.

## Fixed style

The full contract is in [reference/style.md](reference/style.md). In short: flat neutral cards with no gradient, device frame or shadow; card holds long enough to read every word (`max(4, ceil(0.5 + words / 3.5 + 0.5))` seconds); 1.6 s cosine crossfades; 1.5 s cosine zoom easing capped at 1.8x with still holds and full view between cycles; the whole source timeline kept, never cut or stretched; music rising to -4 dB over the intro, settling to a -17 dB bed once narration starts, and dipping further under speech; 30 fps CFR on every export. Change these only when the owner revises the style.

## Music

The standard bed is one fixed, checksum-verified free-license track, fetched on first use (details and license summary in [reference/music-license.md](reference/music-license.md)). Set `music_cache` in the profile to keep a local copy. `"music": "none"` drops the bed. A different track needs the owner to name it, then a track JSON with `file` or `url`, `title`, `author`, `license`, `license_url`, `sha256` and optional `license_evidence`, passed as the profile's `music` value or `--music-override`.

## Review before calling it done

Work through [reference/quality-checklist.md](reference/quality-checklist.md) and fill `work/package/quality-review.md` with PASS or FAIL and evidence for every row. The ones that matter most:

- **Narration against the screen.** Check frames within 3 s of every claim about numbers, states, controls and outcomes. An available control is not a completed action. Captions must match the voice; never fix a claim in the captions alone.
- **Look at the frames.** Open `qa-intro.png`, every `qa-zoom-*` (including `-720p` and `-phone`), both fade frames and `qa-outro.png`. Name the UI text that is readable at each size.
- **Listen.** Play the whole export: mute boundaries, music ducking, loop seams, the final fade. On Windows no automatic player check runs, so play it in a desktop player.
- **Captions.** `python3 scripts/quality.py work/package/captions.srt --duration <s>` must pass: 1 to 7 s per cue, at most 20 characters per second, two lines of 42, no overlap.
- **Outro destination.** When the profile sets `outro_url`, open it and confirm it is the official page for the exact feature shown.

Show the owner the result with `image_compare.py` (the QA frames, the thumbnail, and a link to the MP4) and report every FAIL that a new recording would be needed to fix.

## Sound-off companion (only when asked)

`python3 scripts/companion.py "<folder>/<Title>.mp4" clips.json --music <the manifest's track> --output "<folder>/work/<Title> (sound-off).mp4"` makes a 45 to 60 s music-only cut with burned-in captions. `clips.json` lists ordered master intervals with a short, evidence-checked `caption` each; the full intro and outro holds use `"kind": "card"` with an empty caption. Pick a complete, honest mini-story. The master is never changed.

## Retention (last step of a finished video)

After QA passes and any companion is done, follow [reference/retention.md](reference/retention.md): write `work/package/retention.json`, preview with `python3 scripts/retention.py <folder> --plan <folder>/work/package/retention.json`, then add `--apply`. It keeps deliverables, declared inputs, linked evidence and one rollback, and sends the rest of `work/` to the system trash in one hash-manifested batch.

## Output folder

```
<Title>.mp4          1920x1080, 30 fps CFR, H.264 High CRF 18, AAC 192k
title.txt  description.txt  transcript.txt
work/master-4k.mp4   only with --canvas 2160
work/package/        captions.srt, thumbnail.jpg, qa-*.png, qa.json, manifest.json, review.md, quality-review.md
work/run-*/          edit-plan.json, native-crop-values.csv, fade-values.csv, logs
```

`description.txt` is a draft for approval. The manifest says `NOT CLEARED FOR EXTERNAL RELEASE` until the owner clears data, claims, brand and legal.

## Try it

`python3 scripts/sample.py <new folder>` builds a 22 s video from invented inputs (a fake app, synthetic narration and music, an SRT), offline, and checks it. `python3 scripts/test_making_demo_videos.py` runs the unit tests and that sample.

## Local original

When a machine-local note at `local/demo-video/original.md` exists, it names this machine's untouched copy of the kit this skill was adapted from. Read it only for wording this skill left out, and never copy employer-specific parts into a repository.
