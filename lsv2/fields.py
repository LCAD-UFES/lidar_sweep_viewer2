from dataclasses import dataclass, fields
from .config import Job
from .planner import Plan

# The report's interface (DESIGN.md "Report"). Every value the report shows has ONE name, used unchanged as
#   - the job key and config.Job attribute, when origin is "job";
#   - the planner.Plan attribute, when origin is "plan" (what the plan resolved, e.g. fps from the job or the sweeps);
#   - the key report.py computes it under, when origin is "run";
#   - the placeholder <<name>> in report_template.tex, which must use exactly these names.
# latex: the value is LaTeX already; everything else is text and is escaped.

@dataclass(frozen=True)
class Field:
    name: str
    origin: str          # job | plan | run
    latex: bool = False

FIELDS: list[Field] = [
    # conversion
    Field("run_name", "run"),
    Field("lsv2_version", "run"),
    Field("machine", "job"),
    Field("conversion_time", "run"),
    # parameters
    Field("provenance", "job"),
    Field("sensor", "run"),
    Field("field", "run"),
    Field("width", "run"),
    Field("height", "run"),
    Field("clip_frames", "plan"),
    Field("sweep_rate", "run"),
    Field("fps", "plan"),
    Field("codec", "run"),
    Field("profile", "job"),
    # range to grey level
    Field("grey_formula", "run", latex=True),
    Field("grey_variables", "run", latex=True),
    Field("grey_thresholds", "run", latex=True),
    # grey level to image data
    Field("conversion_kind", "run"),
    Field("image_reference", "run", latex=True),
    Field("image_formula", "run", latex=True),
    Field("image_variables", "run", latex=True),
    # level check
    Field("level_settings", "run"),
    Field("level_rows", "run", latex=True),
    Field("level_result", "run", latex=True),
    Field("clip_errors", "run", latex=True),
    # histograms
    Field("histogram_pixels", "run"),
    Field("range_bin", "run"),
    Field("no_return", "run", latex=True),
    Field("range_histogram", "run", latex=True),
    Field("grey_histogram", "run", latex=True),
    # segments and clips
    Field("segment_count", "run"),
    Field("clip_count", "run"),
    Field("dropped_frames", "run"),
    Field("failed_segments", "run"),
    Field("clip_legend", "run", latex=True),
    Field("segment_table", "run", latex=True),
]

def check() -> None:
    # job and plan fields must name real attributes: a renamed job key or plan attribute breaks here, not in the report
    owners = {"job": {f.name for f in fields(Job)}, "plan": {f.name for f in fields(Plan)}}
    for f in FIELDS:
        if f.origin in owners and f.name not in owners[f.origin]: raise ValueError(f"fields.py: {f.name} is not a {f.origin} attribute")
        if f.origin not in ("job", "plan", "run"): raise ValueError(f"fields.py: {f.name} has unknown origin {f.origin!r}")
    names = [f.name for f in FIELDS]
    if len(set(names)) != len(names): raise ValueError("fields.py: duplicate names")
