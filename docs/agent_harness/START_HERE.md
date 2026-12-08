# Start here

This is the VSLAM-LAB agent entry point, modeled on Lightning's harness.
Operational guides remain in `docs/`; the harness stores current context,
durable decisions, deferred work, and dated evidence.

## Read and work

1. Read the root [AGENTS.md](../../AGENTS.md) and [L1 memory](L1.md).
2. Read the relevant [L2 memory](L2.md), linked note, operational guide, and
   source. Run `git status --short --branch`; verify the branch and checkpoint
   before editing. Memory records past observations, not guaranteed live state.
3. Preserve the user's branch and approval boundaries. `main` retains the older
   renderer; the combined features are on `feat/clid-nighthawk`. Follow the
   [sequential SLAM rule](../../AGENTS.md#hard-rule-sequential-slam-execution).
   Before experiments, verify absolute input/output paths, manifests, active
   processes, queues, and command flags. Show the complete formulation before
   changing optimization math.
4. Make the authorized change and run checks appropriate to its risk. Automated
   tests, synthetic rendering, real inference, and native SLAM are different
   levels of evidence; state which actually ran.
5. Write a dated note, update durable decisions or deferred work in L2, and
   refresh L1 if the working state or next step changed. Ask separately before
   committing or pushing; do not infer approval for another merge target.

## Memory layers

| Layer | Purpose | Update when |
| --- | --- | --- |
| [L1.md](L1.md) | Short current state, constraints, open issue, and next action | The working state changes |
| [L2.md](L2.md) | Durable decisions, rationale, contracts, and deferred work | A decision or revisit condition changes |
| [notes/](notes/) | Dated investigation/change evidence and validation limits | A meaningful task or investigation ends |

L1 links to details instead of becoming a transcript. L2 retains the reason for
a decision and links to its evidence. Supersede an old decision explicitly;
keep dated evidence as history rather than rewriting an old result as current.

## Where to go

| Need | Source |
| --- | --- |
| Resume the branch review, dropped-frame fix, or harness setup | [Initial handoff](notes/2026-12-08-harness-and-clid-handoff.md) |
| Understand project structure and sequence-target CLI conventions | [CLAUDE.md](../../CLAUDE.md) |
| Prepare CLID coefficients, stereo images, or AE controls | [CLID relighting guide](../CLIDRelighting.md), [pipeline](../../Utilities/clid_stereo_pipeline.py) |
| Inspect shared rendering and motion blur | [Renderer contract](../CLID_RENDERER_CONTRACT.md), [motion-blur guide](../CLIDMotionBlur.md), [renderer](../../Utilities/clid_renderer.py) |
| Inspect NightHawk control, scoring, and replay | [NightHawk guide](../CLID_NIGHTHAWK.md), [policy config](../../configs/clid_nighthawk.yaml) |
| Check dropped-frame pairing and optical-flow timing | [Flow importer](../../Utilities/clid_flow.py), [regressions](../../tests/test_clid_flow.py) |
| Run BorealHDR workflows | [BorealHDR guide](../BorealHDR.md) |
| Configure local runtime/model storage | [Shared runtime storage](../../README.md#shared-runtime-storage), [setup utility](../../Utilities/setup_shared_storage.py) |
| Coordinate changes consumed by Lightning | [Sibling harness](../../../lightning/docs/agent_harness/START_HERE.md); verify that checkout's current state separately |

## Focused checks

Run relevant modules from the repository root with the `vslamlab` environment.
For example:

```bash
pixi run -e vslamlab python -m unittest \
  tests.test_clid_flow tests.test_clid_renderer tests.test_clid_stereo_pipeline
```

The isolated NightHawk environment supplies the GP dependencies for its parity
test, not all stereo-pipeline integration dependencies:

```bash
.pixi/envs/clid-nighthawk/bin/python -B -m unittest \
  tests.test_clid_nighthawk.GPParityTests
```

Do not launch native SLAM merely to validate documentation or substitute a new
experiment for existing automated checks. The dated handoff records the exact
broader suite already run and its limits.

## Notes format

Use `notes/YYYY-MM-DD-short-topic.md`. Include task/date; verified facts and
source links; complete absolute data paths when relevant; changes; checks and
results; open/deferred issues with revisit triggers; and the next action.
Include equations and units when relevant. Record approvals with their actual
scope. Link to large artifacts instead of copying logs, and never save secrets.
