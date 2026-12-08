# Shared CLID renderer contract

This page records the brightness-only contract established on 2026-11-30,
retained on `main`. The combined feature branch also provides the opt-in
[shared motion-blur renderer](CLIDMotionBlur.md). Check the current
[branch decision](agent_harness/L1.md) before changing either implementation.

The canonical brightness-only implementation is
[`Utilities/clid_renderer.py`](../Utilities/clid_renderer.py). The stereo pipeline
imports it directly; Lightning imports this same module from its configured
`--vslam-root`. No duplicated polynomial/display/rectification implementation is
used for prepared CLID oracle scoring.

Numerical operations are preserved from the previous native pipeline:

```text
float32 coefficient archive -> float16 quantization -> float32 arithmetic
q = interpolate(commanded light, calibrated power response)
linear = clip(2^EV * [A + qF + q(1-q)C1 + q(1-q)(2q-1)C2], 0, 1)
Bayer per-site calibrated response -> uint16 mosaic -> demosaic
gamma(1/2.2) -> rounded uint8 BGR -> calibrated stereo rectification
```

Full output is1280x800. Lightning explicitly uses INTER_AREA640x400 and
RGBfloat/255 for scoring. ORB rounds to uint8 before grayscale. Full-resolution
selected pixels are hashed independently of this scoring reduction.

`clid-stereo prepare/run/demo ... --oracle-pixel-receipt RECEIPT.json` verifies
all saved left PNGs against the oracle's full pixel hashes after rendering and
**before any SLAM launch**. Counts, ordering, timestamps, dimensions, renderer
source identity and pixels must match. Lightning's integrated OIS runner passes
this receipt automatically. Failures stop evaluation; no legacy fallback.
Native AE feedback continues to use the same shared Bayer synthesis as before.

Renderer source/camera-helper and runtime identities are included in variant
fingerprints. Extraction is numerically identical but variants get new identities
rather than silently mixing provenance. Existing outputs are not deleted.
Runtime version equality alone is not required by the pixel verifier: actual
pixel equality is enforced, allowing separately provisioned software environments.

Prepared exports and camera calibration must be available; Lightning never runs
coefficient inference. Old oracle D/M caches scored linear packed RGB and must
be rebuilt. Existing measured SLAM results remain historical observations; old
weight studies cannot silently become native-renderer studies.

2026-11-30 checks: five Davis001 frames x50states matched original cf12e9c native
pixels and matched across Lightning NumPy2.4.6 / VSLAM NumPy2.5.1, OpenCV5.0.0.
Additional real3frame cache/direct/replay/receipt check; no SLAM/tuning launched.
At that historical checkpoint, no motion-blur model was part of this module.
The opt-in feature extension is documented in the motion-blur guide above.
