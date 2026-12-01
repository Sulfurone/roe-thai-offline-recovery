import socket
import struct
import unittest
from pathlib import Path

from tpdu import FrameReader, FrameWriter, auth_info, decrypt, encrypt, frame, read_frame


ROOT = Path(__file__).resolve().parent


class ProtocolTests(unittest.TestCase):
    def test_writer_preserves_order_and_reads_through_socket_backpressure(self):
        from unittest.mock import Mock, call

        world, pickup = frame(0,body=bytes(128)), frame(0,body=b'pickup')
        connection = Mock()
        connection.gettimeout.return_value = 1
        connection.recv.return_value = frame(13)
        connection.send.side_effect = [5, BlockingIOError, len(world)-5, len(pickup)]
        writer = FrameWriter(connection)
        writer.write(world)
        self.assertTrue(writer.pending)
        writer.flush()
        self.assertEqual(FrameReader(connection).read()[0],13)
        writer.write(pickup)
        writer.flush()
        writer.flush()
        self.assertFalse(writer.pending)
        self.assertEqual(writer.size,0)
        self.assertEqual(connection.send.call_args_list,
                         [call(world),call(world[5:]),call(world[5:]),call(pickup)])
        self.assertEqual(connection.settimeout.call_args_list,[call(1)]*4)

    def test_buffered_reader_preserves_order_across_fragmented_and_joined_frames(self):
        from unittest.mock import Mock
        first, second, third = frame(3,b'auth'), frame(0,body=bytes(32)), frame(13)
        connection = Mock()
        connection.recv.side_effect = [first[:5], first[5:]+second+third[:7], third[7:]]
        reader = FrameReader(connection)
        self.assertFalse(reader.pending)
        self.assertEqual(reader.read(),(3,b'auth',b'',0,first))
        self.assertTrue(reader.pending)
        self.assertEqual(reader.read(),(0,b'',bytes(32),0,second))
        self.assertEqual(connection.recv.call_count,2)
        self.assertTrue(reader.partial)
        self.assertFalse(reader.pending)
        self.assertEqual(reader.read(),(13,b'',b'',0,third))
        self.assertFalse(reader.pending)

    def test_nonblocking_poll_leaves_partial_frames_until_their_tail_arrives(self):
        sender,receiver=socket.socketpair()
        with sender,receiver:
            receiver.setblocking(False)
            first=frame(0,body=bytes(32))
            last=frame(13)
            self.assertIsNone(FrameReader(receiver).poll())
            reader=FrameReader(receiver)
            sender.sendall(first[:16])
            self.assertIsNone(reader.poll())
            self.assertTrue(reader.partial)
            self.assertFalse(reader.pending)
            self.assertIsNone(reader.poll())
            sender.sendall(first[16:]+last)
            self.assertEqual(reader.poll()[4],first)
            self.assertEqual(reader.poll()[4],last)
            self.assertFalse(reader.partial)

    def test_captured_authentication_frame(self):
        original = (ROOT / 'logs/20261026-102842/connection-1.bin').read_bytes()
        sender, receiver = socket.socketpair()
        self.addCleanup(sender.close)
        self.addCleanup(receiver.close)
        for block in [original[:2], original[2:9], original[9:35], original[35:]]:
            sender.sendall(block)
        command, extension, body, enc_length, wire = read_frame(receiver)
        self.assertEqual((command, body, enc_length, wire), (3, b'', 0, original))
        self.assertEqual(auth_info(extension), {
            'encryption_method': 3, 'service_id': 0, 'auth_type': 3,
            'uid': 1, 'signature_length': 72,
        })

    def test_real_client_padding_and_application_message(self):
        data = (ROOT / 'logs/handshake-20261026-105018/1-received.bin').read_bytes()
        offset = 0
        found = False
        while offset < len(data):
            magic, version, command, enc_length, head, body = struct.unpack_from('>BBBBII', data, offset)
            self.assertEqual((magic, version), (85, 14))
            packet = data[offset:offset + head + body]
            if command == 0:
                plain = decrypt(packet[head:], bytes(16))[enc_length:]
                self.assertEqual(int.from_bytes(plain[:4], 'big'), len(plain))
                self.assertEqual(int.from_bytes(plain[4:6], 'big'), 0x02f0)
                found = True
            offset += head + body
        self.assertTrue(found)

    def test_padding_boundaries_and_wrong_key(self):
        for size in range(65):
            with self.subTest(size=size):
                message = bytes(range(size))
                self.assertEqual(decrypt(encrypt(message, bytes(16)), bytes(16)), message)
        with self.assertRaises(ValueError):
            decrypt(encrypt(b'challenge', bytes(16)), bytes([1]) * 16)

    def test_invalid_and_truncated_frames(self):
        for packet in [b'BAD\0' + struct.pack('>II', 12, 0),
                       b'\x55\x0e\0\0' + struct.pack('>II', 11, 0),
                       b'\x55\x0e\0\0' + struct.pack('>II', 12, 2**24)]:
            sender, receiver = socket.socketpair()
            try:
                sender.sendall(packet)
                with self.assertRaises(ValueError):
                    read_frame(receiver)
            finally:
                sender.close()
                receiver.close()
        sender, receiver = socket.socketpair()
        try:
            sender.sendall(frame(0, body=b'abcd')[:-1])
            sender.close()
            with self.assertRaises(EOFError):
                read_frame(receiver)
        finally:
            sender.close()
            receiver.close()


if __name__ == '__main__':
    unittest.main()
