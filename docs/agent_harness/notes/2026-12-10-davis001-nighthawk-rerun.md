# Davis seq001 OIS rerun on the NightHawk checkout

The OIS controller ran with motion blur on VSLAM-LAB `feat/clid-nighthawk@c2fc0b1`. Lightning used `34b33cc` (DROID fnet) and `51fdd24` (PyCu LK). Each stereo backend executed once under the host SLAM lock. The comparable earlier smoke run is at `/mnt/share/local/eph/lightning/campaigns/davis001-motion-blur-backend-smoke`.

- Input: `/mnt/share/nas/eph/clid-v2-sequences/davis-120/davis-120_20261012_211856/davis-120_seq001_20261012_212026_874866`
- Coefficients: `/mnt/share/local/eph/VSLAM/clid_stereo_healthy_dev/davis-120_seq001_20261012_212026_874866_4df6e71c0564/coefficients`
- RAFT bundle re-imported with the updated common-timestamp code: `/mnt/share/local/eph/VSLAM/clid_stereo_healthy_dev/davis-120_seq001_20261012_212026_874866_4df6e71c0564/motion-flow/2b884fb5256ac252dfabd2849b4794ba090e02a7f434e61d17357335d8daece3/manifest.json`. All 848 field-file hashes matched the preceding bundle. Both cameras retain the same 424 timestamps.
- Flow-bounded cost profile: `/mnt/share/local/eph/lightning/campaigns/davis001-motion-blur-backend-smoke/caches/flow_smear/67948babc421ff7dc7a38024dbbff0fb6defbba9ae6f7e5b2ad80db77394ed61/profile.json`
- Fresh cost caches, commands, independent replay, run receipts and native result paths: `/mnt/share/local/eph/lightning/campaigns/davis001-nighthawk-ois-20261210-E116za`.
- [Interactive comparison](http://100.86.0.52:8512/) and [exportable metrics](/mnt/share/local/eph/lightning/campaigns/davis001-nighthawk-ois-20261210-E116za/report/metrics.csv).

The test fixed light at 50% and optimized exposure over 8 and 16 ms. Repository sources stayed at the recorded checkpoints. The isolated Pixi install retained the calibrated DROID fisheye and metric-scale patch and the pinned PyCu headless runtime. OIS used separate fresh schedules and native trajectories. The NightHawk controller, AE baselines and weight tuning were outside this rerun.

## DROID

The tracker exported 424 unique poses. The native SE(3) evaluation matched 423 poses to body odometry within 20 ms. Translation RMSE was 0.283220720 m (previous 0.283406718 m), with WRMSE 0.302212416 m. The schedule chose 8 ms on 369 frames and 16 ms on 55. All 423 transitions were independently replayed. 0 frame controls changed. 424/424 left PNGs and 424/424 right PNGs were byte-identical to the previous export.

Native result: `/mnt/share/local/eph/VSLAM/clid_stereo_healthy_dev/davis-120_seq001_20261012_212026_874866_4df6e71c0564/results/20261210_194400_027118_droidslam_stereo`.

## PyCu

The tracker exported 424 unique poses. The native SE(3) evaluation matched 423 poses to body odometry within 20 ms. Translation RMSE was 0.281433217 m (previous 0.281433217 m), with WRMSE 0.301046128 m. The schedule chose 8 ms on 424 frames and 16 ms on 0. All 423 transitions were independently replayed. 0 frame controls changed. 424/424 left PNGs and 424/424 right PNGs were byte-identical to the previous export.

Native result: `/mnt/share/local/eph/VSLAM/clid_stereo_healthy_dev/davis-120_seq001_20261012_212026_874866_4df6e71c0564/results/20261210_193308_376256_pycuvslam_stereo`.

One run on this grid checks repeatability. Demonstrating a controller benefit requires matched baseline runs. The reference is robot body odometry without a surveyed camera-frame transform.


## Clarification about the blur-cost comparison

Both the preceding motion-blur smoke test and this rerun already used the same bounded flow cost, B = r²/(1+r²), with r = v90 * exposure_seconds / 4 pixels, and lambda_B = 0.1. Their recorded hashes for motion_blur_cost.py, flow_cost_input.py and flow_profile.py are identical. Their recorded 424-element native-speed arrays are identical. Updating VSLAM-LAB from 0789f63 to c2fc0b1 changed the flow importer for common stereo timestamps but retained clid_renderer.py and clid_motion_blur.py. Therefore this experiment checks compatibility with the updated VSLAM pipeline. It does not measure the effect of replacing the earlier exposure-duration penalty with the bounded flow penalty. That comparison needs an explicit matched change of the B term with all other settings fixed.


The subsequent controlled comparison is complete. Its six oracle conditions and 21 baseline evaluations are recorded in /mnt/share/local/eph/lightning/campaigns/davis001-penalty-ablation-fW5CTB/metrics.csv. See [the published table](http://100.86.0.52:8512/penalty.html).
