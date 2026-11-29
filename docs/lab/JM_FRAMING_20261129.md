# Framing-only candidate for LAB-JM — 2026-11-29

Code commit: 2ce8b0aa52c4bf039b8b97d9d1211e53ef5f65ef. Parent: 2afcb03983fb1717eca135bf541e2385ab8d7cc6 (verified ancestor).

The existing flat-framing filter now accepts an optional output aspect. The Stage default and other callers retain their old behavior. Only vertical Push, without letterbox treatment, fits the 9:16 crop before clamping its center. The review graph already shares the export graph. Only affected Push flat-frame caches change identity.

Reused references: G04 f819e7d, G05 e07970e (shot-local framing/movement), G10 custom POV sources; no old engine replacement.

Tests: 32 PASS on Mac (8.53 s), 32 PASS on Linux (9.62 s): test_push_crop_parity.py, test_single_shot_editor_isolation.py, test_stage_shot_continuity_isolation.py, test_flat_framing.py. Actual FFmpeg frames, tiny low-resolution clips, HTTP save/reload/isolation and native projection math; no complete project render or model inference.

A pre-existing failing test used two empty identical camera files; ingest deduplicated the second. The fixture now has distinct contents and ingest filenames, retaining all original assertions and source validation.

Montara candidate UI 44e8b38 / pin a95814f. Publication BLOCKED: existing LAB-JM worker cannot be closed through its operator IPC because the operator UID cannot traverse the root-only socket directory. No permission relaxation, forced worker stop, ledger edits or live Engine change. Previous JM deployment remains intact. Re-open deployment only after an authenticated Owner close is confirmed by the broker.
