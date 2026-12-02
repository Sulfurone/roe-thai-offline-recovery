"""Write ordered diagnostics outside the gameplay thread."""
import json
import queue
import threading
import time

TRANSPORT_EVENTS = {'received', 'application_message', 'sent', 'self_position_updated',
                    'actor_motion_ack_sent', 'bot_ai_response_sent'}
LAUNCHER_EVENTS = {'listening','launcher_control_started','shell_launch_requested',
                   'handshake_challenge_verified','native_lobby_start_requested',
                   'client_closed','client_process_exit','connection_ended','finished'}
FLUSH_INTERVAL=.25

class ServiceLog:
    def __init__(self, path, *, verbose_console=True):
        self.path = path
        self.verbose_console = verbose_console
        self.pending = queue.Queue(maxsize=8192)
        self.error = None
        self.dropped = 0
        self.thread = threading.Thread(target=self.write, name='service-log', daemon=True)
        self.thread.start()

    def emit(self, record):
        if self.error is not None:
            self.dropped+=1
            return

        try:
            self.pending.put_nowait(record)
        except queue.Full:
            self.dropped+=1

    def write(self):
        try:
            with self.path.open('w', encoding='utf8') as output:
                flush_at=time.monotonic()+FLUSH_INTERVAL
                console_open=True
                while True:
                    try:
                        record = self.pending.get(timeout=max(0,flush_at-time.monotonic()))
                    except queue.Empty:
                        output.flush()
                        flush_at=time.monotonic()+FLUSH_INTERVAL
                        continue
                    if record is None:
                        return
                    encoded = json.dumps(record)
                    output.write(encoded + '\n')
                    event=record['event']
                    if (console_open and (event in LAUNCHER_EVENTS or event.endswith(('_error','_failed'))
                                         or self.verbose_console and event not in TRANSPORT_EVENTS)):
                        try:
                            print(encoded, flush=True)
                        except OSError:
                            console_open=False
                    if time.monotonic()>=flush_at:
                        output.flush()
                        flush_at=time.monotonic()+FLUSH_INTERVAL
        except Exception as error:
            self.error = error

    def close(self):
        while self.thread.is_alive():
            try:
                self.pending.put(None, timeout=.1)
                break
            except queue.Full:
                continue
        self.thread.join()


class CaptureFile:
    def __init__(self, path, *, enabled=True):
        self.path = path
        self.pending = queue.Queue(maxsize=4096) if enabled else None
        self.error = None
        self.dropped = 0
        self.thread = threading.Thread(target=self.run, name='packet-files', daemon=True) if enabled else None

    def __enter__(self):
        if self.thread is not None:
            self.thread.start()
        return self

    def run(self):
        try:
            with self.path.open('ab') as output:
                flush_at=time.monotonic()+FLUSH_INTERVAL
                while True:
                    try:
                        data = self.pending.get(timeout=max(0,flush_at-time.monotonic()))
                    except queue.Empty:
                        output.flush()
                        flush_at=time.monotonic()+FLUSH_INTERVAL
                        continue
                    if data is None:
                        return
                    output.write(data)
                    if time.monotonic()>=flush_at:
                        output.flush()
                        flush_at=time.monotonic()+FLUSH_INTERVAL
        except Exception as error:
            self.error = error

    def write(self, data):
        if self.pending is None:
            return
        if self.error is not None:
            self.dropped+=1
            return
        try:self.pending.put_nowait(data)
        except queue.Full:self.dropped+=1

    def __exit__(self, *args):
        if self.thread is None:
            return
        while self.thread.is_alive():
            try:
                self.pending.put(None, timeout=.1)
                break
            except queue.Full:continue
        self.thread.join()
