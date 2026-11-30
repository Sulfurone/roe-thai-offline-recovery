"""Environment clock readiness over the real encrypted loopback transport."""
import contextlib
import io
import json
from pathlib import Path
import queue
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import local_server
from tools.portable_launcher import service_arguments
from tpdu import decrypt,encrypt,frame,read_frame


class EnvironmentSessionTests(unittest.TestCase):
    def test_clock_waits_for_first_position_and_is_sent_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            with socket.socket() as reserved:
                reserved.bind(('127.0.0.1',0))
                port=reserved.getsockname()[1]
            defaults=['--seconds','8','--port',str(port),'--single-session',
                      '--environment-hour','12','--environment-ready-delay','.05']
            argv=['local_server.py', *service_arguments(defaults, root, initial_hour=23)]
            errors=queue.Queue()
            output=io.StringIO()

            def serve():
                try:
                    local_server.main()
                except BaseException as error:
                    errors.put(error)

            with patch.object(local_server,'__file__',str(root/'local_server.py')), \
                    patch('sys.argv',argv),contextlib.redirect_stdout(output):
                thread=threading.Thread(target=serve,daemon=True)
                thread.start()
                client=None
                deadline=time.monotonic()+2
                while time.monotonic()<deadline and thread.is_alive():
                    try:
                        client=socket.create_connection(('127.0.0.1',port),timeout=.2)
                        break
                    except OSError:
                        time.sleep(.02)
                self.assertIsNotNone(client,output.getvalue())
                with client:
                    client.settimeout(1)
                    client.sendall(frame(3,struct.pack('>IIII',3,0,3,1)+b'\0'))
                    command,extension,*_=read_frame(client)
                    self.assertEqual(command,8)
                    client.sendall(frame(9,extension))
                    self.assertEqual(read_frame(client)[0],4)
                    self.assertEqual(read_frame(client)[0],1)

                    def send(message,body):
                        packet=struct.pack('>IH',26+len(body),message)+bytes(16)+struct.pack('>I',message)+body
                        client.sendall(frame(0,body=encrypt(packet,bytes(16))))

                    send(0x0dcd,bytes(4))
                    send(0x0dcd,bytes(4))
                    client.settimeout(.12)
                    with self.assertRaises(socket.timeout):
                        read_frame(client)
                    send(0x002a,struct.pack('>I3i',1,100,200,300))
                    client.settimeout(1)
                    command,_,cipher,*_=read_frame(client)
                    self.assertEqual(command,0)
                    packet=decrypt(cipher,bytes(16))
                    self.assertEqual(struct.unpack_from('>H',packet,4)[0],0x4816)
                    self.assertEqual(struct.unpack_from('>I', packet, 10)[0], 23)
                    send(0x002a,struct.pack('>I3i',2,110,210,300))
                    client.settimeout(.15)
                    with self.assertRaises(socket.timeout):
                        read_frame(client)
                    client.sendall(frame(13))
                thread.join(5)
                self.assertFalse(thread.is_alive())
            if not errors.empty():
                raise errors.get()
            events=[json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual(sum(e['event']=='environment_clock_armed' for e in events),1)
            self.assertEqual(sum(e['event']=='environment_clock_sent' for e in events),1)

    def test_weather_waits_for_first_position_and_uses_native_dto(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            with socket.socket() as reserved:
                reserved.bind(('127.0.0.1',0))
                port=reserved.getsockname()[1]
            argv=['local_server.py','--seconds','8','--port',str(port),'--single-session',
                  '--environment-weather','12','--environment-weather-transition','15',
                  '--environment-weather-ready-delay','.05']
            errors=queue.Queue();output=io.StringIO()

            def serve():
                try:
                    local_server.main()
                except BaseException as error:
                    errors.put(error)

            with patch.object(local_server,'__file__',str(root/'local_server.py')), \
                    patch('sys.argv',argv),contextlib.redirect_stdout(output):
                thread=threading.Thread(target=serve,daemon=True);thread.start()
                client=None;deadline=time.monotonic()+5
                while time.monotonic()<deadline and thread.is_alive():
                    try:
                        client=socket.create_connection(('127.0.0.1',port),timeout=.2);break
                    except OSError:
                        time.sleep(.02)
                if client is None and not errors.empty():
                    raise errors.get()
                self.assertIsNotNone(client,output.getvalue())
                with client:
                    client.settimeout(1)
                    client.sendall(frame(3,struct.pack('>IIII',3,0,3,1)+b'\0'))
                    command,extension,*_=read_frame(client);self.assertEqual(command,8)
                    client.sendall(frame(9,extension))
                    self.assertEqual(read_frame(client)[0],4)
                    self.assertEqual(read_frame(client)[0],1)

                    def send_message(message,body):
                        packet=struct.pack('>IH',26+len(body),message)+bytes(16)+struct.pack('>I',message)+body
                        client.sendall(frame(0,body=encrypt(packet,bytes(16))))

                    send_message(0x002a,struct.pack('>I3i',1,100,200,300))
                    command,_,cipher,*_=read_frame(client)
                    self.assertEqual(command,0)
                    packet=decrypt(cipher,bytes(16))
                    self.assertEqual(struct.unpack_from('>H',packet,4)[0],0x4817)
                    self.assertEqual(packet[10:],struct.pack('>4I',0,12,15,0))
                    send_message(0x002a,struct.pack('>I3i',2,110,210,300))
                    client.settimeout(.15)
                    with self.assertRaises(socket.timeout):read_frame(client)
                    client.sendall(frame(13))
                thread.join(5);self.assertFalse(thread.is_alive())
            if not errors.empty():raise errors.get()
            events=[json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual(sum(e['event']=='environment_weather_armed' for e in events),1)
            self.assertEqual(sum(e['event']=='environment_weather_sent' for e in events),1)

    def test_pre_match_time_overrides_initial_clock_and_post_sync_reserves_next_match(self):
        import http.client
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ports = []
            for _ in range(2):
                with socket.socket() as reserved:
                    reserved.bind(('127.0.0.1', 0))
                    ports.append(reserved.getsockname()[1])
            game_port, ui_port = ports
            argv = ['local_server.py', '--seconds', '10', '--port', str(game_port),
                    '--control-ui-port', str(ui_port), '--single-session',
                    '--gameplay-prototype', '--environment-hour', '12',
                    '--environment-ready-delay', '.05']
            errors = queue.Queue(); output = io.StringIO()

            def serve():
                try:
                    local_server.main()
                except BaseException as error:
                    errors.put(error)

            def req(method='GET', body=None, token=None):
                with contextlib.closing(http.client.HTTPConnection('127.0.0.1', ui_port, timeout=2)) as conn:
                    headers = {'X-Control-Token': token} if token else {}
                    conn.request(method, '/api/commands' if method == 'POST' else '/api/state',
                                 json.dumps(body) if body is not None else None, headers)
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read())

            with patch.object(local_server, '__file__', str(root / 'local_server.py')), \
                    patch('sys.argv', argv), contextlib.redirect_stdout(output):
                thread = threading.Thread(target=serve, daemon=True); thread.start()
                client = None; deadline = time.monotonic() + 5
                while time.monotonic() < deadline and thread.is_alive():
                    try:
                        client = socket.create_connection(('127.0.0.1', game_port), timeout=.2); break
                    except OSError:
                        time.sleep(.02)
                self.assertIsNotNone(client, output.getvalue())
                with client:
                    client.settimeout(2)
                    client.sendall(frame(3, struct.pack('>IIII', 3, 0, 3, 1) + b'\0'))
                    _, ext, *_ = read_frame(client)
                    client.sendall(frame(9, ext))
                    self.assertEqual(read_frame(client)[0], 4)
                    self.assertEqual(read_frame(client)[0], 1)

                    # Set game time to 22:00 BEFORE entering map (while in lobby).
                    deadline = time.monotonic() + 2
                    state = {}
                    while time.monotonic() < deadline:
                        _, state = req()
                        if state.get('connected'):
                            break
                        time.sleep(.02)
                    self.assertTrue(state.get('connected'))
                    token = state['token']
                    self.assertEqual(req('POST', {'action': 'time', 'hour': 22}, token)[0], 202)
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        _, state = req()
                        if state.get('hour') == 22:
                            break
                        time.sleep(.02)
                    self.assertEqual(state['hour'], 22)
                    self.assertFalse(state['clock_synced'])

                    def send_msg(message, body):
                        packet = struct.pack('>IH', 26 + len(body), message) + bytes(16) + struct.pack('>I', message) + body
                        client.sendall(frame(0, body=encrypt(packet, bytes(16))))

                    send_msg(0x0dcd, bytes(4))
                    send_msg(0x002a, struct.pack('>I3i', 1, 100000, 200000, 6500))
                    command, _, cipher, *_ = read_frame(client)
                    self.assertEqual(command, 0)
                    packet = decrypt(cipher, bytes(16))
                    self.assertEqual(struct.unpack_from('>H', packet, 4)[0], 0x4816)
                    self.assertEqual(struct.unpack_from('>I', packet, 10)[0], 22)

                    # Changing time again after 0x4816 already synced should NOT send a dead duplicate 0x4816.
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        _, state = req()
                        if state.get('clock_synced'):
                            break
                        time.sleep(.05)
                    self.assertTrue(state['clock_synced'])
                    self.assertEqual(req('POST', {'action': 'time', 'hour': 4}, token)[0], 202)
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        _, state = req()
                        if state.get('hour') == 4:
                            break
                        time.sleep(.05)
                    self.assertEqual(state['hour'], 4)
                    client.settimeout(.2)
                    with self.assertRaises(socket.timeout):
                        read_frame(client)
                    client.sendall(frame(13))
                thread.join(5); self.assertFalse(thread.is_alive())
            if not errors.empty(): raise errors.get()
            events = [json.loads(line) for line in output.getvalue().splitlines()]
            clock_events = [e for e in events if e['event'] == 'environment_clock_sent']
            self.assertEqual(len(clock_events), 1)
            self.assertEqual(clock_events[0]['hour'], 22)


if __name__=='__main__':
    unittest.main()
