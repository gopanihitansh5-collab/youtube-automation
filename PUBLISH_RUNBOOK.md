# Publish runbook

One route publishes by default. The browser route exists only for the gap, and
it must never be the thing a slot waits on.

## Which route

| Route | Used for | Session risk |
| --- | --- | --- |
| `src/youtube_publish.py` (YouTube Data API) | every film and Short, on Actions and locally | none: a refresh token, no browser |
| YouTube Studio in the cloud browser | only when the API route is blocked (missing scope, dead token) | high: a Studio session can expire mid-upload |

`YT_PUBLISH_FULL=0` restores the old single-call upload (`videos.insert` only)
without touching any other behaviour.

## What the API route does, in order

1. `videos.insert` as **private**. Nothing is public yet.
2. Wait for `processingStatus=succeeded`. Captions and playlist placement need a
   processed video, not a raw upload.
3. `captions.insert` with the SRT produced from the render's ASS file.
4. `thumbnails.set`.
5. `playlistItems.insert`.
6. `videos.update` to the requested privacy, then an anonymous download of the
   served video to prove it plays.
7. Record every step in the upload ledger, so a retry resumes instead of
   inserting the master again.

If any step fails, the video stays private and the run fails with one line:
`PUBLISH BLOCKED: <reason> (<detail>)`. It never publishes a partial stack and
never reports a success it did not verify.

A comment pin and end screens are not in the Data API. They are an optional UI
pass and never gate a publish.

## Scopes

| call | scope |
| --- | --- |
| `videos.insert` | `youtube.upload` |
| `thumbnails.set` | `youtube.upload` |
| `captions.insert` | `youtube.force-ssl` |
| `playlistItems.insert` | `youtube.force-ssl` |
| `videos.update` | `youtube.force-ssl` |

A token holding only `youtube.upload` still uploads; the caption, playlist and
privacy-flip steps are skipped and named in `plan.skipped`. Nothing widens a
scope at runtime.

## Publishing locally (the vault copy)

The repo secret stays for Actions. The local publisher reads the same refresh
token from a vault copy so a locally rendered master does not have to travel to
a runner first.

```bash
# 1. Copy the secrets out of the vault into 0600 files (never printed).
tools vault write-file --kind login --name '<vault entry>' --key password   # -> path
# 2. Point the publisher at those files.
export YT_CLIENT_ID='<client id>'
export YT_CLIENT_SECRET_FILE=/home/sandbox/.vault/<entry>/password
export YT_REFRESH_TOKEN_FILE=/home/sandbox/.vault/<entry2>/password
export YT_PUBLISH_LOCAL_LEDGER=1          # receipt file on this machine, no GitHub ledger
export YT_UPLOAD_LEDGER_DIR=/tmp/youtube-upload-ledger

# 3. Always dry-run first. It reads nothing and changes nothing.
python scripts/publish_package.py package.json --dry-run

# 4. Publish.
python scripts/publish_package.py package.json

# 5. Delete the copied files.
rm -f /home/sandbox/.vault/<entry>/password /home/sandbox/.vault/<entry2>/password
```

`package.json` carries `path`, `title`, `description`, `tags`, `privacy`,
`captions` (SRT), `thumbnail`, `playlist` (id or exact title) and `episode_id`.
`caption_sidecar()` converts the render's `subs.ass` into the SRT.

## Daily budget

`videos.insert` and `search.list` each have their own 100-call daily bucket at
1 unit per call. Everything else shares 10,000 units a day. A full package costs
about 555 units (captions 400, thumbnail 50, playlist 50, privacy flip 50, plus
status polls). Daily quotas reset at midnight Pacific Time.

`DailyBudget` refuses to start a step that would pass 9,000 units or 95 inserts,
and says so in one line (`daily_api_budget_exhausted`,
`daily_insert_bucket_exhausted`). Nothing silently overruns the day.

## Browser fallback (the gap)

Only when the API route is blocked. Keep it short and mechanical.

1. **Preflight before every slot.** Load `studio.youtube.com`. If it redirects to
   `accounts.google.com`, the session is gone: recover immediately (vault fill,
   password step) before starting the slot. Never discover a dead session from a
   failed upload.
2. **Keep it warm** during the publishing window with a plain Studio dashboard
   load about every 40 minutes. A load is enough; do not poke at drafts.
3. **Never leave a prompt idle.** A Google challenge that is not answered within
   about five minutes is dead. Abandon it, restart the flow, and only then ask
   for the one thing a human must do. A prompt that sits is a lost slot.
4. **Caption route, in this order**: upload, publish as **Private**, then open
   the video's own edit page, Subtitles, Options, Upload file, confirm the
   `en` manual track on the watch page, and only then set Public. The in-wizard
   caption step stalls on some videos; do not retry it.
5. **Drafts are not published.** A video left in draft state cannot take
   captions from the edit page. Finish the wizard or redo the upload.
6. **A missed slot is retryable the same day.** Never silently drop one: retry,
   and if it still cannot publish, write one line naming the reason.

## One-line reasons

| reason | meaning |
| --- | --- |
| `credentials_missing` | one of `YT_CLIENT_ID` / `YT_CLIENT_SECRET` / `YT_REFRESH_TOKEN` is unset |
| `refresh_failed` | `invalid_grant` (revoked/expired token) or `invalid_client` |
| `master_missing` | the package points at a file that is not there |
| `processing_failed` / `processing_timeout` | YouTube rejected or never finished the master |
| `caption_upload_failed` | caption insert failed; video stays private |
| `playlist_not_found` | the playlist title does not exist; the detail lists what it saw |
| `privacy_flip_failed` | the video stayed private |
| `daily_api_budget_exhausted` | 9,000 units already spent today (Pacific) |
| `daily_insert_bucket_exhausted` | 95 uploads already made today (Pacific) |
| `upload_conflict` | a different master already has this episode's receipt |
