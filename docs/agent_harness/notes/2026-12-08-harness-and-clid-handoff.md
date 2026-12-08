# 2026-12-08: establish the VSLAM-LAB harness and preserve CLID decisions

## Task and scope

The user requested a harness under `docs/` modeled on the sibling Lightning
repository: a startup guide, short L1 memory, durable L2 decisions, and dated
notes. This note also preserves the preceding CLID review, approved dropped-frame
fix, and feature-branch combination so another agent can resume from the files.

The initial harness request authorized documentation only. It did not authorize
a commit, push, main-branch merge, training run, SLAM run, or held-batch resumption.
The subsequent local commit approval is recorded below; future commits and
pushes require their own approval, as in Lightning's harness.

## Verified repository state

- Repository: `/home/yashturkar/Workspace/VSLAM-LAB`.
- Active branch before the harness commit: `feat/clid-nighthawk`; HEAD
  `0eb42bbc2e8283a38007fae08006d7ab837f618a`.
- `main`: `790dd7f30f3f6b8b26395ab83dfc95c4fb02fb85`. Its renderer Git blob is
  `4ba16f84f4d3de76c65e358141b88528e2dfc89c`.
- `feat/clid-motion-blur`: `0789f63a50872ccc7a87d010b56c2539cd65901e`.
  It is already an ancestor of the NightHawk branch. The ordered feature history
  is motion blur `1a0c156`, inference-launcher fix `0789f63`, NightHawk
  `401f9b0`, then the dropped-frame fix `0eb42bb`.
- The user approved combining the feature work while explicitly keeping `main`
  and its old renderer. The branch combination was already up to date; the
  dropped-frame changes were committed locally on NightHawk. No main merge or
  push was performed during this work.
- Before adding the harness, tracked files were clean. Existing untracked
  `/home/yashturkar/Workspace/VSLAM-LAB/CameraTrajectory.txt`,
  `/home/yashturkar/Workspace/VSLAM-LAB/KeyFrameTrajectory.txt`, and
  `/home/yashturkar/Workspace/VSLAM-LAB/Utilities/lightning.code-workspace`
  were preserved. Do not stage them implicitly.

These are observations from this date. Recheck `git status --short --branch` and
branch refs when starting another task.

## Decisions carried forward

1. Preserve the old renderer on `main`; feature work stays on
   `feat/clid-nighthawk` until the user explicitly approves otherwise.
2. Continue blur processing with exact matching stereo timestamps after either
   camera drops frames. Require three surviving pairs; retain both original
   full coefficient manifest hashes.
3. Flow reference controls, images, and RAFT jobs must describe that common
   timeline. For a consecutive surviving interval,
   `dt_s = (next_timestamp_ns - timestamp_ns) / 1e9` and
   `velocity_grid_px_s = forward_displacement_grid_px / dt_s`.
   The final frame uses `-backward_displacement_grid_px / dt_s`. This preserves
   a real gap's duration; it does not join flow fields from different intervals.
4. Preserve calibrated physical brightness, the shared native renderer,
   provenance checks, and the documented 4 ms source-blur approximation.
5. Keep native SLAM sequential across this machine. Existing unrelated runners
   may bypass the NightHawk supervisor, so check jobs and queues before launching.

[L2](../L2.md) owns the durable decision records and revisit triggers.

## Approved dropped-frame fix

Commit `0eb42bb` changes [the importer](../../../Utilities/clid_flow.py),
[its tests](../../../tests/test_clid_flow.py), and the
[motion-blur guide](../../CLIDMotionBlur.md).

- Validate each full coefficient timeline as strictly increasing integer
  timestamps; use the sorted left/right intersection for the bundle.
- Fail before creating output if fewer than three shared pairs remain or the
  reference controls do not have exactly that timeline.
- Allow a bundle to bind to an ordered subset of each original camera manifest.
  Keep source manifest hashes, side/calibration, native reference pixel hashes,
  cached flow input hashes, and requested-timestamp checks intact.
