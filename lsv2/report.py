import csv, os, re, shutil, subprocess, sys, tempfile, time
from collections.abc import Callable
from typing import cast
from . import __version__
from .encoder import PROFILES, LevelCheck
from .fields import FIELDS, check
from .planner import Plan, Segment
from .reader import FIELD, SENSOR
from .render import FORMULA, Formula, latex, levels, number, parse, symbol
from .state import INDEX_HEADER, RANGE_BIN, IndexRow, State

# <run name>.tex / <run name>.pdf in the run folder: report_template.tex with every <<name>> of fields.py filled in, compiled by
# tectonic (a single binary that fetches the LaTeX files it needs on first use and caches them). Every value is computed
# here from the plan, the run's state files, the formulas and the level check; the template holds only fixed labels.
TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "report_template.tex")
SPECIAL = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_", "{": r"\{", "}": r"\}",
           "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}
STARTED = "started"   # file in the run folder: the first run's start time (runner.py)
Log = Callable[[str], object]

URL = re.compile(r"https?://[^\s()<>]+[^\s()<>.,;:]")

def escape(text: str) -> str:
    # text to LaTeX; URLs become clickable links to themselves
    out: list[str] = []; last = 0
    for m in URL.finditer(text):
        out += ["".join(SPECIAL.get(c, c) for c in text[last:m.start()]), rf"\url{{{m[0]}}}"]; last = m.end()
    return "".join(out) + "".join(SPECIAL.get(c, c) for c in text[last:])

def duration(seconds: float) -> str:
    s = int(round(seconds)); d, s = divmod(s, 86400); h, s = divmod(s, 3600); m, s = divmod(s, 60)
    parts = [(d, "d"), (h, "h"), (m, "min"), (s, "s")]
    first = next((i for i, (n, _) in enumerate(parts) if n), 3)
    return " ".join(f"{n} {u}" for n, u in parts[first:first + 2])

def conversion_time(run_dir: str, created: float) -> str:
    p = os.path.join(run_dir, STARTED)
    if os.path.exists(p):
        with open(p) as f: start = float(f.read())
    else: start = created
    end = time.time()
    a, b = time.localtime(start), time.localtime(end)
    end_text = time.strftime("%H:%M:%S" if a[:3] == b[:3] else "%Y-%m-%d %H:%M:%S", b)
    return f"{time.strftime('%Y-%m-%d %H:%M:%S', a)} -- {end_text} {time.strftime('%z', b)} ({duration(end - start)})"

def variables(f: Formula, extra: dict[str, str]) -> str:
    # symbol & meaning rows: inputs and output from the formula's own declarations, then the constants by their value
    rows = [(symbol(n), d + extra.get(n, "")) for n, d in [*f.inputs.items(), f.output]]
    rows += [(number(v), d or n) for n, (v, d) in f.constants.items()]
    return "\n".join(rf"${s}$ & {escape(d)} \\" for s, d in rows)

ZEBRA = 5   # clip rows alternate white / zebra in blocks of this many, starting white
SEGMENT_ROW, CLIP_HEAD_ROW = "18pt", "10pt"   # strut heights: blank space above a segment row (2x the text) and above the clips' labels (+1/2)

def thresholds(f: Formula) -> str:
    found = levels(f)
    (r,), g = f.inputs, f.output[0]
    head = rf"\rowcolor{{innerhead}}\bfseries ${symbol(g)}$ & \bfseries ${symbol(r)}$ [m] \\ \hline"
    if found is None: return head + r" \multicolumn{2}{|l|}{not monotone in the range: no thresholds} \\ \hline"
    (v0, _, b0), (vn, an, _), inner = found[0], found[-1], found[1:-1]
    rows = [rf"{v0} & $0 \le {symbol(r)} \le {number(b0)}$ \\ \hline"]
    if inner:
        w = [b - a for _, a, b in inner]
        rows.append(rf"{inner[0][0]} \ldots {inner[-1][0]} & {number(min(w))} to {number(max(w))} per level \\ \hline")
    rows.append(rf"{vn} & ${symbol(r)} \ge {number(an)}$ \\ \hline")
    return "\n".join([head, *rows])

def deltas(image: Formula) -> tuple[str, str]:
    # the two decoded-vs-encoded differences, as LaTeX definitions with the formulas' own symbols
    (g,), v = image.inputs, image.output[0]
    sg = symbol(g)   # enc: what was encoded (luma holds g); dec: what the decoder gives back
    return (rf"$\Delta Y = Y_{{\mathrm{{dec}}}} - Y_{{\mathrm{{enc}}}}$, $Y_{{\mathrm{{enc}}}} = {sg}$",
            rf"$\Delta RGB = (R, G, B)_{{\mathrm{{dec}}}} - {symbol(v)}({sg})$")

