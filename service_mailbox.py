"""Keep menu command/status file I/O off the gameplay thread."""
import threading


class BufferedMailbox:
    def __init__(self, mailbox, hub):
        self.mailbox, self.hub = mailbox, hub
        self.latest = None
        self.error = None
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.run, name='menu-files', daemon=True)
        self.thread.start()

    def run(self):
        while True:
            try:
                self.mailbox.poll(self.hub)
                snapshot = self.latest
                if snapshot is not None:
                    self.mailbox.publish(snapshot)
            except (OSError, ValueError) as error:
                self.error = error
            else:
                self.error = None
            if self.stopped.wait(.25 if self.error is not None else .05):
                if self.latest is not None:
                    try:
                        self.mailbox.publish(self.latest)
                    except (OSError, ValueError):
                        pass
                return

    def status_error(self):
        error = self.error
        return str(error) if error is not None else None

    def publish(self, snapshot):
        self.latest = snapshot

    def close(self):
        self.stopped.set()
        self.thread.join()
