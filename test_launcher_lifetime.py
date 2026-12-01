"""Exercise the desktop launcher's real standard-input lifetime argument."""
import json
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import tempfile
from threading import Thread
import unittest

from tpdu import frame,read_frame
from service_position import ClientExitStatus


class LauncherLifetimeTests(unittest.TestCase):
    @unittest.skipUnless(os.name=='nt','Windows process exit status')
    def test_observed_client_exit_code_is_reported_once(self):
        status=ClientExitStatus()
        with subprocess.Popen([sys.executable,'-c','import sys; sys.stdin.read(); sys.exit(23)'],
                              stdin=subprocess.PIPE) as process:
            try:
                status.attach(process.pid)
                self.assertIsNone(status.take())
                process.stdin.close()
                self.assertEqual(status.take(3000),dict(client_pid=process.pid,exit_code=23,
                                                       exit_code_hex='0x00000017'))
                self.assertIsNone(status.take())
            finally:
                status.close()
                process.stdin.close()

    def test_pipe_close_stops_an_idle_listener(self):
        self.check_pipe_lifetime(connected=False)

    def test_pipe_close_stops_an_authenticated_idle_connection(self):
        self.check_pipe_lifetime(connected=True)

    def check_pipe_lifetime(self,*,connected):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            (root/'recovery').mkdir()
            with socket.socket() as reservation:
                reservation.bind(('127.0.0.1',0))
                port=reservation.getsockname()[1]
            bootstrap=('import sys; sys.path.insert(0,sys.argv.pop(1)); import local_server; '
                       'local_server.__file__=sys.argv.pop(1); local_server.main()')
            command=[sys.executable,'-u','-B','-c',bootstrap,str(Path(__file__).resolve().parent),
                     str(root/'recovery/local_server.py'),'--stop-on-stdin-close',
                     '--seconds','30','--port',str(port)]
            process=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT,text=True,encoding='utf-8')
            output=queue.Queue()
            def collect():
                for line in process.stdout:
                    output.put(line)
            reader=Thread(target=collect,daemon=True)
            reader.start()
            client=None
            try:
                while True:
                    line=output.get(timeout=6)
                    if line.startswith('{') and json.loads(line).get('event')=='listening':
                        break
                    self.assertIsNone(process.poll(),line)
                # A still-open pipe containing a byte also keeps the service alive.
                process.stdin.write('x')
                process.stdin.flush()
                if connected:
                    client=socket.create_connection(('127.0.0.1',port),timeout=2)
                    client.sendall(frame(3,bytes.fromhex('00000003000000000000000300000001')+b'\0'))
                    command,extension,*_=read_frame(client)
                    self.assertEqual(command,8)
                    client.sendall(frame(9,extension))
                    self.assertEqual(read_frame(client)[0],4)
                    self.assertEqual(read_frame(client)[0],1)
                self.assertIsNone(process.poll())
                process.stdin.close()
                self.assertEqual(process.wait(timeout=4),0)
                with socket.socket() as probe:
                    probe.bind(('127.0.0.1',port))
            finally:
                if client is not None:client.close()
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=3)
                if not process.stdin.closed:process.stdin.close()
                reader.join(timeout=2)
                process.stdout.close()