def clip_maxima(rows: list[list[str | int | float]]) -> dict[str, int]:
    col = {name: i for i, name in enumerate(INDEX_HEADER)}
    return {key: max((int(r[col[f"{key}_max_error"]]) for r in rows), default=0) for key in ("luma", "rgb")}

def clip_errors(rows: list[list[str | int | float]], image: Formula) -> str:
    # over all clips: max of the clips' maxima, mean of the clips' means (every clip has the same number of pixels)
    col = {name: i for i, name in enumerate(INDEX_HEADER)}
    maxima, out = clip_maxima(rows), list[str]()
    for label, key in zip(deltas(image), ("luma", "rgb")):
        mean = sum(float(r[col[f"{key}_mean_error"]]) for r in rows) / len(rows) if rows else 0.0
        out.append(rf"{label} & {maxima[key]} & {mean:.4g} \\ \hline")
    return "\n".join(out)

def level_rows(lc: LevelCheck) -> str:
    return "\n".join(rf"{label} & {n} / 256 & {e:g} \\ \hline" for label, n, e in lc.rows)

def level_result(lc: LevelCheck, rows: list[list[str | int | float]]) -> str:
    # zero: every grey level came back as the formulas say and no clip differs after decoding; informational only
    ok = lc.passed and not any(clip_maxima(rows).values())
    return r"\textcolor{good}{\bfseries conversion loss measured zero}" if ok else r"\textcolor{bad}{\bfseries conversion loss measured non-zero}"

HISTOGRAM = "width=88mm, height=62mm, enlarge x limits=0.02"   # each of the two histograms, side by side; the margin keeps the first bar off the y axis

NO_RETURN_GAP, NO_RETURN_WIDTH = 6.0, 3.0   # [axis m] the no-return bin, right of the last range bin: a category, not a range, so drawn apart and wide enough to see
RANGE_TICK = 20   # [m] between the range ticks, which stop at the last range bin

def histogram(counts: list[int], start: float, width: float, xlabel: str, xmin: float, xmax: float,
              extra: tuple[float, float, int, str] | None = None, ticks: list[float] | None = None) -> str:
    # a pgfplots axis: bar k spans [start + k width, start + (k + 1) width), its height the bin's share of all counts [%];
    # extra: one more bin, (centre, width, count, tick label), in its own colour and counted in the total
    total = sum(counts) + (extra[2] if extra else 0)
    if not total: return r"\textit{no pixels}"
    bars = " ".join(f"({start + (k + 0.5) * width:g},{100 * c / total:.6g})" for k, c in enumerate(counts) if c)
    tick = rf", xtick={{{','.join(f'{x:g}' for x in ticks)}}}" if ticks else ""
    if extra: tick += rf", extra x ticks={{{extra[0]:g}}}, extra x tick labels={{{extra[3]}}}, extra x tick style={{tick label style={{align=center}}}}"
    plot = rf"\addplot[ybar, bar width={width:g}, fill=bars, draw=none] coordinates {{{bars}}};"
    if extra: plot += rf"\addplot[ybar, bar width={extra[1]:g}, fill=category, draw=none] coordinates {{({extra[0]:g},{100 * extra[2] / total:.6g})}};"
    return (rf"\begin{{tikzpicture}}\begin{{axis}}[{HISTOGRAM}, xmin={xmin:g}, xmax={xmax:g}, ymin=0, xlabel={{{xlabel}}}, "
            rf"ylabel={{relative frequency [\%]}}, scaled y ticks=false, yticklabel style={{/pgf/number format/fixed}}{tick}]"
            rf"{plot}\end{{axis}}\end{{tikzpicture}}")

def histograms(done: list[State]) -> dict[str, str]:
    # over every pixel of the run's clips: the range read, plus a bin for the pixels without a return (black, like the
    # ranges past the grey scale), and the decoded luma
    n = max((len(st.range_counts) for st in done), default=0)
    ranges = [sum(st.range_counts[k] for st in done if k < len(st.range_counts)) for k in range(n)]
    greys = [sum(st.grey_counts[k] for st in done if st.grey_counts) for k in range(256)]
    no_return, pixels = sum(st.no_return for st in done), sum(greys)
    (r,) = FORMULA.inputs
    top = n * RANGE_BIN; centre = top + NO_RETURN_GAP + NO_RETURN_WIDTH / 2
    return {
        "histogram_pixels": f"{pixels:,}",
        "range_bin": number(RANGE_BIN),
        "no_return": f"{no_return:,} ({100 * no_return / pixels:.2f}\\%)" if pixels else "0",
        "range_histogram": histogram(ranges, 0, RANGE_BIN, rf"range ${symbol(r)}$ [m]", 0, centre + NO_RETURN_WIDTH / 2,
                                     (centre, NO_RETURN_WIDTH, no_return, r"no\\return"), list(range(0, int(top) + 1, RANGE_TICK))),
        "grey_histogram": histogram(greys, -0.5, 1, r"decoded luma $Y_{\mathrm{dec}}$", -0.5, 255.5),
    }

