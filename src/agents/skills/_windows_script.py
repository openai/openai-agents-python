"""Launch a trusted script and its descendants in a disposable Windows job."""

from __future__ import annotations

import sys

if __name__ == "__main__" and sys.platform == "win32":
    import ctypes
    import os
    import subprocess
    import threading
    from ctypes.wintypes import HANDLE

    # Join the job before any script can spawn a child. The job also owns this launcher.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = HANDLE
    job = HANDLE(kernel.CreateJobObjectW(None, None))
    if not job or not kernel.AssignProcessToJobObject(job, HANDLE(-1)):
        raise ctypes.WinError(ctypes.get_last_error())

    def stop_on_disconnect() -> None:
        # This pipe is private to the SDK and launcher. The script gets no input.
        try:
            os.read(0, 1)
        finally:
            kernel.TerminateJobObject(job, 1)

    threading.Thread(target=stop_on_disconnect, daemon=True).start()
    status = 1
    try:
        status = subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL)
    finally:
        kernel.TerminateJobObject(job, status)
    raise SystemExit(status)