- Keep actual interval conversion and the final backward-flow sign unchanged.
- The separate Lightning function
  `/home/yashturkar/Workspace/lightning/scripts/ois_vslam_run.py::coefficient_info`
  still requires equal full camera timelines. The VSLAM fix does not claim to
  enable dropped-frame Lightning campaigns.

## Verified inference and scorer paths

These paths existed when this note was written. Inspect the current manifest
and runtime again before an experiment; do not assume an old path proves
compatibility with new inputs.

| Purpose | Full absolute path |
| --- | --- |
| Release manifest | `/mnt/share/nas/eph/clid-hdr-releases/clid-hdr-v634-release-2/manifest.json` |
| IllumiNet checkpoint | `/mnt/share/nas/eph/clid-hdr-releases/clid-hdr-v634-release-2/best.pt` |
| Installed release command | `/home/yashturkar/Workspace/VSLAM-LAB/.pixi/envs/clid-infer/bin/illuminet-clid-hdr-release` |
| Installed stereo entry point | `/home/yashturkar/Workspace/VSLAM-LAB/.pixi/envs/clid-infer/lib/python3.13/site-packages/scripts/infer_clid_hdr_release.py` |
| Installed per-camera inference | `/home/yashturkar/Workspace/VSLAM-LAB/.pixi/envs/clid-infer/lib/python3.13/site-packages/scripts/infer_clid_hdr_sequence.py` |
| Installed model architecture | `/home/yashturkar/Workspace/VSLAM-LAB/.pixi/envs/clid-infer/lib/python3.13/site-packages/clid/hdr/model.py` |
| NightHawk worker Python | `/home/yashturkar/Workspace/VSLAM-LAB/.pixi/envs/clid-nighthawk/bin/python` |
| R2D2 checkpoint | `/home/yashturkar/Workspace/r2d2/models/faster2d2_WASF_N16.pt` |

Release 2 selects V6.3.4 epoch 18, class
`HDRRelightingUNetV634ClippedConditioned`, one shared weight file, and separate
left/right calibrations. The manifest records checkpoint SHA-256
`799d36def084748bf335fe03432dbfd2f67895891e68a974c2e4baa0f725992c`.
This harness task checked the manifest, not a new full checkpoint digest.
Both [pixi.toml](../../../pixi.toml) and installed `direct_url.json` select
IllumiNet commit `c78d602923b1fe3fd1386fe8da716d96d41d6ab2`.

## Validation receipt

The following results come from the preceding review/fix in this conversation;
they are not new experiment results from creating the harness.

- Motion-blur commit `0789f63` was extracted to a temporary checkout and passed
  31 relevant tests independently of the NightHawk additions.
- Combined feature review: 59 relevant tests ran in `vslamlab`; 58 passed and the
  GP parity test was skipped there. GP parity passed separately in
  `clid-nighthawk` against `gp_minimize`.
- The review also exercised a real isolated CPU R2D2 worker with the existing
  checkpoint, synthetic numerical blur checks, a genuine synthetic RAFT import,
  supervisor/HTTP checks, and full-resolution synthetic blur plus NightHawk
  preparation, diagnostics, stereo-control matching, and cache reuse.
- After the dropped-frame fix: 64 tests ran, 63 passed, one GP-specific test was
  skipped in the native environment. The retained local receipt is
  `/tmp/vslamlab-dropped-frame-review-tests.log`; its tail was rechecked while
  writing this note. `/tmp` is transient; the summary here remains the durable
  receipt if that file disappears.
- Eight flow tests include synchronized and asymmetric camera timelines, actual
  0.1 s / 0.2 s intervals, expected grid velocities, final backward-flow sign,
  source/reference identity, cache reuse, malformed timestamps, insufficient
  pairs, and reordered controls.
- No real-sequence export, native SLAM run, or scientific quality comparison was
  performed in that review/fix. Passing unit and synthetic checks does not
  establish improved tracking or ambient recovery.

The combined test command was:

