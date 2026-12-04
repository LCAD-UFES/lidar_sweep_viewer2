# pyright: reportUnknownMemberType=false
# pyarrow-stubs leaves pa.table and pq.write_table partially unknown; only this test writes parquet.
import csv, os, shutil, tempfile, unittest
from typing import BinaryIO, cast, override
import numpy as np, pyarrow as pa, pyarrow.parquet as pq
from lsv2 import report, state
from lsv2.config import Job
from lsv2.encoder import check_levels, decode
from lsv2.planner import Refused, make_plan, warnings
from lsv2.reader import TS, LASER, VALUES, SHAPE, TOP_LASER
from lsv2.runner import run
from lsv2.source import Source

# Synthetic segments in the Waymo v2 lidar layout: one row per laser per sweep, the TOP laser's range image of a chosen size
OTHER = (3, 5)   # the non-TOP lasers, whose size must not matter

def write_segment(path: str, top_shapes: list[tuple[int, int]], interval: int = 100_000) -> None:
    rng = np.random.default_rng(len(top_shapes)); rows: dict[str, list[object]] = {TS: [], LASER: [], VALUES: [], SHAPE: []}
    for k, hw in enumerate(top_shapes):
        for laser in range(1, 6):
            h, w = hw if laser == TOP_LASER else OTHER
            rows[TS].append(1_000_000 + k * interval); rows[LASER].append(laser); rows[SHAPE].append([h, w, 4])
            rows[VALUES].append(cast(list[float], rng.uniform(-1, 80, h * w * 4).astype(np.float32).tolist()))
    pq.write_table(pa.table({TS: pa.array(rows[TS], pa.int64()), LASER: pa.array(rows[LASER], pa.int8()),
                             VALUES: pa.array(rows[VALUES], pa.list_(pa.float32())), SHAPE: pa.array(rows[SHAPE], pa.list_(pa.int32()))}), path)

class DirSource(Source):
    def __init__(self, root: str) -> None: self.root_dir: str = root
    @override
    def resolve(self, sid: str) -> tuple[str, int]:
        p = os.path.join(self.root_dir, f"{sid}.parquet"); return p, os.path.getsize(p)
    @override
    def fetch(self, obj: str, dst: str) -> None: shutil.copyfile(obj, dst + ".part"); os.replace(dst + ".part", dst)
    @override
    def open(self, obj: str, size: int) -> BinaryIO: return open(obj, "rb")
    @override
    def root(self) -> str: return self.root_dir

