# CLID shared incremental motion blur

The opt-in `--blur-manifest` argument on `clid-stereo prepare`, `run` and `demo`
uses one renderer for stereo export, AE50 feedback and Auto-Light candidate
metering. Lightning imports the same API. Physical exposure brightness is used
for all production outputs.

- [clid_renderer.py](../Utilities/clid_renderer.py): `CaptureRenderer`, native
  image/Bayer output, diagnostics, exact oracle-selected pixel verification.
- [clid_motion_blur.py](../Utilities/clid_motion_blur.py): CFA warping and the
  reviewed4ms-window/continuous exposure model,1..16ms.
- [clid_flow.py](../Utilities/clid_flow.py): verified stereo flow bundle and
  `python -m Utilities.clid_flow --help` importer for existing RAFT caches.

The model adds no smear at<=4ms because the coefficients are based on a4ms
capture. It cannot recover shorter-shutter sharpness.8/16ms use the existing
shifted-window construction; intermediate exposures mix normalized neighboring
anchors with squared-exposure weights. This is an approximate shutter model.

`--blur-diagnostics` additionally saves per-camera/per-timestamp quantitative NPZ
arrays and fixed-scale PNG previews under the prepared variant's `diagnostics/`.
Arrays include native-unit flow/speed, predicted smear, requested additional RMS,
applied CFA-warp RMS in raw pixels, fallback masks, actual BGR image difference
and coordinate/provenance metadata. Predictions are not physical blur measurements.
The diagnostic mode participates in variant identity and checksum validation.

Render-cache identity covers shared source/runtime, flow and coefficient data,
policy source, pairing/odometry, camera geometry and controls. Saved PNGs,
metadata, dense schedule and diagnostics are checksum-verified before reuse.
The importer converts cached displacements with actual timestamp intervals;
it does not run RAFT or coefficient inference. Missing/mismatched inputs fail.

If either camera drops a frame, import and render only the exact timestamps
present in both coefficient manifests. At least three matched pairs are needed.
Reference images and RAFT jobs must use that common stereo timeline, including
direct flow between the surviving frames across a gap. The importer divides each
displacement by its actual timestamp interval; it never assumes a fixed frame
rate or joins cached displacements from different intervals. Both original full
coefficient manifests remain checksum-bound to the bundle.

Complete data paths, CLI examples, diagnostic units and validation are documented
in the sibling Lightning checkout's
[shared renderer guide](../../lightning/docs/SHARED_BLUR_RENDERER.md).
Implementation is on `feat/clid-motion-blur`; use it with the matching Lightning motion-blur branch.
