# Face Recognition Quality Implementation Plan

> **For agentic workers:** Use systematic debugging before implementing a change. Treat every threshold and gallery change as a separate hypothesis and measure it on held-out frames.

**Goal:** Collect human corrections on real frames and promote a better face gallery only after a held-out evaluation shows a benefit without more false accepts.

**Current path:** `Processor._analyze_image` runs face recognition only after the VLM labels a frame `person`. `FaceRecognizer` chooses the largest detected face, queries one nearest reference in Chroma, accepts similarity above the high threshold, asks the VLM in the gray zone, and returns unknown below the low threshold. Startup indexing silently skips photos with no detected face apart from a warning.

**Data constraint:** A few gallery photos and one successful live example cannot establish real-world false rejection or false acceptance rates. Do not tune thresholds on references that are also query frames.

## Task 1: Preserve and audit the current gallery

- [ ] Back up the original gallery privately; identify every file skipped by the detector and visually inspect it without assigning an identity from its folder alone.
- [ ] Keep skipped originals immutable. Exclude unusable files from candidate galleries; add a corrected crop or replacement only after a human confirms the actual person.

## Task 2: Collect human labels in Telegram

- [ ] Add callback buttons to the original Telegram photo/document notification: `Верно`, `Другой человек`, `Незнакомый`.
- [ ] Persist an opaque callback token before sending. Bind one or more Telegram message IDs after confirmed send. Validate callback token, configured group chat ID, message ID, and expiry before acting. All members of that private group may review; record the reviewer user ID and time.
- [ ] Present an indexed choice of existing gallery identities for `Другой человек`. Store current labels and an append-only history of corrections in SQLite keyed by event key; keep predicted identity only as prediction. Offer `Лица не видно` separately from `Незнакомый`, and never interpret an absent prediction as confirmation of an unknown person. On callback, copy the labeled frame and result into separate private bounded storage independent of the 30-day delivery archive.
- [ ] Poll `callback_query` updates in the existing gateway process only, with a durable offset. Do not start a competing webhook or second poller. Answer callbacks and never log the bot URL or token.

## Task 3: Daily review selection

- [ ] In the gateway's configured local timezone, select at most a few unlabeled person frames per day from the delivery archive. Reject no-face, small, dark/overexposed, blurry, and near-duplicate frames; use selection only to ask a human, never as an automatic identity label.
- [ ] Send at most one reminder per event, with the same feedback token and a newly bound message ID. Persist the selection date so restarts do not resend the batch. Do nothing when there are no eligible frames.

## Task 4: Weekly offline evaluation and candidate gallery

- [ ] Read only human-labeled samples from private learning storage. Partition by event/day so candidate references, threshold calibration, and validation contain disjoint days and no near duplicates.
- [ ] Build candidate gallery in a versioned directory by copying the active gallery and adding only confirmed known, quality-checked frames. Keep unknown labels as evaluation negatives. Enforce a bounded sample and gallery size and a minimum free-space reserve.
- [ ] Measure known-person false rejects and unknown/wrong-person false accepts on held-out samples. Calibrate any candidate threshold on calibration data only; keep production thresholds when evidence is insufficient.
- [ ] No-op if the sample lacks enough known and unknown labels across days, candidate recall does not improve, or false accepts increase. Save a bounded private report containing counts and opaque sample IDs, not images or names.
- [ ] Switch the Compose gallery bind mount to the verified version and restart YAIC through its systemd unit. YAIC builds its index before MQTT connects; no requests are processed during the rebuild. Verify health and index contents before marking the version active. On failure restore both the previous gallery mount and index through a second restart.

## Evidence and tests

- [ ] Test callback authorization, binding races, retries, idempotency, exact event linkage, rejected/unknown labels, daily quality/dedup limits, and bounded storage.
- [ ] Test train/calibration/validation separation, insufficient-data no-op, false-acceptance guard, candidate failure, promotion rollback, and startup ordering.
- [ ] Run the relevant full suites and offline image/container smoke tests. Do not send arbitrary Telegram test messages.

## Original diagnostic baseline

The first archive release preserves exact sent frames and YAIC results after Telegram accepts the notification. Before this change, the gateway did not retain delivered images. The current gallery includes files that InsightFace cannot detect; the model skips them at startup. Its existing in-place `reindex` API is unsafe for concurrent candidate promotion, so the weekly workflow must use an offline candidate and restart boundary.

## Historical evaluation sequence

- [ ] Collect exact input frames and the corresponding output fields (`source`, `event_id`, `label`, `person.identity`, `identity_stage`, `identity_confidence`, and analysis error) from the private runtime archive. Keep images and names outside Git.
- [ ] Label each frame with the actual person or `unknown`, whether any face is visible, and which visible person should be recognized when there are several. User confirmation is required for ambiguous identities.
- [ ] Split by capture event or session, keeping near-duplicate frames together; exclude frames already used as gallery references from evaluation.
- [ ] Count false rejects and false accepts separately. Report their denominators and a small confusion table by stage (`no_face`, `embedding`, `llm`) and by camera conditions.

## Task 2: Trace each failure to its stage

- [ ] For a bounded sample of failed frames, record VLM `person` gating, detector face count and boxes, selected largest face, nearest reference identity and similarity, gray-zone VLM decision, and final result. Record only diagnostic numbers and opaque sample IDs in shared reports.
- [ ] Compare working and failed examples for pose, face size, blur, lighting, occlusion, multiple people, and gallery coverage.
- [ ] Inspect all gallery files skipped by startup indexing. Replace or crop unusable references privately and reindex only after confirming their labels; record the index count before and after.

## Task 3: Test one correction at a time

- [ ] State one hypothesis supported by Task 2, then create a failing regression test in `tests/test_face_recognition.py` or `tests/test_processor_face.py` before editing `yaic/face_recognition.py` or `yaic/processor.py`.
- [ ] Evaluate the proposed change against the held-out set, including known-person recall and unknown-person false accepts. Do not lower either similarity threshold solely because same-person reference pairs score low; do not treat a VLM-reported confidence as calibrated probability.
- [ ] Run `.venv/bin/python -m pytest`, review the diff, and compare the same evaluation set before and after. Deploy one reversible change only if the measured tradeoff is acceptable, preserving the prior image and index for rollback.

**Stop condition:** If there are no labeled unknown-person frames or no real failure frames, report that the false-acceptance tradeoff is unmeasured and keep the production recognition settings unchanged while collecting data.
