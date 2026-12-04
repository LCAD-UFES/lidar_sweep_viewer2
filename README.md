# lidar_sweep_viewer2 (`lsv2`)

Converts Waymo Open Dataset lidar sweeps into the video dataset that `LCAD-UFES/mae_st_lcad` trains on: each 20 s segment becomes short greyscale H.264 clips of the TOP lidar range image, all of the same number of frames (set in the job) and of the size the sweeps declare (2650x64 for Waymo). Every conversion also writes a report (PDF) stating exactly what was done: provenance, sensor and return, frame size, clip length, encoding, the range-to-grey formula and which segment produced which clip. It replaces the first-generation pipeline `LCAD-UFES/lidar_sweep_viewer` ("lsv1"), whose grey mapping it keeps. `CONTRIBUTING.md` covers the internals; `DESIGN.md` is the design record.

## What you need

- Linux x86_64 or aarch64, no sudo. Everything installs into a conda environment, or runs from the self-contained executable.
- Access to the input segments through one of the sources in "Input datasets". Today that means a Google account that has accepted the Waymo Open Dataset license (https://waymo.com/open) and the credentials file it produces.
- Disk for the cache: one segment is 150-190 MB in the format `lsv2` reads; the budget you set bounds the total.

## Install

```sh
cd lidar_sweep_viewer2/_install
./conda.sh deps.linux-x86_64.tsv     # menu; --dry-run prints every command, --yes installs directly
conda activate lsv2
```

`_install/conda.sh` contains no package list: it reads a manifest, `_install/deps.<host>.tsv`, which pins every package and says why. A new machine gets a new manifest (copy `deps.linux-x86_64.tsv`, edit the `#!target` line and the rows that differ), never an edited script. `_install/README.md` explains the manifest.

Developer install into an existing environment that already has ffmpeg (libx264), numpy, pyarrow, av and google-cloud-storage:

```sh
pip install -e .
python -m unittest discover -s tests -v
```

### Self-contained executable

`_bundle/build.sh` builds a single ~190 MB file, `build/dist/lsv2` (or `<dir>/dist/lsv2` when a directory is given), with Python, every library and `ffmpeg` inside (PyInstaller; `pyinstaller` is an optional row of the manifest). It runs on the platform it was built on with no conda, no PATH and no installation, and it produces the same clips as the environment install. Copy that one file wherever you like; in every command below, `lsv2` then means its path, or put it on your PATH. Credentials are still yours to supply, and the executable does not include `gcloud` (see "Credentials").

# Input datasets

`lsv2` does not know where segments come from. Between the job file and the processing pipeline sits a *source*: a module that answers three questions for a segment id: "where is it and how big is it", "fetch it into the cache", and "let me read it in place" (so that `plan` can scan every sweep without downloading the segment). Everything downstream (planning, the cache budget, the workers, the encoder) only ever sees the cache directory: a segment file that is complete there is ready to process, whatever put it there. This is what makes sources interchangeable. The job's `source.type` selects the module, and the rest of `source` is that module's own configuration.

`plan` uses the source to resolve every segment before anything is downloaded, and reads in place only the timestamp and declared size of every sweep (a few kB per segment, ~2.5 s of HTTP latency, 16 segments at a time). That is how it reports exact byte sizes, frame counts and cache fitting, and how it guarantees that every frame of the job has the same size. `run` uses it to fetch segments into the cache, one at a time by default, as the budget allows. A source never writes outside the cache directory and never deletes anything; deletion is the pipeline's decision, and it only deletes files it fetched itself.

One source exists today, `gcs`. Others (a local mirror, an offline cache-only mode, Perception v1 tfrecords) are additions to `lsv2/source/`, described in `CONTRIBUTING.md`; they would not change the job file beyond the `source` object.

## Source `gcs`: the Waymo Open Dataset bucket

Downloads, at run time, the Perception v2 `lidar` parquet of each segment from Google Cloud Storage, using credentials you provide.

```json
"source": {"type": "gcs", "bucket": "waymo_open_dataset_v_2_0_1", "credentials": "~/.config/gcloud/application_default_credentials.json"}
```

| key | meaning |
|---|---|
| `type` | `gcs` |
| `bucket` | the bucket name; default `waymo_open_dataset_v_2_0_1` (Perception v2.0.1) |
| `component` | the v2 component to fetch; default `lidar`, the only one `lsv2` reads |
| `credentials` | path to the credentials JSON (required) |

**Credentials.** `lsv2` never logs in by itself; it only consumes a credentials file. Produce it once, on any machine, with the account that holds the Waymo license. The conda environment brings `gcloud` through the manifest; with the executable, install the Google Cloud CLI by any means or produce the file on another machine and copy it over:

```sh
gcloud auth application-default login     # gcloud comes with the manifest (google-cloud-sdk)
```

This writes `~/.config/gcloud/application_default_credentials.json`; the "quota project" warning is harmless for reading. A service-account JSON works the same way if that account was granted access. Keep the file out of the repository and out of the job file; the job only carries its path.

**Where files are found.** The source looks for `<folder>/<component>/<segment>.parquet` under the bucket's `training`, `validation` and `testing` folders, in that order. Those folders are the official benchmark split, which `lsv2` does not use for anything: the folder is only where the file lives, and the resolved object path goes into `index.csv` as provenance.

**About file sizes.** The Waymo download page quotes ~1 GB per segment: that is Perception v1, one tfrecord holding the 5 lidars, the 5 camera JPEG streams and the labels. `lsv2` reads Perception v2, the same data re-exported as one parquet file per component and segment, and fetches only the `lidar` component, which is 150-190 MB per segment. The TOP range image is identical in both, which the validation against lsv1 output (produced from v1) confirmed bit-exact.

**Files already in the cache.** If `cache_dir` already holds `<segment>.parquet` with the exact size the bucket reports (from an earlier run, a copy from another machine), `plan` marks the segment `cached` and `run` processes it without downloading and never deletes it. The bucket is still consulted for sizes and frame counts, so credentials are still required.

# Run

Provided you already have a .json file describing a conversion job, you can proceed to execute this job with the `lsv2` command. First, activate your prepared conda environment. If you prefer the built executable, skip this step and read `lsv2` below as the path to that file (for example `./build/dist/lsv2`), unless you put it on your PATH.

```sh
conda activate lsv2
```

Next, instruct lsv2 to plan out the conversion from your job file.

```sh
lsv2 plan job.json -o plan.json    # resolves every segment at the source (exact sizes, frame counts); downloads nothing
```


This resolves the declarative job file into a plan the run step executes, saved as `plan.json`, and prints it: exact sizes, frame counts, frame size and rate, how many downloads fit the cache and the time estimate. Nothing is downloaded and nothing is asked. `plan` refuses the whole job, and writes no plan, when the sweeps of the selected segments do not all declare the same size (frames of different sizes cannot share a model's tubelets): it names each offending segment and its offending sweeps, numbered in time order. It also refuses a job without `clip_frames`, and says how many sweeps the segments have (minimum and maximum) to help choose one. It warns, without refusing, when a segment has missing sweeps (an interval over 1.5x its median), since frames are then not evenly spaced in time. Review it, then run it; `run` prints the plan again and asks for confirmation once.

```sh
lsv2 run plan.json                 # prints the plan, asks once, runs; --yes skips the question (tmux)
```

## How to write a job file

`jobs/example.json` shows every key, on the 8 segments of `jobs/segments.txt`. Paths may use `~` and `$VARS`; relative paths are relative to the job file. Keys:

| key | meaning |
|---|---|
| `segments` | list of Waymo segment ids, or a path to a text file with one id per line (`jobs/segments.txt`) |
| `cache_dir`, `cache_budget_bytes` | where segments wait for processing, and the most bytes `lsv2` may download into it at once |
| `source` | see "Input datasets" |
| `provenance` | required: where the dataset comes from, for the report (for Waymo: the dataset name and version, its URL and the bucket) |
| `machine` | optional: a nickname of the machine that converts, for the report; left blank when absent |
| `output_dir` | every conversion writes into its own folder inside it, `[<prefix>_]<timestamp>` (the time `plan` ran), holding the clips, the report `<folder name>.pdf`, `index.csv` and `state/` |
| `cpu_workers`, `memory_budget_bytes` | processing workers; the memory budget divided by the measured peak per worker caps the count. `0` = no memory cap |
| `gpu_budget` | must be `0`: no stage uses a GPU, and workers run with the GPU hidden |
| `profile` | `lossless` (default) or `lsv1-compat`, see "Encoding profiles" |
| `download_parallel` | concurrent downloads (default 1; one stream already saturates a home link) |
| `clip_frames` | required: the number of sweeps in every clip. Every clip has exactly that many; each segment's trailing remainder is dropped. Longer clips are how a downstream model gets room to sample shorter windows |
| `fps` | the frame rate written in the video metadata; it changes nothing in the frames, which are consecutive sweeps whatever the rate. Optional: without it `lsv2` uses the sweep rate measured from the timestamps, rounded to 0.01, else 10 with a warning. The sweep rate itself is reported separately and nothing in the job changes it |
| (frame size) | not a key: it is what the sweeps declare, and `plan` checks that all of them agree. The grey mapping is not a job key either: it is the formula `GREY` in `lsv2/render.py` (see "Grey mapping and report") |
| `prefix` | names the conversion folder and is prepended to every video name: for instance, `train` gives `train_<timestamp>/train_<segment>_<clip>.mp4`. Default empty |


`run` downloads the first segment alone, then keeps one download in flight while workers process what has arrived; a download starts only when its size fits the free cache budget, and a segment is deleted from the cache as soon as its clips are written (only if `lsv2` downloaded it). After the first segment the plan is re-printed with measured throughput, seconds per segment, peak worker memory and bytes per clip. The run is resumable: `state/<segment>.json` records every step, and a restarted `run` of the same `plan.json` continues in the same folder and skips finished segments; a new `plan` starts a new folder. For long runs use `tmux` and `tee`.

Typical numbers on a 10 MB/s link: 17 s to download and 7 s to process one segment, so the run is download-bound and one or two workers are enough; peak worker memory is about 600 MB.

## Output contract

Everything goes to `<output_dir>/[<prefix>_]<timestamp>/`:

- `[<prefix>_]<segment_id>_<clip>.mp4`: `clip_frames` consecutive sweeps of the segment in time order, grey, of the size the sweeps declare (2650x64 for Waymo), tagged with `fps`. The trailing partial clip of a segment is dropped (with 20-frame clips, a 198-frame segment gives 9 clips and 18 frames lost).
- `<folder name>.pdf`, e.g. `train_20261129-173056.pdf`: the conversion report, see "Grey mapping and report". Its LaTeX source is compiled in a scratch folder and not delivered; only without `tectonic`, or if it fails, is `<folder name>.tex` written instead, so the report can still be compiled.
- `segments_clips.csv`: the report's segment table as data, one row per clip, in conversion order and clip order. The first two columns, `segment_url` (the segment's object at the source, e.g. `gs://…/training/lidar/<id>.parquet`) and `clip_path` (relative to the CSV's folder), give `{segment URL: [clip paths]}` by grouping rows on the first column; then `segment_number, segment_id, segment_sweeps, segment_length_seconds, segment_sweep_rate_hz, segment_clips, segment_dropped_sweeps, clip_number, clip_start_frame` and the four errors of `index.csv`. A segment without clips has no row.
- `index.csv`: `video, segment, source, clip, start_seconds, first_timestamp_micros, last_timestamp_micros, profile, luma_max_error, luma_mean_error, rgb_max_error, rgb_mean_error`, one row per clip; `start_seconds` is the clip's start after the first sweep of its segment; the errors compare the decoded clip with what was encoded (luma against the grey levels, RGB against the profile's formula).
- `state/`: one JSON per segment (status, sizes, timings, clip sizes, errors, the pixel counts behind the report's histograms). Safe to delete after the run, but a resumed run needs it to rebuild the report.

`lsv2` makes no train/val/test split and writes no `train.csv`: that is the ML side's job (`mae_st_lcad` builds its csvs, format `absolute_path label`, from a folder of videos). A split is one job per slice with disjoint segments and a distinguishing `prefix`; each slice gets its own folder.

## Encoding profiles

| profile | ffmpeg | what the decoder sees |
|---|---|---|
| `lossless` | `libx264 -qp 0 -pix_fmt gray` | exactly the rendered grey values (measured per clip); PyAV's `rgb24` conversion returns R=G=B=Y with zero error. ~1.2 MB per 22-frame clip |
| `lsv1-compat` | `scale=in_range=full:out_range=full,setrange=limited`, `libx264 -crf 23 -g <clip_frames> -pix_fmt yuv420p` | a file like the lsv1 reference videos: lossy (crf 23), grey values stored raw in luma with no range flag, same x264 settings (keyint = clip length, bframes 3, ref 3). ~0.77 MB per 22-frame clip, the same as the reference |

The lsv1 reference videos carry the grey values raw in luma but no range flag, so a decoder that converts to RGB (as MAE-ST's PyAV path does) expands 16..235 to 0..255 and shifts values by up to 20 levels. `lsv1-compat` reproduces the file, and therefore that behaviour; `lossless` is tagged full range and comes through unchanged. Training on `lossless` therefore changes the input distribution relative to a run on lsv1 data. Choose knowingly.

## Grey mapping and report

The range-to-grey mapping is written once, as `GREY` at the top of `lsv2/render.py`, in a small expression language: Python expression syntax restricted to numbers, named constants, arithmetic, one comparison, `a if condition else b` and a fixed list of functions (`floor`, `clamp`, `min`, `max`, `abs`, `sqrt`, `exp`, `log`), each line documented. That text is what converts every pixel (evaluated in float32, in the order written) and also what the report typesets, so the report cannot show a formula other than the one used. Today it is `g = 0` for `r < 0` (no return), else `clamp(floor(255 - 256 r / 75), 0, 255)`. Anything outside the language is refused when lsv2 starts.

The report is `lsv2/report_template.tex` with every placeholder filled in and compiled by `tectonic`. Each placeholder has one name, the same as the job key or plan attribute it shows; `lsv2/fields.py` declares them all, and a template using an undeclared name (or missing a declared one) stops the report. Every value in it is computed by `lsv2`; the template holds fixed labels only. It states: the conversion (folder name, machine, start, end, duration); the provenance, sensor, field read, frame size, clip length, LiDAR sweep rate (measured), clip frame rate, encoding and profile; the range-to-grey formula with its variables, constants and thresholds computed from the formula as executed; the grey-level-to-image formula of the profile (what an RGB reader gets back: the identity when lossless); the levels check, informational only (all 256 grey levels through this machine's encoder and decoder compared with the formula, plus the conversion error of the clips, decoded against encoded, and a one-line result: conversion loss measured zero or non-zero); all of that on the first page; then, side by side, two histograms in relative frequency over every pixel of the clips (dropped sweeps not counted): the range read, in 0.25 m bins, with one more bin right of the last for the pixels without a return (which become black, like ranges past the grey scale), and the grey levels decoded from the clips, one bin per level; and the segments in conversion order (folder, sweeps, length, sweep rate, clips, dropped sweeps), each heading a sub-table of its clips numbered from 1: exact file name, start (in frames after the segment's first sweep: 0, `clip_frames`, ...), and max and mean of |ΔY| (decoded luma minus g) and |ΔRGB| (decoded R, G, B minus v). URLs in the text, such as those in `provenance`, are clickable links.

> **Provenance.** The mapping comes from lsv1 (`utils.cpp::normalizar`, `meters = 75`), which computed `trunc(255 - range * 100 / resolution)` with `resolution = 75 * 100 / 256` in float32. `lsv2` evaluates the algebraically identical `floor(255 - 256 r / 75)`; in float32 the two orders of operations give a different grey level at 21 of the 1.1 billion float32 values of r between 0 and 80 m, each a single value within 3 µm of a level boundary (measured 2026-11-29). The video settings of `lsv1-compat` come from forensics of the lsv1 reference videos, whose source segment is unknown. Details in `CONTRIBUTING.md`.
