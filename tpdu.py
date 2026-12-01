"""Local TPDU v14 framing and AES codec used by the preservation experiment.

Wire layout reference: ndoa/Kelbi, metalib/protocalhandler_tqqapi.xml (MIT).
AES/tsf4g padding reference: Arrowgene.MonsterHunterOnline TqqApi/Crypto.
This module does not authenticate against any external service.
"""
from collections import deque
from functools import lru_cache
import struct
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

HEADER = struct.Struct('>BBBBII')
IV = bytes(range(16))
MAX_FRAME = 1024 * 1024


def frame(command, extension=b'', body=b'', encrypted_header_length=0):
    if len(extension) + len(body) + 12 > MAX_FRAME:
        raise ValueError('Frame is too large')
    return HEADER.pack(85, 14, command, encrypted_header_length, 12 + len(extension), len(body)) + extension + body


def read_frame(connection):
    def exact(size):
        data = bytearray()
        while len(data) < size:
            part = connection.recv(size - len(data))
            if not part:
                raise EOFError('Connection ended')
            data.extend(part)
        return bytes(data)

    return _read_packet(exact)


def _frame_header(buffer,offset=0):
    magic, version, command, encrypted_length, head_length, body_length = HEADER.unpack_from(buffer,offset)
    if magic != 85 or version != 14:
        raise ValueError('Unsupported TPDU magic/version')
    if head_length < 12 or head_length + body_length > MAX_FRAME:
        raise ValueError('Invalid TPDU frame length')
    if encrypted_length > body_length:
        raise ValueError('Encrypted header exceeds body')
    return command, encrypted_length, head_length, body_length


def _read_packet(exact):
    header = exact(12)
    command, encrypted_length, head_length, body_length = _frame_header(header)
    extension = exact(head_length - 12)
    body = exact(body_length)
    return command, extension, body, encrypted_length, header + extension + body


class FrameReader:
    """Keep contiguous TCP frames in a bounded buffer, preserving wire order."""
    CHUNK = 65536

    def __init__(self, connection):
        self.connection = connection
        self.buffer = bytearray()
        self.cursor = 0
        self.progress = 0

    @property
    def partial(self):
        return self.cursor < len(self.buffer)

    @property
    def pending(self):
        available=len(self.buffer)-self.cursor
        if available<HEADER.size:
            return False
        _,_,head,body=_frame_header(self.buffer,self.cursor)
        return available>=head+body

    def poll(self):
        """Return one complete frame, leaving partial data for a later loop."""
        if not self.pending:
            if self.cursor:
                del self.buffer[:self.cursor]
                self.cursor=0
            try:
                data=self.connection.recv(self.CHUNK)
            except BlockingIOError:
                return None
            if not data:
                raise EOFError('Connection ended')
            self.buffer.extend(data)
            self.progress+=len(data)
            if not self.pending:
                return None
        return self.read()

    def _exact(self, size):
        if len(self.buffer) - self.cursor < size:
            del self.buffer[:self.cursor]
            self.cursor = 0
            while len(self.buffer) < size:
                data = self.connection.recv(self.CHUNK)
                if not data:
                    raise EOFError('Connection ended')
                self.buffer.extend(data)
        end = self.cursor + size
        data = bytes(self.buffer[self.cursor:end])
        self.cursor = end
        return data

    def read(self):
        return _read_packet(self._exact)


class FrameWriter:
    """Send ordered frames without blocking the receive and gameplay loop."""
    MAX_PENDING = 2 * MAX_FRAME

    def __init__(self, connection):
        self.connection = connection
        self.packets = deque()
        self.size = 0

    @property
    def pending(self):
        return bool(self.packets)

    def write(self, data):
        if self.size + len(data) > self.MAX_PENDING:
            raise OSError('Client send queue is full')
        if data:
            was_pending = self.pending
            self.packets.append(memoryview(data))
            self.size += len(data)
            if not was_pending:
                self.flush()

    def flush(self):
        if not self.packets:
            return
        timeout = self.connection.gettimeout()
        if timeout!=0:
            self.connection.setblocking(False)
        try:
            packet = self.packets[0]
            sent = self.connection.send(packet)
            if not sent:
                raise EOFError('Connection ended during send')
            self.size -= sent
            if sent == len(packet):
                self.packets.popleft()
            else:
                self.packets[0] = packet[sent:]
        except BlockingIOError:
            return
        finally:
            if timeout!=0:
                self.connection.settimeout(timeout)


@lru_cache(maxsize=8)
def _cipher(key):
    return Cipher(algorithms.AES(key), modes.CBC(IV))


def encrypt(data, key):
    if len(key) != 16:
        raise ValueError('AES key must be 16 bytes')
    padding = 16 - len(data) % 16
    if padding < 6:
        padding += 16
    padded = data + bytes(padding - 6) + b'tsf4g' + bytes([padding])
    cipher = _cipher(bytes(key)).encryptor()
    return cipher.update(padded) + cipher.finalize()


def decrypt(data, key):
    if len(key) != 16 or not data or len(data) % 16:
        raise ValueError('Invalid AES key or ciphertext length')
    cipher = _cipher(bytes(key)).decryptor()
    plain = cipher.update(data) + cipher.finalize()
    padding = plain[-1]
    if not 6 <= padding <= 21 or padding > len(plain) or plain[-6:-1] != b'tsf4g':
        raise ValueError('Invalid tsf4g padding (key or ciphertext mismatch)')
    # The observed RoE client uses nonzero/random filler before the marker.
    # Only the marker and padding length carry protocol meaning.
    return plain[:-padding]


def auth_info(extension):
    if len(extension) < 17:
        raise ValueError('Truncated authentication header')
    method, service, auth_type, uid = struct.unpack_from('>IIII', extension)
    size = extension[16]
    if len(extension) != 17 + size:
        raise ValueError('Signature length mismatch')
    return {'encryption_method': method, 'service_id': service, 'auth_type': auth_type,
            'uid': uid, 'signature_length': size}
