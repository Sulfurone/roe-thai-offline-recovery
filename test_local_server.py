"""Integration regression: explicit create bodies must not crash after sending."""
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
from thai_profile import LocalCharacter
from tpdu import decrypt, encrypt, frame, read_frame


class ExplicitCreateResponseTests(unittest.TestCase):
    def test_native_creation_persists_appearance_and_reuses_the_compatible_actor(self):
        key = bytes(16)
        uid = 0x1000000000100
        template_look = bytes(140)
        name = '本地角色'.encode('utf-8') + b'\0'
        name_field = struct.pack('>I', len(name)) + name
        look = bytearray(180)
        struct.pack_into('>2I', look, 0, 1, 101)
        struct.pack_into('>I', look, 136, 1)
        struct.pack_into('>I', look, 140, 24)
        record_start = struct.pack('>QI', uid, 0)
        before_look = struct.pack('>I', 1)
        record_end = struct.pack('>2I', 1, 16006) + bytes(44)
        header = struct.pack('>III', 0, 1, 1)
        template_world = (header + record_start + struct.pack('>I', 2) + b'T\0' + before_look
                          + template_look + struct.pack('>I', 1) + record_end + bytes(18))
        expected_record = record_start + name_field + before_look + look + struct.pack('>I', 2) + record_end
        template_team = struct.pack('>IQIQIIQI', 0, 1, 0, uid, 0, 1, uid, 2) + b'T\0' + bytes(12)
        scene_header = bytes(28) + struct.pack('>Q', uid)
        scene_suffix = struct.pack('>3i', 200, 204800, 75000) + bytes(80)
        template_scene = scene_header + struct.pack('>I', 2) + b'T\0' + template_look + before_look + scene_suffix
        errors = queue.Queue()

        def serve():
            try:
                local_server.main()
            except BaseException as error:
                errors.put(error)

        def send(client, mid, body=b''):
            packet = struct.pack('>IH16xI', 26 + len(body), mid, mid) + body
            client.sendall(frame(0, body=encrypt(packet, key)))

        def receive(client, mid):
            command, _, cipher, *_ = read_frame(client)
            self.assertEqual(command, 0)
            packet = decrypt(cipher, key)
            self.assertEqual(packet[:10], struct.pack('>IHI', 1, mid, mid))
            return packet[10:]

        with tempfile.TemporaryDirectory() as temporary:
            recovery = Path(temporary) / 'recovery'
            recovery.mkdir()
            world_file, team_file, profile = (recovery / filename for filename in ('world.bin', 'team.bin', 'char.json'))
            world_file.write_bytes(template_world)
            team_file.write_bytes(template_team)
            scene_file = recovery / 'scene.bin'
            scene_file.write_bytes(template_scene)
            for existing in (False, True):
                with socket.socket() as reservation:
                    reservation.bind(('127.0.0.1', 0))
                    port = reservation.getsockname()[1]
                argv = ['local_server.py', '--seconds', '4', '--port', str(port), '--single-session',
                        '--compact-responses', '--native-lobby', '--world-body-file', str(world_file),
                        '--team-body-file', str(team_file), '--character-profile-file', str(profile),
                        '--push-after-team', f'0x0dcf:{scene_file}']
                with patch.object(local_server, '__file__', str(recovery / 'local_server.py')), \
                     patch('sys.argv', argv), contextlib.redirect_stdout(io.StringIO()):
                    thread = threading.Thread(target=serve, daemon=True)
                    thread.start()
                    deadline = time.monotonic() + 3
                    client = None
                    while time.monotonic() < deadline and thread.is_alive():
                        try:
                            client = socket.create_connection(('127.0.0.1', port), timeout=.3)
                            break
                        except OSError:
                            time.sleep(.02)
                    if not errors.empty():
                        raise errors.get()
                    self.assertIsNotNone(client)
                    with client:
                        client.settimeout(2)
                        client.sendall(frame(3, struct.pack('>IIII', 3, 0, 3, 1) + b'\0'))
                        command, extension, *_ = read_frame(client)
                        self.assertEqual(command, 8)
                        client.sendall(frame(9, extension))
                        self.assertEqual(read_frame(client)[0], 4)
                        self.assertEqual(read_frame(client)[0], 1)
                        send(client, 0x02e4)
                        if existing:
                            self.assertEqual(receive(client, 0x02ef), header + expected_record + bytes(18))
                        else:
                            self.assertEqual(receive(client, 0x02ef), header[:8] + bytes(22))
                            send(client, 0x02f9, bytes(4) + name_field + bytes(24))
                            self.assertEqual(struct.unpack_from('>I', receive(client, 0x0303))[0], 1)
                            self.assertFalse(profile.exists())
                            create = bytes(4) + name_field + look + struct.pack('>3I', 1, 2, 0) + bytes(8)
                            send(client, 0x02f9, create)
                            self.assertEqual(receive(client, 0x0303), bytes(4) + expected_record + bytes(8))
                            self.assertEqual(receive(client, 0x02ef), header + expected_record + bytes(18))
                            self.assertEqual(LocalCharacter.load(profile), LocalCharacter(name, bytes(look), 2))
                            send(client, 0x02f9, create)
                        send(client, 0x702f, b'\0')
                        team = receive(client, 0x7030)
                        self.assertEqual(team[40:], name_field + bytes(12))
                        send(client, 0x6e29, struct.pack('>I', 3))
                        while True:
                            command, _, cipher, *_ = read_frame(client)
                            self.assertEqual(command, 0)
                            packet = decrypt(cipher, key)
                            mid = struct.unpack_from('>H', packet, 4)[0]
                            if mid == 0x0dcf:
                                break
                            self.assertIn(mid, (0x701e, 0x05fb, 0x3e82))
                        self.assertEqual(packet[10:], scene_header + name_field + look + struct.pack('>I', 2) + scene_suffix)
                        client.sendall(frame(13))
                    thread.join(3)
                    self.assertFalse(thread.is_alive())
                if not errors.empty():
                    raise errors.get()

    def test_explicit_body_sources_keep_the_server_alive(self):
        for source, expected_mode in [('file', 'body-file'), ('zeros', 'zeros:4')]:
            with self.subTest(source=source), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                recovery = root / 'recovery'
                recovery.mkdir()
                body_file = recovery / 'response.bin'
                expected = b'\x00\x00\x00\x01' if source == 'file' else bytes(4)
                body_file.write_bytes(expected)
                team_file = recovery / 'team.bin'
                team_body = bytes(36)
                team_file.write_bytes(team_body)
                enter_file = recovery / 'enter.bin'
                enter_body = struct.pack('>IQIB', 1, 256, 0, 1) + bytes(8)
                enter_file.write_bytes(enter_body)
                with socket.socket() as reservation:
                    reservation.bind(('127.0.0.1', 0))
                    port = reservation.getsockname()[1]
                argv = ['local_server.py', '--seconds', '1', '--port', str(port),
                        '--probe-create-response']
                argv += (['--create-body-file', str(body_file)] if source == 'file'
                         else ['--create-zeros', '4'])
                argv += ['--team-body-file', str(team_file), '--enter-body-file', str(enter_file)]
                argv += ['--push-after-load-success', f'0x05fb:{body_file}']
                argv += ['--push-after-map-load', f'0x654b:{body_file}']
                argv += ['--push-after-player-ready', f'0x04a0:{body_file}']
                errors = queue.Queue()
                output = io.StringIO()

                def serve():
                    try:
                        local_server.main()
                    except BaseException as error:
                        errors.put(error)

                with patch.object(local_server, '__file__', str(recovery / 'local_server.py')), \
                     patch('sys.argv', argv), contextlib.redirect_stdout(output):
                    thread = threading.Thread(target=serve, daemon=True)
                    thread.start()
                    deadline = time.monotonic() + 3
                    client = None
                    while time.monotonic() < deadline:
                        try:
                            client = socket.create_connection(('127.0.0.1', port), timeout=.3)
                            break
                        except OSError:
                            if not thread.is_alive():
                                break
                            time.sleep(.02)
                    self.assertIsNotNone(client, output.getvalue())
                    with client:
                        client.settimeout(2)
                        client.sendall(frame(3, struct.pack('>IIII', 3, 0, 3, 1) + b'\0'))
                        command, extension, *_ = read_frame(client)
                        self.assertEqual(command, 8)
                        client.sendall(frame(9, extension))
                        self.assertEqual(read_frame(client)[0], 4)
                        self.assertEqual(read_frame(client)[0], 1)
                        request_body = bytes(4) + struct.pack('>I', 2) + b'N\0' + bytes(1240)
                        request = (struct.pack('>IH', 26 + len(request_body), 0x02F9)
                                   + bytes(16) + struct.pack('>I', 0x02F9) + request_body)
                        client.sendall(frame(0, body=encrypt(request, bytes(16))))
                        command, _, cipher, *_ = read_frame(client)
                        self.assertEqual(command, 0)
                        self.assertEqual(decrypt(cipher, bytes(16)),
                                         struct.pack('>IHI', 1, 0x0303, 0x0303) + expected)
                        # Feature objects must arrive after map loading, once
                        # per connection. A duplicate ready request must not
                        # reset the inventory while the player is interacting.
                        load = struct.pack('>IH', 27, 0x0dcd) + bytes(16) + struct.pack('>I', 0x0dcd) + b'\0'
                        client.sendall(frame(0, body=encrypt(load, bytes(16))))
                        _, _, cipher, *_ = read_frame(client)
                        self.assertEqual(decrypt(cipher, bytes(16)),
                                         struct.pack('>IHI', 1, 0x05fb, 0x05fb) + expected)
                        client.sendall(frame(0, body=encrypt(load, bytes(16))))
                        _, _, cipher, *_ = read_frame(client)
                        self.assertEqual(decrypt(cipher, bytes(16)),
                                         struct.pack('>IHI', 1, 0x654b, 0x654b) + expected)
                        move = struct.pack('>IH',42,0x002a)+bytes(16)+struct.pack('>I',0x002a)+bytes(16)
                        client.sendall(frame(0,body=encrypt(move,bytes(16))))
                        _,_,cipher,*_ = read_frame(client)
                        self.assertEqual(decrypt(cipher,bytes(16)),
                                         struct.pack('>IHI',1,0x04a0,0x04a0)+expected)
                        client.sendall(frame(0,body=encrypt(move,bytes(16))))
                        for outgoing, incoming, expected_body in [
                            (0x702f, 0x7030, team_body), (0x0320, 0x032b, enter_body)
                        ]:
                            request = (struct.pack('>IH', 27, outgoing) + bytes(16)
                                       + struct.pack('>I', outgoing) + bytes(1))
                            client.sendall(frame(0, body=encrypt(request, bytes(16))))
                            command, _, cipher, *_ = read_frame(client)
                            self.assertEqual(command, 0)
                            self.assertEqual(decrypt(cipher, bytes(16)),
                                             struct.pack('>IHI', 1, incoming, incoming) + expected_body)
                        client.sendall(frame(13))
                    thread.join(3)
                    self.assertFalse(thread.is_alive(), 'Server did not end after the deadline')
                if not errors.empty():
                    raise errors.get()
                events = [json.loads(line) for line in output.getvalue().splitlines()]
                responses = [event for event in events
                             if event['event'] == 'experimental_create_response_sent']
                self.assertEqual(len(responses), 1)
                self.assertEqual(responses[0]['mode'], expected_mode)
                map_pushes = [event for event in events if event['event'] == 'map_loaded_push_sent']
                self.assertEqual(len(map_pushes), 1)
                self.assertEqual(map_pushes[0]['load_notification'], 2)
                self.assertTrue(any(event['event'] == 'client_closed' for event in events))
                self.assertEqual(events[-1]['event'], 'finished')


if __name__ == '__main__':
    unittest.main()
