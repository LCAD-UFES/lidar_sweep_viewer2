import json, os
from dataclasses import dataclass
from typing import cast
from .encoder import PROFILES
from .jsonio import from_dict

FALLBACK_FPS = 10.0                  # video frame rate when neither the job nor the dataset declares one and the sweeps cannot be timed
INITIAL_THROUGHPUT = 10.5e6          # B/s, a typical home link; replaced by calibration after the first segment
INITIAL_SECONDS_PER_SEGMENT = 10.0   # guess; replaced by calibration
INITIAL_WORKER_BYTES = float(1 << 30)   # conservative; replaced by measured max RSS
INITIAL_BYTES_PER_PIXEL: dict[str, float] = {"lossless": 1.2e6 / (22 * 64 * 2650), "lsv1-compat": 0.77e6 / (22 * 64 * 2650)}   # DESIGN.md "Encoding facts" (22-frame 64x2650 clips); replaced by calibration

@dataclass
class Job:
    segments: list[str]
    cache_dir: str
    cache_budget_bytes: int
    output_dir: str
    source: dict[str, str]
    provenance: str                  # required: where the dataset comes from (URL, bucket); shown in the report
    cpu_workers: int = 1
    memory_budget_bytes: int = 0
    gpu_budget: int = 0
    profile: str = "lossless"
    download_parallel: int = 1
    clip_frames: int | None = None   # required; None only so that plan can refuse it with the segments' lengths (planner.py)
    fps: float | None = None         # video metadata only; None: what the dataset declares, else the sweeps' measured rate (planner.py)
    machine: str | None = None       # nickname of the machine that converts; shown in the report (blank if absent)
    prefix: str = ""                 # names the run folder <output_dir>/[<prefix>_]<timestamp> and prefixes every video name

def _abspath(p: str, base: str) -> str: return os.path.abspath(os.path.join(base, os.path.expanduser(os.path.expandvars(p))))   # relative to the job file

def load_job(path: str) -> Job:
    with open(path) as f: raw = cast(object, json.load(f))
    if not isinstance(raw, dict): raise ValueError(f"{path}: the job file must hold a JSON object")
    raw = cast(dict[object, object], raw)
    base = os.path.dirname(os.path.abspath(path))
    segments = raw.get("segments")
    if isinstance(segments, str):
        with open(_abspath(segments, base)) as f: raw["segments"] = [l.strip() for l in f if l.strip() and not l.startswith("#")]
    job = from_dict(Job, raw, path)
    job.cache_dir, job.output_dir = _abspath(job.cache_dir, base), _abspath(job.output_dir, base)
    if "credentials" in job.source: job.source["credentials"] = _abspath(job.source["credentials"], base)
    if job.gpu_budget != 0: raise ValueError("gpu_budget must be 0: no stage uses a GPU")
    if job.profile not in PROFILES: raise ValueError(f"profile must be one of {sorted(PROFILES)}")
    if job.cpu_workers < 1 or job.download_parallel < 1: raise ValueError("cpu_workers and download_parallel must be >= 1")
    if job.clip_frames is not None and job.clip_frames < 1: raise ValueError("clip_frames must be >= 1")
    if job.fps is not None and job.fps <= 0: raise ValueError("fps must be > 0")
    if "/" in job.prefix or " " in job.prefix: raise ValueError("prefix must not contain '/' or spaces")
    if not job.provenance.strip(): raise ValueError("provenance must not be empty")
    if not job.segments: raise ValueError("segments is empty")
    if len(set(job.segments)) != len(job.segments): raise ValueError("segments has duplicates")
    return job
