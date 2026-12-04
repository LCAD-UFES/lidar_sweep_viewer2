# lidar_sweep_viewer2: design record

Frozen on 2026-10-17, built on 2026-10-18. Scope changes are accepted only if they are corrective (the design is incoherent or infeasible at that point) and make delivery faster, or if they are very quick to implement and bring a substantive gain. Everything else is deferred. Changes accepted after the freeze are marked with their date.

## Goal

Produce the MAE-ST video dataset from Waymo Open Dataset segments, reproducibly, on any Linux machine with user-space installs only, replacing the first-generation pipeline `LCAD-UFES/lidar_sweep_viewer` ("lsv1"). The lsv1 repository is not modified; it is the historical reference. Its vendored `sapiens/` directory belongs to an earlier, unrelated experiment and is out of scope.

## Inputs: one JSON job file

All inputs live in a single JSON file the user writes; nothing is passed as loose CLI flags except file paths. Keys:

- `segments`: list of Waymo segment ids (provenance), or a path to a text file with one id per line
- `cache_dir`, `cache_budget_bytes`: the dataset entry point (may already hold segments) and the cap on what the pipeline downloads into it
- `source`: `{"type": "gcs", "bucket": ..., "component": ..., "credentials": "<path to a credentials json>"}`; other types plug in later. Credentials are always user-supplied; the tool never logs in
- `cpu_workers`, `memory_budget_bytes`, `gpu_budget` (must be 0; anything else is an error)
- `output_dir`: one flat folder of videos
- `profile`: `lossless` (default) or `lsv1-compat`
- `verify_lossless`: removed on 2026-11-29: every clip is decoded and its errors measured and reported, never used to stop a conversion
- `download_parallel`: default 1 (a single stream already saturates a typical home link)
- `clip_frames`, `fps` (added 2026-10-18 by request; changed 2026-11-29, see below): `clip_frames` required, `fps` optional; the compat profile's keyint follows the clip length
- `prefix` (added 2026-10-18 by request; changed 2026-11-29): names the conversion folder `<output_dir>/[<prefix>_]<timestamp>` and prefixes every video name

The package is `lsv2`; the CLI entry point is `lsv2`.

## Segment source (pluggable)

The pipeline never owns authentication or knows how segments arrive. The cache dir is the single entry point: a segment present and complete in the cache is ready, whatever put it there. Acquisition is a source module with a small interface used by the planner and the runner:

- `resolve(segment_id) -> (object, size)`: a provenance string and the exact byte size, used by `plan` for cache fitting and estimates
- `fetch(object, dst)`: makes the file complete in the cache, atomically
- `open(object, size)`: random-access read without fetching (replaced the optional `frames(object)` on 2026-11-29), so that `plan` scans every sweep

First and only module: runtime download from the Waymo GCS bucket, using a credentials file the user provides. The module boundary is designed so that future sources (local mirror, offline cache-only, other storage) plug in without touching planner, workers or encoder. Files already in the cache with the right size are used and never deleted; only files the pipeline fetched are deleted after processing.

## Commands

- `lsv2 plan job.json [-o plan.json]`: resolves each segment at the source (object, exact size, frame count), computes how many fit the cache, estimated output size and time. Time estimates are marked uncalibrated (initial throughput 10.5 MB/s, initial seconds per segment a guess) and the plan states plainly which resource bounds the run. Writes `plan.json`: the resolved job plus the per-segment table. Nothing is downloaded.
- `lsv2 run plan.json [--yes]`: prints the plan, asks for confirmation once (skipped by `--yes`), executes. After the first segment completes it re-prints the plan calibrated with measured throughput, processing time, peak worker memory and bytes per clip, and continues without a second confirmation. Resumable: per-segment state on disk; done segments are skipped on restart.

No split of any kind: lsv2 converts point clouds to grey images to MP4 and stops. A split is one job per slice with disjoint segments and a distinguishing prefix. The `training/validation/testing` folders of the Waymo bucket are only where the source finds a file; the resolved object path is recorded as provenance and means nothing else.

## Pipeline per segment (unit of work)