COL = {name: i for i, name in enumerate(INDEX_HEADER)}

def done_segments(plan: Plan, states: dict[str, State]) -> list[tuple[Segment, State, list[IndexRow]]]:
    # the converted segments in conversion (plan) order, each with its index rows in clip order: the report's segment
    # table and segments_clips.csv both list exactly these
    return [(s, states[s.id], sorted(states[s.id].rows, key=lambda row: int(row[COL["clip"]])))
            for s in plan.segments if states[s.id].status == "done"]

def start_frame(row: IndexRow, clip_frames: int) -> int: return int(row[COL["clip"]]) * clip_frames   # sweeps before the clip in its segment

def segment_table(plan: Plan, states: dict[str, State]) -> str:
    # each segment row heads the table of its clips: tall, text at its foot; the clips' labels follow at half a line
    out: list[str] = []
    for k, (s, st, rows) in enumerate(done_segments(plan, states), 1):
        folder = os.path.dirname(s.object).removeprefix(plan.source_root).strip("/") or "."
        rate = f"{1e6 / s.interval_micros:.3f}" if s.interval_micros else "--"
        out.append(rf"\rowcolor{{innerhead}}\rule{{0pt}}{{{SEGMENT_ROW}}}\bfseries {k} & {{\scriptsize\texttt{{{escape(s.id)}}}}} & {escape(folder)} & {st.frames} & {s.span_seconds:.3f} & {rate} & {st.clips} & {st.dropped_frames} \\* \hline")
        out.append(rf"\rowcolor{{innerhead}}\rule{{0pt}}{{{CLIP_HEAD_ROW}}}\itshape clip & \multicolumn{{2}}{{l|}}{{\itshape file}} & \itshape start [frames] & \itshape max $|\Delta Y|$ & \itshape mean $|\Delta Y|$ & \itshape max $|\Delta RGB|$ & \itshape mean $|\Delta RGB|$ \\* \hline")
        for i, row in enumerate(rows):
            shade = r"\rowcolor{zebra}" if (i // ZEBRA) % 2 else ""
            out.append(rf"{shade}{i + 1} & \multicolumn{{2}}{{l|}}{{\scriptsize\texttt{{{escape(str(row[COL['video']]))}}}}} & +{start_frame(row, plan.clip_frames)} & "
                       + rf"{row[COL['luma_max_error']]} & {float(row[COL['luma_mean_error']]):g} & {row[COL['rgb_max_error']]} & {float(row[COL['rgb_mean_error']]):g} \\ \hline")
    return "\n".join(out)

# segments_clips.csv: the segment table as data, one row per clip. The first two columns are a segment's URL and one of
# its clips, so grouping rows by the first column gives {segment URL: [clip paths]}, in conversion order and clip order.
# Clip paths are relative to the CSV's folder (the run folder), so the folder can be moved. Segments without clips have
# no row. The other columns repeat the table: the segment's, then the clip's.
SEGMENTS_CSV = "segments_clips.csv"
SEGMENTS_CSV_HEADER = ["segment_url", "clip_path", "segment_number", "segment_id", "segment_sweeps", "segment_length_seconds",
                       "segment_sweep_rate_hz", "segment_clips", "segment_dropped_sweeps", "clip_number", "clip_start_frame",
                       "luma_max_error", "luma_mean_error", "rgb_max_error", "rgb_mean_error"]

def write_segments_csv(plan: Plan, states: dict[str, State]) -> str:
    path = os.path.join(plan.run_dir, SEGMENTS_CSV)
    with open(path + ".tmp", "w", newline="") as f:
        w = csv.writer(f); w.writerow(SEGMENTS_CSV_HEADER)
        for k, (s, st, rows) in enumerate(done_segments(plan, states), 1):
            rate = round(1e6 / s.interval_micros, 6) if s.interval_micros else ""
            for i, row in enumerate(rows, 1):
                w.writerow([s.object, row[COL["video"]], k, s.id, st.frames, round(s.span_seconds, 6), rate, st.clips, st.dropped_frames,
                            i, start_frame(row, plan.clip_frames), *(row[COL[c]] for c in SEGMENTS_CSV_HEADER[-4:])])
    os.replace(path + ".tmp", path)
    return path

def run_values(plan: Plan, states: dict[str, State], failed: list[str], lc: LevelCheck) -> dict[str, str]:
    profile = PROFILES[plan.job.profile]
    image = parse(profile.decoded)
    done = [states[s.id] for s in plan.segments if states[s.id].status == "done"]
    clip_rows = [row for st in done for row in st.rows]
    reference = rf"\footnote{{{escape(profile.reference[0])}, \url{{{profile.reference[1]}}}}}" if profile.reference else ""
    return {
        "run_name": os.path.basename(plan.run_dir),
        "lsv2_version": __version__,
        "conversion_time": conversion_time(plan.run_dir, plan.created),
        "sensor": SENSOR, "field": FIELD,
        "width": str(plan.shape[1]), "height": str(plan.shape[0]),
        "sweep_rate": f"{plan.sweep_hz:.4f} Hz, measured (median interval between sweeps)" if plan.sweep_hz else "not measurable",
        "codec": profile.codec,
        "grey_formula": latex(FORMULA),
        "grey_variables": variables(FORMULA, {FORMULA.output[0]: f"; stored in {profile.channel}"}),
        "grey_thresholds": thresholds(FORMULA),
        "conversion_kind": "Lossless conversion" if profile.lossless else "Lossy conversion",
        "image_reference": reference,
        "image_formula": latex(image),
        "image_variables": variables(image, {}),
        "level_settings": " ".join(profile.check_args),
        "level_rows": level_rows(lc),
        "level_result": level_result(lc, clip_rows),
        "clip_errors": clip_errors(clip_rows, image),
        **histograms(done),
        "segment_count": str(len(done)),
        "clip_count": str(sum(st.clips for st in done)),
        "dropped_frames": str(sum(st.dropped_frames for st in done)),
        "failed_segments": ", ".join(failed) if failed else "none",
        "segment_table": segment_table(plan, states),
        "clip_legend": "; ".join(deltas(image)),
    }

def fill(template: str, values: dict[str, str]) -> str:
    used, declared = set(re.findall(r"<<(\w+)>>", template)), {f.name for f in FIELDS}
    if used != declared: raise ValueError(f"report_template.tex and fields.py disagree: only in the template {sorted(used - declared)}, only in fields.py {sorted(declared - used)}")
    return re.sub(r"<<(\w+)>>", lambda m: values[m[1]], template)

def values(plan: Plan, states: dict[str, State], failed: list[str], lc: LevelCheck) -> dict[str, str]:
    check()
    computed = run_values(plan, states, failed, lc)
    out: dict[str, str] = {}
    for f in FIELDS:
        if f.origin == "run": v: object = computed.pop(f.name)
        else: v = cast(object, getattr(plan.job if f.origin == "job" else plan, f.name))
        text = "" if v is None else f"{v:g}" if isinstance(v, float) else str(v)
        out[f.name] = text if f.latex else escape(text)
    if computed: raise ValueError(f"report.py computes values fields.py does not declare: {sorted(computed)}")
    return out

def tectonic_path() -> str | None:
    bundled = os.path.join(getattr(sys, "_MEIPASS", ""), "tectonic")   # PyInstaller one-file bundle (_bundle/build.sh)
    return bundled if os.path.isfile(bundled) else shutil.which("tectonic")

def write(plan: Plan, states: dict[str, State], failed: list[str], lc: LevelCheck, log: Log) -> str:
    # only the PDF is delivered: the LaTeX is compiled in a scratch folder inside the run folder (same filesystem, so the
    # PDF moves in atomically). Without tectonic, or if it fails, the LaTeX source is kept instead, so the report is not lost.
    with open(TEMPLATE) as f: tex = fill(f.read(), values(plan, states, failed, lc))
    name = os.path.basename(plan.run_dir)   # named like the conversion, as its first line says
    pdf, kept = os.path.join(plan.run_dir, name + ".pdf"), os.path.join(plan.run_dir, name + ".tex")
    exe = tectonic_path()
    with tempfile.TemporaryDirectory(prefix=".report-", dir=plan.run_dir) as d:
        src = os.path.join(d, name + ".tex")
        with open(src, "w") as f: _ = f.write(tex)
        if exe is None: why = "tectonic not found"
        else:
            r = subprocess.run([exe, "--chatter", "minimal", "--outdir", d, src], capture_output=True, text=True)
            if r.returncode == 0:
                os.replace(os.path.join(d, name + ".pdf"), pdf)
                if os.path.exists(kept): os.remove(kept)   # left by an earlier attempt that had no PDF
                return pdf
            why = f"tectonic failed:\n{r.stderr[-2000:]}"
        os.replace(src, kept)
    log(f"report: no PDF, its LaTeX source is kept as {kept}; {why}")
    return kept
