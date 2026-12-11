# Quality checklist

Start `work/package/quality-review.md` before you judge the render, then fill every row with PASS or FAIL and the evidence. A FAIL on semantic accuracy or legibility blocks external release. A review export may keep documented limits if it is labeled as one.

| Check | How to check, and how to repair without a new recording |
|---|---|
| Semantic evidence | Inspect source frames within 3 s of every narrated number, state, control and outcome. List each mismatch with time, exact narration, visible evidence, severity, mitigation and residual. Speech recognition does not verify what the UI shows. A button that hands off to another screen does not prove that screen's action happened. Frame the real controls and status without hiding qualifiers. Captions stay faithful to the voice. |
| Card reading and time to value | Record word counts, computed holds and the first product moment. Inspect frame zero, mid-hold and the exact fade start: every word must be readable. |
| Caption hygiene | `python3 scripts/quality.py work/package/captions.srt --duration <s>`: 1 to 7 s per cue, at most 20 characters per second, two lines of at most 42 characters, no overlap. Rebalance or merge orphan fragments at punctuation, and use nearby silence for reading time. Listen before correcting a recognition error. |
| Framing and motion | Check every zoom against its event and reason. `qa.json` `zoom_checks` lists each cycle's scale, ramp and hold frames and speeds; the run's `native-crop-values.csv` has every frame. Expect still holds, full view between cycles, one fixed crop for merged clicks. Inspect the encoded frame 0.3 s before each event at target scale. |
| Crop and blank frames | Every crop stays inside the source. The renderer samples every 0.5 s and fails on a near-white crop of nonblank source. Compare source, unzoomed and zoomed frames around loading states. A source frame that is truly blank is reported, never replaced. |
| Fade smoothness | `fade_checks` in `qa.json` must pass: monotonic alpha on every 30 fps frame, steps within the cosine bound. Look at successive frames through each fade for banding. Keep zooms out of both fades. |
| Legibility | Inspect `qa-zoom-*`, `qa-zoom-*-720p` and `qa-zoom-*-phone` (390 px). Name the UI text readable at each size. Readable captions do not prove readable UI. Tighten honest crops or report the failure. |
| Outro destination | Open `outro_url`, follow redirects, and confirm it is the product's official page for the exact feature shown. A roadmap post is not a current feature page. With no verified match, keep the general destination and log why. |
| Audio and timing | Loudness -16 LUFS within 1 LU and true peak at or below -0.8 dBTP (`qa.json` `loudness`). Listen to every mute boundary, the ducking, seams and the end fade. Source hash unchanged, timeline cuts zero, CFR check passed. |
| Cards and design fidelity | Compare the encoded cards to the approved design or profile: copy, layout, type, logo. With prepared cards, note any upscale. Report animated-icon fidelity (motion, loop, alpha edges) separately from layout and copy. |
| Player playback | macOS: `python3 scripts/cfr.py <file> --player` compares QuickTime's duration (within 0.5 s). Elsewhere, play the file start to finish in a desktop player. |
| Companion | When asked for: watch the whole sound-off cut, check caption legibility and each edit boundary, and confirm the master hash did not change. Otherwise write "not requested". |

Final-quality rendering is not publication approval. Data, claims, brand and legal clearance stay open until the owner says otherwise.
