# Repository improvement plan

This is the rolling inventory for the 3-hour maintenance cycle. Each cycle
should finish one bounded item, verify it, and update this list rather than
repeatedly polishing one file.

## Current priorities

- [x] Make upload failures fail the workflow instead of producing a false green run.
- [x] Repair long-form thumbnail context handling and add regression tests.
- [x] Map and code the optional ComfyUI whiteboard provider behind configuration.
- [ ] Configure an approved GPU host and render the two-scene, 10-second whiteboard proof.
- [ ] Evaluate line-art conditioning and short AnimateDiff clips after the still proof.
- [ ] Separate the long-form pipeline orchestration in `main_long.py` into testable stages.
- [ ] Add fast unit tests for topic selection, script normalization, and upload error paths.
- [ ] Add lint/type-check configuration and run it in a lightweight CI job.
- [ ] Consolidate duplicated short-form and long-form YouTube credential/service setup.
- [ ] Audit external downloads and API calls for timeouts, status checks, and stable URLs.
- [ ] Document long-form local runs, outputs, resumption behavior, and OAuth scope limits.
- [ ] Review dependency pins and remove unused imports and dead helpers.
- [x] Publish through the Data API end to end: private insert, captions from the render's ASS, thumbnail, playlist, then public (`src/youtube_publish.py`).
- [ ] Expand the OAuth scope to `youtube.force-ssl` once the user consents; captions, playlist and the privacy flip are skipped until then.
- [ ] Keep the Studio browser route as a documented fallback only (`PUBLISH_RUNBOOK.md`).

## Coverage rotation

1. Correctness and failure truthfulness
2. Tests and static checks
3. Structure and duplication
4. Performance and workflow cost
5. Security and dependency hygiene
6. Documentation and operator experience
