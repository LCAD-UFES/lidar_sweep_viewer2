# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
# google-cloud-storage and google-auth ship no type information; their results are cast at this boundary and nowhere else.
import io, os, warnings
from typing import TYPE_CHECKING, BinaryIO, cast, override
warnings.filterwarnings("ignore", module=r"google\.")   # user ADC carries no quota project; harmless for reads
from google.auth import load_credentials_from_file
from google.cloud import storage
from google.cloud.storage.blob import Blob
from google.cloud.storage.bucket import Bucket
from .base import Source
if TYPE_CHECKING: from _typeshed import WriteableBuffer

FOLDERS = ("training", "validation", "testing")   # where the bucket keeps the file; not a dataset split (DESIGN.md)

class GcsSource(Source):
    # credentials: path to an ADC json (gcloud auth application-default login) or a service-account json
    def __init__(self, credentials: str, bucket: str = "waymo_open_dataset_v_2_0_1", component: str = "lidar") -> None:
        creds, _ = load_credentials_from_file(credentials)
        self.bucket: Bucket = storage.Client(project="lsv2", credentials=creds).bucket(bucket)   # project is a placeholder: user ADC has none
        self.component: str = component

    @override
    def resolve(self, sid: str) -> tuple[str, int]:
        for folder in FOLDERS:
            blob = self.bucket.get_blob(f"{folder}/{self.component}/{sid}.parquet")
            if blob is not None: return f"gs://{self.bucket.name}/{cast(str, blob.name)}", cast(int, blob.size)
        raise FileNotFoundError(f"{sid}: no {self.component} parquet under {FOLDERS} in gs://{self.bucket.name}")

    def _blob(self, obj: str) -> Blob: return self.bucket.blob(obj.removeprefix(f"gs://{self.bucket.name}/"))

    @override
    def fetch(self, obj: str, dst: str) -> None:
        self._blob(obj).download_to_filename(dst + ".part")
        os.replace(dst + ".part", dst)

    @override
    def open(self, obj: str, size: int) -> BinaryIO: return io.BufferedReader(_Ranges(self._blob(obj), size))

    @override
    def root(self) -> str: return f"gs://{self.bucket.name}"

class _Ranges(io.RawIOBase):
    # one HTTP range request per read: Blob.open() prefetches 40 MiB per seek, and scanning the few kB of key and shape
    # columns of one segment took 18.6 s with it vs ~2.5 s (9 requests) like this (measured 2026-11-29)
    def __init__(self, blob: Blob, size: int) -> None:
        super().__init__(); self.blob: Blob = blob; self.size: int = size; self.pos: int = 0
    @override
    def readable(self) -> bool: return True
    @override
    def seekable(self) -> bool: return True
    @override
    def tell(self) -> int: return self.pos
    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self.pos = (0, self.pos, self.size)[whence] + offset
        return self.pos
    @override
    def readinto(self, buffer: "WriteableBuffer", /) -> int:
        n = min(memoryview(buffer).nbytes, self.size - self.pos)
        if n <= 0: return 0
        data = self.blob.download_as_bytes(start=self.pos, end=self.pos + n - 1)
        memoryview(buffer).cast("B")[:len(data)] = data; self.pos += len(data)
        return len(data)
