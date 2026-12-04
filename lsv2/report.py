import os, re, shutil, subprocess, sys, time
from collections.abc import Callable
from typing import cast
from . import __version__
from .encoder import PROFILES, LevelCheck
from .fields import FIELDS, check
from .planner import FPS_FROM, Plan
from .reader import FIELD, SENSOR
from .render import FORMULA, Formula, latex, levels, number, parse, symbol
from .state import INDEX_HEADER, State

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

def segment_table(plan: Plan, states: dict[str, State]) -> str:
    # each segment row heads the table of its clips: tall, text at its foot; the clips' labels follow at half a line
    col = {name: i for i, name in enumerate(INDEX_HEADER)}
    out: list[str] = []
    for k, s in enumerate((s for s in plan.segments if states[s.id].status == "done"), 1):
        st = states[s.id]
        folder = os.path.dirname(s.object).removeprefix(plan.source_root).strip("/") or "."
        rate = f"{1e6 / s.interval_micros:.3f}" if s.interval_micros else "--"
        out.append(rf"\rowcolor{{innerhead}}\rule{{0pt}}{{{SEGMENT_ROW}}}\bfseries {k} & {{\scriptsize\texttt{{{escape(s.id)}}}}} & {escape(folder)} & {st.frames} & {s.span_seconds:.3f} & {rate} & {st.clips} & {st.dropped_frames} \\* \hline")
        out.append(rf"\rowcolor{{innerhead}}\rule{{0pt}}{{{CLIP_HEAD_ROW}}}\itshape clip & \multicolumn{{2}}{{l|}}{{\itshape file}} & \itshape start [s] & \itshape max $|\Delta Y|$ & \itshape mean $|\Delta Y|$ & \itshape max $|\Delta RGB|$ & \itshape mean $|\Delta RGB|$ \\* \hline")
        rows = sorted(st.rows, key=lambda row: int(row[col["clip"]]))
        for i, row in enumerate(rows):
            shade = r"\rowcolor{zebra}" if (i // ZEBRA) % 2 else ""
            out.append(rf"{shade}{i + 1} & \multicolumn{{2}}{{l|}}{{\scriptsize\texttt{{{escape(str(row[col['video']]))}}}}} & +{float(row[col['start_seconds']]):.3f} & "
                       + rf"{row[col['luma_max_error']]} & {float(row[col['luma_mean_error']]):g} & {row[col['rgb_max_error']]} & {float(row[col['rgb_mean_error']]):g} \\ \hline")
    return "\n".join(out)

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
        "fps_from": FPS_FROM[plan.fps_from],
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
    with open(TEMPLATE) as f: tex = fill(f.read(), values(plan, states, failed, lc))
    path = os.path.join(plan.run_dir, os.path.basename(plan.run_dir) + ".tex")   # named like the conversion, as its first line says
    with open(path + ".tmp", "w") as f: _ = f.write(tex)
    os.replace(path + ".tmp", path)
    exe = tectonic_path()
    if exe is None: log(f"report: {path} written; tectonic not found, no PDF"); return path
    r = subprocess.run([exe, "--chatter", "minimal", "--outdir", plan.run_dir, path], capture_output=True, text=True)
    if r.returncode != 0: log(f"report: {path} written; tectonic failed:\n{r.stderr[-2000:]}"); return path
    return path.removesuffix(".tex") + ".pdf"
