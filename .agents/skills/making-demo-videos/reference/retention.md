# Retention after a finished export

Run this as the last step of every successful video: after QA passes, after any companion, and after you have picked the review evidence. Never run it on a failed or half-finished export.

## Keep

- **Deliverables.** The top-level files, `work/master-4k.mp4`, the companion, and all of `work/package/`.
- **Inputs.** The source recording, aligned narration, the edit plan, the profile and its assets, any music file, and any custom rebuild script. Put inputs that live inside an older version into `work/inputs/` first, and update whatever reads them.
- **Evidence.** Files the review notes link to inside `work/` (kept automatically), plus timing and crop CSVs you name.
- **One rollback.** At most one `work/previous-vN` (normally the export just before this one).

Everything else in `work/` (older versions, duplicate runs, proxies, fragments, logs nobody links) goes to the trash.

## retention.json

Save it at `work/package/retention.json` with the real current hashes:

```json
{
  "successful_export": true,
  "master_sha256": "<sha256 of the top-level <Title>.mp4>",
  "companion_sha256": null,
  "rollback": "work/previous-v2",
  "inputs": ["/absolute/path/recording.mp4", "/absolute/path/profile-folder", "work/run-current/edit-plan.json"],
  "evidence": ["work/run-current/native-crop-values.csv", "work/run-current/fade-values.csv"],
  "review_notes": ["work/package/review.md"]
}
```

Relative paths resolve from the video folder. A missing declared path stops the run. Use `null` for an unrequested companion or when no rollback is needed.

## Preview, apply, verify

```
python3 scripts/retention.py <folder> --plan <folder>/work/package/retention.json
python3 scripts/retention.py <folder> --plan <folder>/work/package/retention.json --apply
```

Read the preview before applying. Fix missing or undeclared dependencies instead of keeping all of `work/`. Apply rechecks the source, master and companion hashes, moves files into one `.demo-retention-<folder>-<id>` batch beside the video folder with a manifest written before the first move and a journal of each verified move, removes only empty folders, then sends the batch to the system trash (macOS Trash, Windows Recycle Bin, Linux `gio trash`). If the trash step fails, the batch stays beside the folder and `retention-result.json` says so. Nothing is deleted outright, and the trash is never emptied.

Afterwards read `work/package/retention-result.json`, confirm the kept hashes, and note where the batch went in the review.