class PlannerTest(unittest.TestCase):
    d: str = ""

    @override
    def setUp(self) -> None: self.d = tempfile.mkdtemp()
    @override
    def tearDown(self) -> None: shutil.rmtree(self.d)

    def job(self, segments: dict[str, list[tuple[int, int]]], interval: int = 100_000, **kw: object) -> tuple[Job, DirSource]:
        remote = os.path.join(self.d, "remote"); os.makedirs(remote, exist_ok=True)
        for sid, shapes in segments.items(): write_segment(os.path.join(remote, f"{sid}.parquet"), shapes, interval)
        args: dict[str, object] = dict(segments=list(segments), cache_dir=os.path.join(self.d, "cache"), cache_budget_bytes=10**9,
                                       output_dir=os.path.join(self.d, "out"), source={}, provenance="synthetic test segments", clip_frames=3, prefix="t")
        return Job(**{**args, **kw}), DirSource(remote)   # pyright: ignore[reportArgumentType]

    def test_uniform_job_plans_and_runs(self) -> None:
        job, src = self.job({"a": [(8, 16)] * 7, "b": [(8, 16)] * 9})
        plan = make_plan(job, src)
        self.assertEqual((plan.shape, plan.fps, plan.fps_from, [s.clips for s in plan.segments]), ([8, 16], 10.0, "sweeps", [2, 3]))
        self.assertTrue(os.path.basename(plan.run_dir).startswith("t_"))
        _ = run(plan, log=lambda _: None, src=src)
        videos = sorted(f for f in os.listdir(plan.run_dir) if f.endswith(".mp4"))
        self.assertEqual(videos, ["t_a_000.mp4", "t_a_001.mp4", "t_b_000.mp4", "t_b_001.mp4", "t_b_002.mp4"])
        for v in videos: self.assertEqual(decode(os.path.join(plan.run_dir, v)).shape, (3, 8, 16))
        with open(os.path.join(plan.run_dir, "index.csv")) as f: self.assertEqual(len(list(csv.reader(f))), 1 + len(videos))
        self.assertEqual(os.listdir(job.cache_dir), [])   # fetched by the pipeline, deleted after processing
        with open(os.path.join(plan.run_dir, "index.csv")) as f: starts = [float(r[4]) for r in list(csv.reader(f))[1:]]
        self.assertEqual(starts, [0.0, 0.3, 0.0, 0.3, 0.6])   # 3 sweeps per clip, 0.1 s apart
        name = os.path.basename(plan.run_dir)
        delivered = {f for f in os.listdir(plan.run_dir) if f.startswith(name) or f.startswith(".report-")}
        self.assertEqual(delivered, {name + ".pdf"} if report.tectonic_path() else {name + ".tex"})   # the PDF alone, or the LaTeX without tectonic
        states = {s.id: state.load(plan.run_dir, s.id) for s in plan.segments}
        with open(report.TEMPLATE) as f: tex = report.fill(f.read(), report.values(plan, states, [], check_levels(job.profile)))   # what was compiled
        self.assertNotIn("<<", tex); self.assertIn("Clip frame rate & 10 fps \\\\", tex); self.assertIn("LiDAR sweep rate", tex)
        self.assertIn(r"start [frames]", tex); self.assertIn(r"t\_b\_002.mp4}} & +6 &", tex)   # clip 3 of b starts after 2 x 3 sweeps
        with open(os.path.join(plan.run_dir, report.SEGMENTS_CSV)) as f: table = list(csv.reader(f))
        self.assertEqual(table[0], report.SEGMENTS_CSV_HEADER)
        clips_of: dict[str, list[str]] = {}
        for url, clip, *_ in table[1:]: clips_of.setdefault(url, []).append(clip)
        self.assertEqual(clips_of, {src.resolve("a")[0]: ["t_a_000.mp4", "t_a_001.mp4"], src.resolve("b")[0]: ["t_b_000.mp4", "t_b_001.mp4", "t_b_002.mp4"]})
        self.assertEqual([r[10] for r in table[1:]], ["0", "3", "0", "3", "6"])   # clip_start_frame; self.assertIn(r"\dfrac{256\,r}{75}", tex); self.assertIn("synthetic test segments", tex)
        self.assertIn("Lossless conversion", tex); self.assertIn("conversion loss measured zero", tex); self.assertIn("t\\_a\\_001.mp4", tex)
        for sid, clips in (("a", 2), ("b", 3)):   # histograms count exactly the clips' pixels
            st = state.load(plan.run_dir, sid); pixels = clips * 3 * 8 * 16
            self.assertEqual((sum(st.grey_counts), len(st.grey_counts), sum(st.range_counts) + st.no_return), (pixels, 256, pixels))
            self.assertGreater(st.no_return, 0)   # the synthetic ranges start at -1
        self.assertIn(r"\section*{Histograms}", tex); self.assertIn("relative frequency", tex); self.assertIn(f"{(2 + 3) * 3 * 8 * 16:,} pixels", tex)

    def test_mismatched_sweeps_refuse_the_job(self) -> None:
        job, src = self.job({"a": [(8, 16)] * 6, "b": [(8, 16)] * 2 + [(4, 16)] * 2 + [(8, 16)] * 2, "c": [(4, 32)] * 3})
        with self.assertRaises(Refused) as cm: _ = make_plan(job, src)
        msg = str(cm.exception)
        self.assertIn("8x16 (10 sweeps)", msg); self.assertIn("b: 2 of 6 are 4x16 (sweeps 2-3)", msg); self.assertIn("c: all 3 are 4x32", msg)
        self.assertNotIn("a:", msg)

    def test_missing_clip_frames_reports_segment_lengths(self) -> None:
        job, src = self.job({"a": [(8, 16)] * 5, "b": [(8, 16)] * 9}, clip_frames=None)
        with self.assertRaises(Refused) as cm: _ = make_plan(job, src)
        self.assertIn("clip_frames is required", str(cm.exception)); self.assertIn("5-9 sweeps, 0.4-0.8 s", str(cm.exception))

    def test_fps_precedence(self) -> None:
        job, src = self.job({"a": [(8, 16)] * 6}, interval=50_000, fps=30)
        self.assertEqual((make_plan(job, src).fps, make_plan(job, src).fps_from), (30.0, "job"))
        job, src = self.job({"a": [(8, 16)] * 6}, interval=50_000)
        plan = make_plan(job, src); self.assertEqual((plan.fps, plan.fps_from, round(plan.sweep_hz, 6)), (20.0, "sweeps", 20.0))
        job, src = self.job({"a": [(8, 16)]}, clip_frames=1)
        plan = make_plan(job, src); self.assertEqual((plan.fps, plan.fps_from), (10.0, "fallback"))
        self.assertTrue(any("WARNING" in w for w in warnings(plan)))

if __name__ == "__main__": unittest.main()
