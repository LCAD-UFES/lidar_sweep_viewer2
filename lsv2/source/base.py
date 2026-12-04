import os
from abc import ABC, abstractmethod
from typing import BinaryIO

# Segment source interface (DESIGN.md "Segment source"): the cache dir is the only entry point of the pipeline.
# resolve(sid) -> (object, size): a provenance string of where the file comes from and its exact byte size
# fetch(object, dst): makes dst complete, atomically (write to dst + ".part", then rename)
# root(): where the source's objects live (e.g. gs://bucket); the report shows each segment's folder relative to it
# open(object, size): random-access read of the file without fetching it, for the plan's scan of every sweep's shape and timestamp
class Source(ABC):
    @abstractmethod
    def resolve(self, sid: str) -> tuple[str, int]: ...
    @abstractmethod
    def fetch(self, obj: str, dst: str) -> None: ...
    @abstractmethod
    def open(self, obj: str, size: int) -> BinaryIO: ...
    @abstractmethod
    def root(self) -> str: ...

def cache_path(cache_dir: str, sid: str) -> str: return os.path.join(cache_dir, f"{sid}.parquet")

def available(cache_dir: str, sid: str, size: int) -> bool:
    p = cache_path(cache_dir, sid)
    return os.path.exists(p) and os.path.getsize(p) == size
