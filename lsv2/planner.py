import json, os, statistics, time
from collections import Counter
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import cast
from .config import Job, FALLBACK_FPS, INITIAL_THROUGHPUT, INITIAL_SECONDS_PER_SEGMENT, INITIAL_WORKER_BYTES, INITIAL_BYTES_PER_PIXEL
from .source import Source, make_source, cache_path, available
from .reader import DECLARED_HZ, Sweep, scan
from .jsonio import from_dict

MB = 1e6
SCAN_THREADS = 16   # one segment's resolve + scan is ~10 HTTP requests of a few kB: latency-bound, so segments are looked at concurrently
LISTED = 20         # offending segments named in a refusal; the rest are counted
GAP = 1.5           # an interval this many times the median means missing sweeps
FPS_FROM = {"job": "set by the job", "dataset": "declared by the dataset", "sweeps": "measured from the sweep timestamps",
            "fallback": "fallback: nothing declares a rate and the sweeps cannot be timed"}

class Refused(ValueError): pass   # the job cannot be planned; the message is for the user

@dataclass
class Segment:
    id: str
    object: str          # provenance string from the source (e.g. gs://bucket/path)
    size: int
    frames: int
    span_seconds: float          # first to last sweep
    interval_micros: float       # median time between sweeps; 0 with fewer than two
    max_interval_micros: float
    clips: int
    cached: bool
    download_seconds: float = 0.0   # filled by the runner

@dataclass
class Calibration:
    calibrated: bool
    throughput: float          # B/s
    seconds_per_segment: float
    worker_bytes: float        # peak RSS of one worker
    bytes_per_clip: float

@dataclass
class Plan:
    job: Job
    clip_frames: int     # the job's, which plan requires
    shape: list[int]     # [height, width] that every sweep of every segment declares
    fps: float           # written to the video metadata only
    fps_from: str        # a FPS_FROM key
    sweep_hz: float      # measured from the timestamps; 0 when not measurable
    run_dir: str         # <output_dir>/[<prefix>_]<plan timestamp>: this conversion's videos, index.csv and state/
    segments: list[Segment]
    calibration: Calibration
    created: float

@dataclass
class Measurement:
    size: int
    download_seconds: float   # 0 when the segment was already cached
    process_seconds: float
    max_rss: int
    clip_bytes: list[int]

@dataclass
class Estimate:
    segments: int
    to_download: int
    download_bytes: int
    fit_in_cache: int
    workers: int
    clips: int
    output_bytes: float
    t_download: float
    t_process: float
    t_total: float
    bound: str

