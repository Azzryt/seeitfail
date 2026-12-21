"""Replacing one exact piece of text in a file, and putting the file back."""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import pathlib
import tempfile
from collections.abc import Iterator
from typing import BinaryIO

# A copy of a file's original is named COPY_PREFIX, a random part, a hyphen
# and the file's name.  Its record has the same name after RECORD_PREFIX, and
# ends in RECORD_SUFFIX.  The random part never holds a hyphen, so no copy's
# name starts with RECORD_PREFIX.
COPY_PREFIX = "seeitfail-"
RECORD_PREFIX = "seeitfail-record-"
RECORD_SUFFIX = ".json"
RECORD_FORMAT = 1
_LOCKED_BYTE = 1 << 30


class RestoreError(RuntimeError):
    """A file could not be put back the way it was."""


def mutated(original: bytes, old: str, new: str, where: str) -> tuple[bytes | None, str]:
    """The file's content with [old] replaced by [new], or None and the reason.

    [old] must appear exactly once: text found nowhere breaks nothing, and
    text found twice could break the wrong place.  Line breaks in [old] and
    [new] are written in the file's own style, so a spec written with LF
    line breaks also works on a checkout that has CRLF.  [where] names the
    file in the reason.
    """
    try:
        text = original.decode("utf-8")
    except UnicodeDecodeError:
        return None, f"{where} is not UTF-8 text"
    newline = "\r\n" if "\r\n" in text else "\n"
    old = old.replace("\r\n", "\n").replace("\n", newline)
    new = new.replace("\r\n", "\n").replace("\n", newline)
    count = text.count(old)
    if count == 0:
        return None, f'the "old" text is not in {where}'
    if count > 1:
        return None, f'the "old" text appears {count} times in {where}; it must appear exactly once'
    return text.replace(old, new).encode("utf-8"), ""


@contextlib.contextmanager
def applied(path: pathlib.Path, original: bytes, changed: bytes) -> Iterator[None]:
    """Write [changed] to [path] for the length of the block, then put [original] back.

    A copy of the original is also kept in the temp folder until the file has
    been read back and matches it byte for byte, so even a run that is killed
    outright leaves a way back.  Beside the copy, before the file is changed,
    a record says which file it came from and what was written over it, for
    ``seeitfail restore``.  The run holds a lock on the record while the
    block lasts, which ends with the run however it ends, so a record nobody
    holds was left by a run that has stopped.
    """
    with tempfile.NamedTemporaryFile(
        prefix=COPY_PREFIX, suffix=f"-{path.name}", delete=False
    ) as handle:
        handle.write(original)
        _settle(handle)
    backup = pathlib.Path(handle.name)
    record = record_of(backup)
    try:
        held = _write_record(record, path, original, changed)
    except BaseException:
        backup.unlink()
        raise
    try:
        path.write_bytes(changed)
        yield
    finally:
        problem = _restore(path, original, changed)
        if problem:
            held.close()
            raise RestoreError(
                f"{path} could not be put back ({problem}); its original content is in {backup}"
            )
        # The copy goes first: a record left without its copy is cleared by
        # restore once the file reads as the original, which it now does.
        backup.unlink()
        held.close()
        record.unlink()


def record_of(copy: pathlib.Path) -> pathlib.Path:
    """The record that goes with the copy at [copy]."""
    return copy.with_name(RECORD_PREFIX + copy.name[len(COPY_PREFIX) :] + RECORD_SUFFIX)


def copy_of(record: pathlib.Path) -> pathlib.Path:
    """The copy that goes with the record at [record]."""
    return record.with_name(COPY_PREFIX + record.name[len(RECORD_PREFIX) : -len(RECORD_SUFFIX)])


def digest(content: bytes) -> str:
    """The SHA-256 of [content], as a record holds it."""
    return hashlib.sha256(content).hexdigest()


def lock(handle: BinaryIO) -> bool:
    """Take the lock on the open record [handle] without waiting: True when it was free.

    The system drops the lock when the process that took it ends, even by a
    kill or a power cut, so the lock tells a record still in use from one a
    stopped run left.  On Windows the locked byte lies far past the record's
    end, because Windows refuses to read a locked byte: a record in use can
    still be read, to learn which file its run is changing.
    """
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(_LOCKED_BYTE)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    finally:
        handle.seek(0)
    return True


def _write_record(
    record: pathlib.Path, path: pathlib.Path, original: bytes, changed: bytes
) -> BinaryIO:
    """Write the record of [path] at [record], locked, and return it still open and held."""
    content = {
        "seeitfail": RECORD_FORMAT,
        "file": os.path.abspath(path),
        "original": digest(original),
        "written": digest(changed),
        "pid": os.getpid(),
        "at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
    }
    # Held open, and locked, until the file is back.
    handle = open(record, "x+b")  # noqa: SIM115
    try:
        # Locked before a byte is written: a record still being written is never free.
        if not lock(handle):
            raise OSError(f"could not lock {record}")
        handle.write(json.dumps(content, indent=2).encode("utf-8") + b"\n")
        _settle(handle)
    except BaseException:
        handle.close()
        record.unlink()
        raise
    return handle


def _settle(handle: BinaryIO) -> None:
    """Make what was written to [handle] reach the disk, so a power cut cannot lose it."""
    handle.flush()
    os.fsync(handle.fileno())


def _restore(path: pathlib.Path, original: bytes, changed: bytes) -> str:
    """Put [original] back in [path]: an empty string, or what went wrong.

    Only a file that still holds [changed] is written.  One that holds
    something else was saved during the run by an editor, a formatter or
    another program, and writing [original] over it would lose that edit, so
    it is left as it is.
    """
    try:
        now = path.read_bytes()
        if now == changed:
            path.write_bytes(original)
        elif now != original:
            return "something else changed it during the run, so it was left as it is"
        if path.read_bytes() != original:
            return "it reads back different"
    except OSError as exc:
        return exc.strerror or str(exc)
    return ""
