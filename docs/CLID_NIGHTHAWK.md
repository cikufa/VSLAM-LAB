# NightHawk CLID stereo baseline

Event-triggered R2D2 light/exposure control from [NightHawk](https://arxiv.org/abs/2506.06394),
ported from [published source a3f5994](https://github.com/droneslab/NH/tree/a3f599482633d445bdc094afda3dfa7a6395d1c7).
This is not Lightning's WRMSE/Optuna weight search. No power, smoothness, ORB,
extra motion-blur cost or continuously reoptimized per-frame policy is added.

## Install once

```bash
cd /home/yashturkar/Workspace/VSLAM-LAB
pixi install -e clid-nighthawk
```

The isolated worker contains Torch2.7.1+cu128, scikit-optimize0.10.2 and
scikit-learn1.6.1. Existing Pixi environments are not changed/reinstalled.
The worker uses an existing R2D2 checkout and pretrained model:

```text
/home/yashturkar/Workspace/r2d2
/home/yashturkar/Workspace/r2d2/models/faster2d2_WASF_N16.pt
```

Use `--nighthawk-r2d2-root` or `R2D2_ROOT` on another checkout. Optional
`--nighthawk-checkpoint`, `--nighthawk-python` and `--nighthawk-device cpu` override
assets/runtime. All actual code/checkpoint/runtime identities affect render reuse.
No ROS, camera SDK, LED serial driver or new model training is needed.

## Demo with the live browser plot

This complete example uses the already-prepared Davis005 source and its verified
stereo flow bundle. Change source/local-root/flow together for another sequence.
Do not reuse this flow manifest with another sequence.

```bash
cd /home/yashturkar/Workspace/VSLAM-LAB
NH_BAG=/mnt/share/nas/eph/clid-v2-sequences/davis-120/davis-120_20261012_211856/davis-120_seq005_20261012_213001_869413
NH_LOCAL=/mnt/share/local/eph/VSLAM/clid_stereo_healthy_dev
NH_FLOW=/mnt/share/local/eph/VSLAM/clid_stereo_healthy_dev/davis-120_seq005_20261012_213001_869413_57e7dfadc9ed/motion-flow/dfbed0ae8cf84d15efb4dbd3c399e8dab23fb9b0f6865894714d34c73d6292bc/manifest.json

pixi run -e vslamlab clid-stereo demo "$NH_BAG" \
  --local-root "$NH_LOCAL" \
  --nighthawk --nighthawk-config configs/clid_nighthawk.yaml \
  --nighthawk-r2d2-root /home/yashturkar/Workspace/r2d2 \
  --blur-manifest "$NH_FLOW" --slam orbslam3 --control-plot
```

`demo` prepares/reuses the complete frozen image/control variant, closes its
scorer worker, then starts native SLAM and prints a browser URL on Tailscale.
The native SLAM demo GUI still requires its usual graphical display. NightHawk's
browser plot does not need an X display. Use `run` for headless SLAM or `prepare`
instead of `demo` to produce controls/images WITHOUT launching SLAM.

The browser shows light%, equivalent exposure ms, current utility, held optimum,
running BO best and trigger floor; BO/trigger phase shading, selected-optimum
markers and a detailed event list. Scrub or replay saved decisions. During SLAM
the live cursor follows left PNG file opens—not confirmed tracking/processing.
The plot replays the saved causal controller trace; it does NOT run R2D2/BO
alongside native SLAM. No background worker is left sharing compute with SLAM.

To inspect a prepared variant separately, or watch trace rows as preparation
creates them, run this lightweight server (no model/render/SLAM):

```bash
pixi run -e vslamlab python Utilities/clid_nighthawk_plot.py /absolute/prepared/variant
```

It prints an available Tailscale URL. Its preparation cursor follows scored rows;
once prepared it watches file opens. Manual replay advances one sample/100ms;
the plotted x-axis retains actual timestamps.

## Exact policy and replay semantics

```text
U = mean(R2D2 repeatability) * mean(R2D2 reliability)^2   [dimensionless, maximize]
GP minimizes -U over physical exposure_ms[1,16] and commanded light[.1,1].
EV = log2(exposure_ms / 4), full range[-2,+2]; current calibrated gain stays fixed.

INITIALIZE -> OPTIMIZING -> select/apply best -> HOLD
HOLD leaves BOTH controls unchanged; the original utility-drop check may retrigger BO.
```

Defaults in [the policy config](../configs/clid_nighthawk.yaml) mirror the published
implementation:20max calls,5initial points, GP/Matern+EI, DeltaYStopper(.01,best5),
640x400 ImageNet-normalized RGB scoring,15%drop,500msmonitor and settling times.
Nominal required_warnings3 deliberately preserves the original counter behavior:
the trigger fires on the FIFTH consecutive violating CHECK, not the third.
The best utility remains the episode's observed optimum, not a rolling reference.
A fixed seed (default0, episode offset recorded) makes controls reproducible.

Probes consume successive recorded frames. After a command, wait500ms in sequence
timestamps, score a subsequent available left image, then propose the next setting.
Commands chosen after a frame affect only subsequent frames. Triggered episodes
start on the next monitor tick, as in the original timer loop. Every probing and
settling frame remains in the stereo stream. No future image, GT, SLAM metric or
multiple counterfactual candidates from one frozen image are used for decisions.
At EOF unfinished episodes are explicitly marked truncated, not converged.

This replay does not pause recorded robot motion or emulate wall-clock GPU/ROS
latency. Recorded-time settling/cadence is preserved. It is not a physical
stop-and-go robot experiment. Exposure/added blur retain the shared renderer's
existing4ms-source limitations; no separate NightHawk image synthesis exists.

## Rendering, provenance and output

The native vslamlab process renders the SAME calibrated rectified8bit BGR pixels
used by SLAM, with the common continuous flow blur if supplied. Only the left
image goes to the isolated scorer via lossless PNG IPC; its pixel hash must match.
The worker only performs fixed RGB resizing/normalization, R2D2 and BO—it never
renders coefficients. Freeze the applied setting before updating policy state,
so both stereo cameras always receive the same light/exposure.

Outputs remain under the chosen local VSLAM work directory:

```text
<sequence>_<source-key>/variants/<fingerprint>/dataset/<sequence>/
  rgb_0/, rgb_1/            actual native rendered images
  schedule.yaml            dense actual applied light/exposure_ev
  relight.csv              common applied controls/effective power
  nighthawk_trace.jsonl     per-frame utility, applied/next controls, phase, events
  relight.json             completed marker, model/code/runtime/config identities
```

The fingerprint covers native renderer/runtime/calibration/flow/coefficient data,
policy code, checkpoint bytes, R2D2 source, worker runtime/device and every policy
setting, including SciPy/joblib/threadpoolctl versions used by GP optimization.
Reuse verifies images, metadata, trace math, timestamps, next/applied
controls and scored-native-image pixel hashes. A partial/bad cache is not silently
labelled complete; rebuild removes the old completion marker before writing.
Source/model changes during either generation or cache verification are rejected.
Scoring failures are errors, not fabricated zero utility. Each worker request has
one 180-second deadline covering transmission and the complete response, including
large PNGs and partial lines. A failed request terminates/reaps the isolated worker
and stops its GP descendants; its channel is not reused. Whole variants are reused
across native repeats. Runtime/source changes select a new fingerprint; existing
frozen variants are not rewritten to masquerade as current-source results.

Direct NightHawk prepare/run/demo commands cooperate with the shared machine lock
`/mnt/share/local/eph/lightning/locks/slam.lock`. An outer Lightning supervisor is
recognized to avoid recursive lock deadlock; detached descendants are reaped before
release. Other external SLAM runners still need to cooperate. Never run SLAM in
parallel or resume a user-held batch without approval.

Lightning campaign/fourth-baseline/viewer/W&B registration is a separate next
integration step; this change provides the VSLAM standalone CLI and live plot.
