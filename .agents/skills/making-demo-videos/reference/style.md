# Fixed style

These defaults come from a style the owner approved over several review rounds. Keep them between runs: only the recording, narration, title and zoom events change from video to video. Change a default only when the owner revises the style.

## Cards

- **Look.** Flat neutral background (default `#eeedeb`), dark type, no gradient, device frame, bezel or shadow. No presenter name or date, and no subtitle claim the product does not support.
- **Intro.** Logo top left. The part of the title before a colon becomes a small uppercase monospace eyebrow; the rest is a large headline. The disclosure sits at the bottom.
- **Body.** The plain background, the recording fitted inside `screen_rect` at its own aspect ratio, and the optional fixed `footer` word centered below it. The footer stays the same for every video in a series: it never changes with the title or feature. Intro and outro copy never appear on the body.
- **Outro.** The call to action centered, the logo above it, the optional `outro_url` below it, the disclosure at the bottom.
- **Reading time.** Each card holds fully visible for `max(4, ceil(0.5 + words / 3.5 + 0.5))` seconds: half a second to orient, every word at 3.5 words per second, half a second to settle, rounded up. Count the title or call to action, the disclosure and `logo_text`. Comfortable first-time reading wins over a short opening.
- **Prepared cards.** Cards exported from a design tool override the drawn layout. Give all three (`intro`, `body`, `outro`) at 16:9, keep the export's copy, type and layout, and set `cards_title` to the exact title: a title change needs new exports. Note any upscale in the review.
- **Icon animation.** An approved animated icon may replace the static one (`icon_animations`, geometry in 3840x2160 units). Keep its original motion, timing, loop and alpha; never add procedural motion. `"matte": "white"` removes the white outside of an opaque monochrome asset only, keeping enclosed white details. Without a supplied animation the static icon stays.

## Timeline

- **Nothing is cut.** The whole source timeline plays. Fillers and pauses over one second are silenced in place with 10 ms ramps; the picture and voice are never cut or time-stretched. Music keeps playing under silenced gaps.
- **Card fades.** 1.6 s cosine crossfade from the intro into the recording and from the recording into the outro. At 30 fps that is at most a 3.28% alpha change per frame.
- **Total length.** Source + intro hold + outro hold, rounded up to the next frame. Narration starts when the intro hold ends.

## Zooms

- **Triggers.** Only mouse-down or button presses, menu or text selections, and field focus with typing. Never hover, scrolling, narration, loading or idle pointer movement.
- **Motion.** 1.5 s cosine ease in, starting 1.8 s before the event so the crop is still 0.3 s before it; a stationary hold until one second after the interaction ends; a 1.5 s cosine ease out. Depth at most 1.8x. Scale changes at most 0.95x per second and position at most half the frame per second.
- **Between cycles.** Full view, with zero drift. Cycles that would overlap become one still crop wide enough for every click. No pans and no narration-driven targets.
- **Framing.** Center on the click with edge clamping. Include the control's container and the result. When a result loads outside the crop, use less depth instead of following it. Never crop to empty UI. A crop that turns a nonblank frame near-white fails the render.

## Audio

- **Voice.** Local cleanup only: FFT denoise, 80 Hz high-pass, de-esser, gentle compression, two-pass loudness.
- **Music.** One standard bed for every video, fetched and checksum-verified. It rises from silence to -4 dB over the intro hold, settles to a -17 dB bed over 2.4 s from the start of narration, dips further under speech through a gentle sidechain compressor, and fades over the last 2.4 s. Loop seams crossfade.
- **Targets.** -16 LUFS integrated (within 1 LU), true peak at or below -0.8 dBTP on the final file.

## Export

- **Grid.** Every export is 30 fps constant frame rate with track timescale 30000. Cards, fades, zooms and icon motion share the one grid; source pictures are held or skipped as the grid needs, so elapsed time never changes.
- **Delivery.** `<Title>.mp4` at 1920x1080, H.264 High CRF 18, AAC 192 kbps, faststart. With a 4K canvas, `work/master-4k.mp4` at 3840x2160 too. Check every export with `scripts/cfr.py`.
- **Folder.** Exactly `title.txt`, `description.txt`, `transcript.txt`, `<Title>.mp4` and `work/` at the top. Colons and slashes in the title become spaced dashes in file names; `title.txt` keeps the real punctuation. Never re-encode a file just to rename it.
