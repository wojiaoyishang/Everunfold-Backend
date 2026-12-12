"""Spool authenticated streams outside the served directory; keep only each chunk in memory."""

import hashlib
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from uuid import UUID, uuid4

from anyio import to_thread


def staging_directory(root: Path) -> Path:
    return root.resolve().parent / ".everunfold-media-work" / "local" / "staging"


def lock_partial(stream: BinaryIO) -> None:
    # Lock beyond the maximum upload size on Windows so readers can inspect the payload.
    if sys.platform == "win32":
        import msvcrt

        where = stream.tell()
        try:
            stream.seek(1 << 30)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        finally:
            stream.seek(where)
    else:
        import fcntl

        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def temporary_upload(root: Path, identity: UUID | None) -> Iterator[tuple[Path, BinaryIO]]:
    folder = staging_directory(root)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = (str(identity) + "." if identity else "") + str(uuid4()) + ".part"
    path = folder / name
    stream = path.open("xb")
    try:
        lock_partial(stream)
        yield path, stream
    finally:
        stream.close()
        path.unlink(missing_ok=True)


@dataclass(frozen=True)
class ReceivedUpload:
    path: Path
    size: int
    digest: str


@asynccontextmanager
async def receive_upload(
    root: Path,
    identity: UUID | None,
    chunks: AsyncIterator[bytes],
    check_size: Callable[[int], None],
) -> AsyncIterator[ReceivedUpload]:
    digest = hashlib.sha256()
    size = 0
    with temporary_upload(root, identity) as (path, stream):

        def write(chunk: bytes) -> None:
            stream.write(chunk)
            digest.update(chunk)

        async for chunk in chunks:
            size += len(chunk)
            check_size(size)
            await to_thread.run_sync(write, chunk)
        await to_thread.run_sync(stream.flush)
        yield ReceivedUpload(path, size, digest.hexdigest())