1. download the segment into the cache (first segment alone, then overlapped with processing; a download starts only when its exact size fits the free cache budget)
2. read the TOP lidar range image, first return, range channel, float32, for every frame; every sweep must have the size the plan recorded
3. render uint8 grey with the formula `GREY` (`lsv2/render.py`): `r < 0 -> 0`, else `floor(255 - 256 r / 75)`, clamped to [0, 255] (provenance: lsv1 `utils.cpp::normalizar`, `meters = 75`; see the change of 2026-11-29 below)
4. encode clips of `clip_frames` frames tagged with `fps`, at the size of the sweeps; drop the trailing partial clip
   - `lossless`: H.264 `-qp 0 -pix_fmt gray` (bit-exact through PyAV, measured per clip)
   - `lsv1-compat`: libx264 `-crf 23 -g <clip_frames> -pix_fmt yuv420p` with the grey values kept raw in luma (see "Encoding facts")
   - the encoder is written here; no external script is a dependency
5. delete the segment from the cache if the pipeline fetched it, which frees budget for the next download
6. append to `index.csv` in the conversion folder: video file, segment id, source object path, clip index, start in seconds after the segment's first sweep, first and last `timestamp_micros`, profile, decoded-vs-encoded errors (luma and RGB, max and mean);
7. at the end of `run` (and of every resumed `run`), write `segments_clips.csv` and the report `<run name>.pdf` (compiled from LaTeX in a scratch folder; the `.tex` is kept only when there is no PDF) (the run name is the conversion folder's, `[<prefix>_]<timestamp>`); videos are named `[<prefix>_]<segment_id>_<clip:03d>.mp4`

Out of scope: `train.csv`/`val.csv`/`test.csv`. That is the ML side's job (`LCAD-UFES/mae_st_lcad` builds its csvs in the `absolute_path label` format from a folder of videos). The output contract is a flat folder of videos plus the provenance index.

## Change of 2026-11-29 (corrective): frame size, clip length and rate come from the data and the job

The frame size was a constant (64x2650) checked against every sweep, so any other dataset or sensor would fail segment by segment; the next datasets are not 64x2650. The default of 22 frames per clip was inherited from the lsv1 reference videos and has no reason of its own in a converter. Decisions:

- Frame size is intrinsic to the data and not a job key. `plan` reads the timestamp and declared size of every TOP sweep of every segment (the key and shape columns only, through `Source.open`) and refuses the whole job if they are not all equal, naming each offending segment and its sweeps in time order: frames of different sizes would break the uniformity of the model's tubelets. `run` checks each sweep against the size recorded in the plan.
- `clip_frames` is required and has no default; a job without it is refused with the minimum and maximum sweep count (and span in seconds) of its segments. Every clip has exactly `clip_frames` frames. Windowing or temporal augmentation is the downstream model's job: it asks for longer clips and samples within them.
- `fps` is video metadata only; conversion ignores it. Precedence: the job's `fps`; else the sweep rate rounded to 0.01; else 10, with a warning (a video must carry a rate). The sweep rate is measured from the sweep timestamps (median interval) and no job key affects it; the report shows it apart from the video's frame rate. (Corrected the same day: a constant of 10 Hz quoted from the Waymo paper, briefly used as a "declared" rate, was removed: every value in the report must be obtainable by lsv2 alone.) `plan` warns about segments with missing sweeps (an interval over 1.5x the median). Measured on the 8 sample segments: 10.0012 Hz; segment `18403940760739364047_920_000_940_000` has a 300 ms gap.
- Every conversion writes into its own folder `<output_dir>/[<prefix>_]<timestamp of the plan>`; a resumed `run` of the same plan continues there. This replaces slices sharing one flat folder and one `index.csv`.
- Scanning is latency-bound: `Blob.open()` prefetches 40 MiB per seek (18.6 s per segment), plain HTTP range requests take ~2.5 s (9 requests), and `plan` looks at 16 segments at a time.

## Change of 2026-11-29 (by request): conversion report, formula language

- Every conversion writes a report: `lsv2/report_template.tex` filled in by `lsv2/report.py` and compiled by `tectonic` (one 6 MB binary on conda-forge for x86_64 and aarch64; it fetches the LaTeX files it needs on first use and caches them). Without `tectonic`, or if it fails, the `.tex` is still written and the run is not failed. The per-clip CSV complement is `index.csv`, which gains `start_seconds`.
- New job keys: `provenance` (required, no default; free text: dataset, version, URL, bucket) and `machine` (optional; blank in the report when absent).
- One name per value: `lsv2/fields.py` declares every report value with its origin (job key, plan attribute, or computed for the report) under the same name the template uses as a placeholder; the attributes are checked by introspection and the placeholders against the declarations, both ways.
- The grey mapping is written once, as text in a closed expression language (`GREY` in `lsv2/render.py`), and both executed and typeset from it, so the report cannot show another formula. The language is pointwise and closed (numbers, named constants, arithmetic, one comparison, conditional expressions, a fixed function table); algorithms (loops, state, neighbourhoods) are out of it by design, since they have no formula to show. The thresholds in the report are computed by bisection over the float32 values of the formula as executed.
- The executed form changed from lsv1's order of operations, `255 - r * 100 / (75 * 100 / 256)`, to `255 - 256 r / 75`, the form the formula is published in. Measured over all float32 values of r in [0, 80] m: the two differ at 21 values, by one grey level, each within 3 µm of a level boundary; both float32 forms lag the exact real-arithmetic step by a few µm at level boundaries. Judged negligible against the sensor's centimetre precision.
- Every value in the report is computed by lsv2; the template holds fixed labels only. Its sections: the conversion (name, machine, start, end, duration), the parameters (provenance, sensor, field, frame size, clip length, sweep rate, frame rate, encoding, profile), range to grey level (formula, variables, thresholds), grey level to image data (each profile carries a formula in the same language for what an RGB reader gets back: the identity for `lossless`; for `lsv1-compat` the limited-range expansion of ITU-R BT.601 with the truncation the decoder applies, `floor(255 (g - 16) / 219)` clamped, measured to match all 256 levels), level check, and the segments with a sub-table of their clips (exact file name, start, conversion errors).
- Levels check, informational only, for every profile (it never stops a conversion and no other check does; a failure is a warning and shows in the report): at the start of every run all 256 grey levels are encoded with the profile's pixel format and range without compression loss and decoded with the machine's ffmpeg and PyAV; luma must equal g and R, G, B must equal v of the profile's formula, exactly (both sides are integers, so no tolerance), and the formula's float32 evaluation is checked against rational arithmetic on the same 256 values. Then every clip is measured before vs after the decoder: decoded luma against g and decoded RGB against v, max and mean, in `index.csv` and the report; for a lossy profile that is the compression loss. `lsv1-compat` is kept working but no longer drives design decisions.

## Change of 2026-12-04 (by request): histograms in the report

- The first page holds everything up to the levels check and ends with a page break; the second page opens with two histograms side by side, then the segments table.
- Both are relative frequencies over the pixels of the clips (the dropped trailing sweeps are not counted), both over all pixels, so both describe the same pixels with the same denominator: the range read in bins of `RANGE_BIN` = 0.25 m plus one bin for the pixels without a return (r < 0), drawn right of the last range bin, apart and in its own colour since it is a category, not an interval (those pixels are black, like ranges past the grey scale); and the decoded luma, one bin per level 0..255, as a share of all pixels (no-return pixels are in level 0, as the formula maps them).
- Each worker records integer pixel counts in the segment's state file (`range_counts`, `no_return`, `grey_counts`); the report adds them across segments and divides by the total. Counts, not frequencies, are stored because only counts add up exactly across segments and resumed runs. State files written before this change load with empty counts.
- The plots are drawn by `pgfplots` inside the report's LaTeX, so they use the report's fonts and need nothing beyond `tectonic`.
- Same day, by request: the clips' start in the segment table is given in frames (sweeps before the clip in its segment, `clip number x clip_frames`) instead of seconds (seconds stay in `index.csv`); the parameters read "LiDAR sweep rate" and "Clip frame rate", the latter without its origin (the plan still prints it); only the PDF is delivered, the LaTeX being compiled in a scratch folder inside the run folder and kept as `<run name>.tex` only when no PDF could be made; the segment table is also delivered as `segments_clips.csv`, one row per clip, its first two columns segment URL and clip path (relative to the CSV), so that any language reads it as `{segment URL: [clip paths]}` by grouping on the first column. A flat CSV was chosen over JSON for that: it is read without a parser beyond CSV and stays a table for the other columns.

## Data source decision (resolved 2026-10-17)

Perception v2 parquet, `lidar` component per segment: `gs://waymo_open_dataset_v_2_0_1/<folder>/lidar/<id>.parquet`. Verified on segment `17993467596234560701_4940_000_4960_000`: rendering `range_image_return1[..., 0]` of `key.laser_name == 1` (TOP) with the lsv1 formula reproduces 16 lsv1 sample frames bit-exact. Facts measured on that file: 198 frames x 5 lasers = 990 rows, shape (64, 2650, 4), no-return value is exactly -1 (never -2), range max 74.995. Parquet reading needs pyarrow only (no pandas, no TensorFlow), so the pipeline is portable to aarch64. The v1 tfrecord fallback is dropped. Sizes: v2 lidar 134-191 MB per segment vs v1 800-1265 MB. Measured GCS throughput on a home link: ~10.5 MB/s, so ~17 s per segment.

lsv1 sample convention: `<id>_<k>.png` holds frames `16k .. 16k+15` stacked top to bottom, 64 rows each, pure grey. Source segment of the lsv1 reference videos (checked 2026-10-18): of the 8 sample segments the two with 199 frames were rendered and compared against frame 0 of the first reference video in every orientation; mean error 52-65 grey levels, i.e. a different scene. The source segment is not among the sample segments and the per-frame reproduction check is therefore not possible; documented in the README.

## Encoding facts (measured 2026-10-18)

The lsv1 reference mp4s store the grey values raw in luma (Y 0..245) with no range flag; ffmpeg 9 squeezes gray to 16..235 when converting to yuv420p unless told otherwise, so `lsv1-compat` is `scale=in_range=full:out_range=full,setrange=limited` + `-crf 23 -g <clip_frames>`, which gives the same x264 settings (keyint = clip length, bframes 3, ref 3), the same flags, MAE 2.9 vs source (crf noise) and ~770 kB per 22-frame clip like the reference. `setrange=unspecified` triggers the squeeze again. `lossless` is `-qp 0 -pix_fmt gray`: bit-exact through PyAV, including its rgb24 conversion (R=G=B=Y exactly), ~1.2 MB per clip. The lsv1 files, through PyAV rgb24, come out range-expanded by up to 20 levels: that is what MAE-ST actually trained on with lsv1 data.

Measured on the first end-to-end run (8 segments, 71 clips, 1 min 28 s): 7.7 s per segment of processing, ~600 MB peak per worker, 10.5 MB/s download. Download-bound, as predicted; one or two workers suffice.

Toolchain (all conda-forge, pinned in `_install/deps.linux-x86_64.tsv`): python 3.14, google-cloud-sdk, google-cloud-storage, pyarrow, numpy, pillow (tests only), ffmpeg 9 (gpl build, libx264), av, tmux, pyinstaller (bundle only). Credentials: a user ADC file from `gcloud auth application-default login`, consumed by `google-cloud-storage`; the client is created with a placeholder project because user ADC carries none.

## Validation (acceptance)

- unit test of the render formula on synthetic ranges (`tests/test_render.py`)
- encoder round trip: lossless bit-exact, compat keeps full range (`tests/test_encoder.py`)
- oracle: lsv1 sample PNGs against the v2 render, bit-exact (`tests/test_oracle.py`, needs the sample files; since 2026-11-29 a mismatch is possible at the 21 float32 ranges where the two orders of operations differ)
- empirical checks on the first real segment: invalid-pixel value, 64x2650 grid, orientation
- reproduction check against the lsv1 reference videos: not possible, their source segment is unknown
- first-run job: the 8 sample segments (`jobs/segments.txt`), the only ones with lsv1 output to compare against

## Deliverable

- pipeline package + CLI (`plan`, `run`), with the segment source as a separate module
- manifest-driven installer (same pattern as `_install/conda.sh` + `deps.<host>.tsv` in `LCAD-UFES/mae_st_lcad`, branch `installer`); the primary install path, also for aarch64
- a self-contained x86_64 executable (PyInstaller bundle with ffmpeg inside), built last, time-boxed; the user still supplies credentials (gcloud is not bundled). Built and verified on 2026-10-18: 191 MB, runs with no PATH, same clips as the environment install
- the segment list used for the first dataset (`jobs/segments.txt`) and a shipped example job (`jobs/example.json`)
- README (user manual) and CONTRIBUTING (code map, source interface, provenance and validation)

## Build-day order (as executed)

1. recon; identify the reference-video segment among the two 199-frame candidates (not found)
2. reader + render as package modules, unit test of the formula, oracle check from the package
3. encoder, both profiles, settled by measurement on real frames; provenance index
4. orchestrator (cache byte budget, worker pool, state, resume); `plan`
5. end-to-end runs on the 8 sample segments, both profiles; README; installer; bundle