```bash
PYTHONDONTWRITEBYTECODE=1 .pixi/envs/vslamlab/bin/python -B -m unittest \
  tests.test_clid_flow tests.test_clid_renderer \
  tests.test_clid_stereo_pipeline tests.test_clid_auto_light \
  tests.test_clid_nighthawk tests.test_clid_nighthawk_safety \
  tests.test_clid_slam_guard tests.test_clid_relight \
  tests.test_clid_control_plot
```

## Open review finding

**P2: long NightHawk traces can break the utility chart.** The current
[HTML viewer](../../../Utilities/clid_nighthawk_plot.html) spreads up to three
values per frame into `Math.max(1e-5, ...vals)`. The preceding Node 22
reproduction succeeded at 40,000 rows and threw
`RangeError: Maximum call stack size exceeded` at 50,000 and 60,000 rows.
The precise threshold depends on the JavaScript engine. The utility chart fails
on each redraw; image rendering and control generation are unaffected.

The user approved the dropped-frame fix, not this separate chart change. Record
it as open until separately requested; a reduction or incremental maximum is
the proposed correction. Do not report it as fixed or silently merge into
`main` on the strength of the passing checks above.

## Harness changes and next action

The new structure follows
`/home/yashturkar/Workspace/lightning/docs/agent_harness/`: a root entry point,
[startup guide](../START_HERE.md), [L1](../L1.md), [L2](../L2.md), and dated notes.
It records VSLAM-specific decisions rather than copying Lightning's transient
campaign, viewer, or training state.

The root [Claude guide](../../../CLAUDE.md) and
[README](../../../README.md#agent-context) now direct agents to the harness.
The obsolete "no automated test suite" statement was corrected, and the
[renderer contract](../../CLID_RENDERER_CONTRACT.md) now labels its no-blur
statement as the historical brightness-only checkpoint retained on `main`.

Documentation validation completed:

- Checked seven Markdown files (the root harness, four harness documents, the
  Claude guide, and renderer contract): 78 local links and heading anchors
  resolve, and no trailing whitespace was found. Both new README entry links
  were checked separately. An independent read-only review checked all eight
  changed/new Markdown files and found no broken links or factual issues.
- Verified the documented `vslamlab` and `clid-nighthawk` Python paths and Pixi
  environments, unchanged `main` ref and renderer blob, and the feature ancestry.
- Three documented Bash command blocks passed syntax checks; their referenced
  test modules and Python runtimes exist. No command block was executed.
- `git diff --check` passed. The tracked diff contains only the Claude guide,
  README, and renderer-contract documentation; the new root harness and four
  files under `docs/agent_harness/` are untracked for review. The three unrelated
  pre-existing untracked outputs remain untouched.
- No runtime source changes, test reruns, experiments, jobs, service changes,
  staging, new commits, pushes, or merges were needed for this documentation task.

The completed harness was initially left uncommitted for review. The next agent
should begin at [START_HERE](../START_HERE.md), check current state, and preserve
`main`. Address another runtime issue only within the user's requested scope.

## Local harness commit approval

The user subsequently requested: "Add commit the harness (to feat/clid-nighthawk)".
This explicitly approves one local documentation commit on that branch. It does
not approve a push or merging into `main`.

The approved scope is exactly eight Markdown files: root `AGENTS.md`,
`CLAUDE.md`, `README.md`, `docs/CLID_RENDERER_CONTRACT.md`, and the four harness
files (`START_HERE.md`, `L1.md`, `L2.md`, and this note). L1 and L2 now record the
approval and distinguish the runtime checkpoint from the subsequent harness
commit. The three pre-existing trajectory/workspace outputs remain excluded.

The harness commit is a documentation-only child of runtime checkpoint
`0eb42bb`. Resolve its actual SHA from Git; do not infer it from the pre-commit
HEAD above. Markdown links/anchors, command syntax, whitespace, staged scope,
and branch preservation are checked before committing. Runtime tests do not
need rerunning for this documentation-only commit. Preserve `main` at `790dd7f`
and its renderer blob; publication requires separate approval.
