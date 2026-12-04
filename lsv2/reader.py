# pyright: reportUnknownMemberType=false
# pyarrow-stubs types ListArray.values/offsets and iter_batches' list parameters as bare generics; the numpy views taken
# from them are cast to concrete dtypes below, which is where the real contract lives.
from typing import BinaryIO, cast
import numpy as np, numpy.typing as npt, pyarrow as pa, pyarrow.parquet as pq

# Waymo Open Dataset v2 lidar component (https://github.com/waymo-research/waymo-open-dataset, v2 parquet schema)
TS, LASER = "key.frame_timestamp_micros", "key.laser_name"
LASER_NAMES = {1: "TOP", 2: "FRONT", 3: "SIDE_LEFT", 4: "SIDE_RIGHT", 5: "REAR"}   # dataset.proto LaserName; one parquet row each per frame
CHANNELS = ("range", "intensity", "elongation", "is_in_no_label_zone")             # range image channels, in order
TOP_LASER, RETURN, RANGE_CHANNEL = 1, 1, 0
VALUES, SHAPE = (f"[LiDARComponent].range_image_return{RETURN}.{part}" for part in ("values", "shape"))
# report text, derived from the constants above so that it names exactly what is read
SENSOR = f"{LASER_NAMES[TOP_LASER]} lidar"
FIELD = f"{CHANNELS[RANGE_CHANNEL]}, {('first', 'second')[RETURN - 1]} return"

Sweep = tuple[int, int, int]                  # (timestamp_micros, height, width) as the file declares it
Frame = tuple[int, npt.NDArray[np.float32]]   # (timestamp_micros, range in metres [H, W]; -1 = no return)

def _top(laser: object) -> npt.NDArray[np.intp]: return np.flatnonzero(np.equal(cast(npt.NDArray[np.int8], laser), TOP_LASER))

def scan(f: str | BinaryIO) -> list[Sweep]:
    # every TOP sweep, sorted by time; reads the three small key/shape columns, not the images
    t = pq.ParquetFile(f).read(columns=[TS, LASER, SHAPE])
    t = t.take(_top(t.column(LASER).to_numpy()))
    shapes, timestamps = cast(list[list[int]], t.column(SHAPE).to_pylist()), cast(list[int], t.column(TS).to_pylist())
    return sorted((ts, s[0], s[1]) for ts, s in zip(timestamps, shapes))

def top_range_frames(path: str, shape: tuple[int, int]) -> list[Frame]:
    # frames of the TOP laser, first return, sorted by time; every sweep must have the plan's shape
    frames: list[Frame] = []
    for batch in pq.ParquetFile(path).iter_batches(batch_size=8, columns=[TS, LASER, VALUES, SHAPE]):
        top = _top(batch.column(LASER).to_numpy())
        if top.size == 0: continue
        b = batch.take(top)
        values = cast("pa.ListArray[pa.ListScalar[pa.DataType]]", b.column(VALUES))   # stub-only generic: quoted so it is not evaluated at run time
        flat = cast(npt.NDArray[np.float32], values.values.to_numpy(zero_copy_only=False))
        offsets = cast(list[int], values.offsets.to_numpy().tolist())
        shapes = cast(list[list[int]], b.column(SHAPE).to_pylist())
        timestamps = cast(list[int], b.column(TS).to_pylist())
        for k, ts in enumerate(timestamps):
            h, w, c = shapes[k]
            if (h, w) != shape: raise ValueError(f"{path}: TOP sweep at {ts} is {h}x{w}, the plan expects {shape[0]}x{shape[1]}")
            image = flat[offsets[k]:offsets[k + 1]].reshape(h, w, c)
            frames.append((ts, image[..., RANGE_CHANNEL].astype(np.float32)))
    frames.sort(key=lambda f: f[0])
    return frames