def make_plan(job: Job, src: Source | None = None) -> Plan:
    source = src or make_source(job.source)
    def look(sid: str) -> tuple[str, int, bool, list[Sweep]]:
        obj, size = source.resolve(sid); cached = available(job.cache_dir, sid, size)
        with (open(cache_path(job.cache_dir, sid), "rb") if cached else source.open(obj, size)) as f: return obj, size, cached, scan(f)
    with ThreadPoolExecutor(SCAN_THREADS) as ex: looked = list(ex.map(look, job.segments))
    sweeps = {sid: l[3] for sid, l in zip(job.segments, looked)}
    problems = [f"{sid}: no TOP sweeps" for sid, s in sweeps.items() if not s] + shape_problems(sweeps)
    if job.clip_frames is None: problems.append(clip_frames_problem(sweeps))
    if problems or job.clip_frames is None: raise Refused("\n".join(problems))
    clip_frames, intervals = job.clip_frames, {sid: [b[0] - a[0] for a, b in zip(s, s[1:])] for sid, s in sweeps.items()}
    segments = [Segment(sid, obj, size, len(s), (s[-1][0] - s[0][0]) / 1e6, statistics.median(intervals[sid]) if intervals[sid] else 0.0,
                        max(intervals[sid], default=0), len(s) // clip_frames, cached)
                for sid, (obj, size, cached, s) in zip(job.segments, looked)]
    too_big = [s.id for s in segments if s.size > job.cache_budget_bytes]
    if too_big: raise Refused(f"cache_budget_bytes smaller than a single segment: {too_big}")
    pooled = [d for v in intervals.values() for d in v]
    sweep_hz = 1e6 / statistics.median(pooled) if pooled else 0.0
    fps, fps_from = (job.fps, "job") if job.fps is not None else (DECLARED_HZ, "dataset") if DECLARED_HZ is not None \
        else (round(sweep_hz, 2), "sweeps") if sweep_hz else (FALLBACK_FPS, "fallback")
    _, h, w = next(iter(sweeps.values()))[0]
    created = time.time()
    run_dir = os.path.join(job.output_dir, "_".join(filter(None, [job.prefix, time.strftime("%Y%m%d-%H%M%S", time.localtime(created))])))
    cal = Calibration(False, INITIAL_THROUGHPUT, INITIAL_SECONDS_PER_SEGMENT, INITIAL_WORKER_BYTES, INITIAL_BYTES_PER_PIXEL[job.profile] * clip_frames * h * w)
    return Plan(job, clip_frames, [h, w], fps, fps_from, sweep_hz, run_dir, segments, cal, created)

def dims(hw: tuple[int, int]) -> str: return f"{hw[0]}x{hw[1]}"

def numbers(idx: list[int], shown: int = 4) -> str:
    # [3, 4, 5, 9, 12, 13] -> "3-5, 9, 12-13"
    runs: list[list[int]] = []
    for i in idx:
        if runs and i == runs[-1][1] + 1: runs[-1][1] = i
        else: runs.append([i, i])
    text = [str(a) if a == b else f"{a}-{b}" for a, b in runs]
    return ", ".join(text[:shown]) + (", ..." if len(text) > shown else "")

def shape_problems(sweeps: dict[str, list[Sweep]]) -> list[str]:
    count = Counter((h, w) for s in sweeps.values() for _, h, w in s)
    if len(count) < 2: return []
    ref = count.most_common(1)[0][0]
    odd = {sid: [i for i, (_, h, w) in enumerate(s) if (h, w) != ref] for sid, s in sweeps.items()}
    odd = {sid: i for sid, i in odd.items() if i}
    lines = [f"sweeps of different sizes; every frame of a job must have one size. The job has "
             + ", ".join(f"{dims(k)} ({n} sweeps)" for k, n in count.most_common())
             + f". Sweeps that are not {dims(ref)}, numbered in time order from 0:"]
    for sid, bad in list(odd.items())[:LISTED]:
        s = sweeps[sid]; sizes = "/".join(dims(k) for k in sorted({s[i][1:] for i in bad}))
        lines.append(f"  {sid}: " + (f"all {len(s)} are {sizes}" if len(bad) == len(s) else f"{len(bad)} of {len(s)} are {sizes} (sweeps {numbers(bad)})"))
    if len(odd) > LISTED: lines.append(f"  ... and {len(odd) - LISTED} more segments")
    return lines

def clip_frames_problem(sweeps: dict[str, list[Sweep]]) -> str:
    text = "clip_frames is required: the number of sweeps in every clip (every clip has exactly that many; each segment's trailing remainder is dropped)."
    timed = [s for s in sweeps.values() if s]
    if not timed: return text
    n, span = [len(s) for s in timed], [(s[-1][0] - s[0][0]) / 1e6 for s in timed]
    return text + f" The {len(timed)} segments of this job have {min(n)}-{max(n)} sweeps, {min(span):.1f}-{max(span):.1f} s from first to last."

def effective_workers(job: Job, cal: Calibration) -> int:
    by_memory = int(job.memory_budget_bytes // cal.worker_bytes) if job.memory_budget_bytes else job.cpu_workers
    return max(1, min(job.cpu_workers, by_memory))

def estimate(plan: Plan, skip: Collection[str] = ()) -> Estimate:
    job, cal = plan.job, plan.calibration
    segs = [s for s in plan.segments if s.id not in skip]
    to_download = [s for s in segs if not s.cached]
    workers = effective_workers(job, cal)
    download_bytes = sum(s.size for s in to_download)
    t_download = download_bytes / cal.throughput / job.download_parallel
    t_process = len(segs) * cal.seconds_per_segment / workers
    first = to_download[0].size / cal.throughput if to_download else 0.0
    clips = sum(s.clips for s in segs)
    fits, used = 0, 0
    for s in to_download:
        if used + s.size > job.cache_budget_bytes: break
        used += s.size; fits += 1
    return Estimate(len(segs), len(to_download), download_bytes, fits, workers, clips, clips * cal.bytes_per_clip,
                    t_download, t_process, max(t_download + cal.seconds_per_segment, t_process + first),
                    "download" if t_download >= t_process else "processing")

def calibrate(plan: Plan, measurements: list[Measurement]) -> Plan:
    downloaded = [m for m in measurements if m.download_seconds > 0]
    cal = plan.calibration
    if downloaded: cal.throughput = sum(m.size for m in downloaded) / sum(m.download_seconds for m in downloaded)
    cal.seconds_per_segment = sum(m.process_seconds for m in measurements) / len(measurements)
    cal.worker_bytes = float(max(m.max_rss for m in measurements))
    clips = [b for m in measurements for b in m.clip_bytes]
    if clips: cal.bytes_per_clip = sum(clips) / len(clips)
    cal.calibrated = True
    return plan

def warnings(plan: Plan) -> list[str]:
    out: list[str] = []
    gaps = [s.id for s in plan.segments if s.interval_micros and s.max_interval_micros > GAP * s.interval_micros]
    if gaps: out.append(f"WARNING: {len(gaps)} segment(s) have an interval over {GAP}x their median (missing sweeps; frames are not evenly spaced in time): {', '.join(gaps[:LISTED])}")
    if plan.fps_from != "sweeps" and plan.sweep_hz and abs(plan.fps - plan.sweep_hz) > 0.01 * plan.sweep_hz:
        out.append(f"WARNING: fps {plan.fps:g} ({FPS_FROM[plan.fps_from]}) differs from the measured sweep rate {plan.sweep_hz:.2f} Hz by more than 1%")
    return out

def format_plan(plan: Plan, skip: Collection[str] = ()) -> str:
    job, e, cal = plan.job, estimate(plan, skip), plan.calibration
    tag = "calibrated" if cal.calibrated else "UNCALIBRATED (initial guesses; re-printed after the first segment)"
    lines = [f"lsv2 plan: {e.segments} segments, profile {job.profile}, output {plan.run_dir}", ""]
    lines.append(f"{'segment':42s} {'size MB':>8s} {'frames':>6s} {'clips':>5s}  status")
    for s in plan.segments:
        status = "done" if s.id in skip else "cached" if s.cached else "download"
        lines.append(f"{s.id:42s} {s.size/MB:8.1f} {s.frames:6d} {s.clips:5d}  {status}")
    longest = max((s.max_interval_micros for s in plan.segments), default=0)
    lines += ["",
              f"frames: {dims((plan.shape[0], plan.shape[1]))} (declared by every sweep), {plan.clip_frames} per clip, {plan.fps:g} fps ({FPS_FROM[plan.fps_from]})",
              f"sweeps: {plan.sweep_hz:.4f} Hz measured (median interval {1e3 / plan.sweep_hz if plan.sweep_hz else 0:.2f} ms, longest {longest / 1e3:.2f} ms)",
              f"cache: {job.cache_dir}  budget {job.cache_budget_bytes/MB:.0f} MB  ->  {e.fit_in_cache} of {e.to_download} downloads fit at once",
              f"download: {e.download_bytes/MB:.0f} MB at {cal.throughput/MB:.1f} MB/s x{job.download_parallel}  ->  {e.t_download/60:.1f} min",
              f"processing: {e.workers} worker(s) ({job.cpu_workers} cpu, memory budget {job.memory_budget_bytes/MB:.0f} MB, {cal.worker_bytes/MB:.0f} MB each) at {cal.seconds_per_segment:.1f} s/segment  ->  {e.t_process/60:.1f} min",
              f"output: {e.clips} clips of {plan.clip_frames} frames, ~{e.output_bytes/MB:.0f} MB at {cal.bytes_per_clip/1e3:.0f} kB/clip",
              f"total: ~{e.t_total/60:.1f} min, {e.bound}-bound  [{tag}]", *warnings(plan)]
    return "\n".join(lines)

def save_plan(plan: Plan, path: str) -> None:
    with open(path, "w") as f: json.dump(asdict(plan), f, indent=1)

def load_plan(path: str) -> Plan:
    with open(path) as f: return from_dict(Plan, cast(object, json.load(f)), path)
