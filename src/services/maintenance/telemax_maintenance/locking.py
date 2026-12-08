"""OS-backed process lock; the lock file must never be deleted to unlock it."""

import os
from contextlib import contextmanager
from pathlib import Path

from telemax_maintenance.errors import OperationBusy

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@contextmanager
def deployment_lock(path: Path, *, blocking: bool = False):
    """Hold one exclusive deployment lock across the whole operation.

    Linux uses flock; Windows locking exists for local development and tests.
    The OS releases the lock after process termination, including SIGKILL.
    """
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    acquired = False
    try:
        if os.name == "nt":
            # Lock one byte even when the file was just created empty.
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
            os.lseek(descriptor, 0, os.SEEK_SET)
            mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            try:
                msvcrt.locking(descriptor, mode, 1)
            except OSError as exc:
                raise OperationBusy("Deployment lock is held") from exc
        else:
            mode = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            try:
                fcntl.flock(descriptor, mode)
            except BlockingIOError as exc:
                raise OperationBusy("Deployment lock is held") from exc
        acquired = True
        yield descriptor
    finally:
        if acquired:
            if os.name == "nt":
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)
