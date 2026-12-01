"""Write ordered diagnostics outside the gameplay thread."""
import json
import queue
import threading
import time

TRANSPORT_EVENTS = {'received', 'application_message', 'sent', 'self_position_updated',
                    'actor_motion_ack_sent', 'bot_ai_response_sent'}
FLUSH_INTERVAL=.25

class ServiceLog:
    def __init__(self, path):
        self.path = path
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
                    if record['event'] not in TRANSPORT_EVENTS:
                        print(encoded, flush=True)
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
    def __init__(self, path):
        self.path = path
        self.pending = queue.Queue(maxsize=4096)
        self.error = None
        self.dropped = 0
        self.thread = threading.Thread(target=self.run, name='packet-files', daemon=True)

    def __enter__(self):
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
        if self.error is not None:
            self.dropped+=1
            return
        try:self.pending.put_nowait(data)
        except queue.Full:self.dropped+=1

    def __exit__(self, *args):
        while self.thread.is_alive():
            try:
                self.pending.put(None, timeout=.1)
                break
            except queue.Full:continue
        self.thread.join()
