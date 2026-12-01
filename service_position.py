"""Poll the validated coordinate feed without blocking socket dispatch."""
import threading
import time


class BufferedPositionFeed:
    def __init__(self, feed):
        self.feed = feed
        self.latest = None
        self.sequence = 0
        self.pid = None
        self.status = None
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.poll, name='position-files', daemon=True)
        self.thread.start()

    def poll(self):
        while not self.stopped.is_set():
            started = time.monotonic()
            position = self.feed.take()
            if position is not None and time.monotonic() - started <= 1:
                self.latest = (started, position, self.feed.sequence,
                               self.feed.pid, self.feed.status)
            self.stopped.wait(.05)

    def take(self):
        sample = self.latest
        if sample is None or time.monotonic() - sample[0] > 1 or sample[2] <= self.sequence:
            return None
        _, position, self.sequence, self.pid, self.status = sample
        return position

    def close(self):
        self.stopped.set()
        self.thread.join(timeout=.5)


class ClientExitStatus:
    """Query the process identified by the local coordinate feed."""

    def __init__(self):
        import _winapi

        self.api = _winapi
        self.pid = self.handle = None

    def attach(self, pid):
        if not pid or self.pid == pid:
            return
        self.close()
        self.pid = pid
        try:
            access = 0x1000 | self.api.SYNCHRONIZE  # PROCESS_QUERY_LIMITED_INFORMATION
            self.handle = self.api.OpenProcess(access, False, pid)
        except OSError:
            pass

    def take(self, timeout_ms=0):
        if self.handle is None:
            return None
        try:
            if self.api.WaitForSingleObject(self.handle, timeout_ms) != self.api.WAIT_OBJECT_0:
                return None
            code = self.api.GetExitCodeProcess(self.handle)
        except OSError:
            self.close()
            return None
        self.close()
        return dict(client_pid=self.pid, exit_code=code, exit_code_hex=f'0x{code:08X}')

    def close(self):
        if self.handle is not None:
            self.api.CloseHandle(self.handle)
            self.handle = None
