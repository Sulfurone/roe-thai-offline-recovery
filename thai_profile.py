"""Local character records for the Thai 0.2.15.5 create and roster codecs."""
import base64
import datetime
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
import struct
from tempfile import NamedTemporaryFile

CLIENT_SHA256 = 'ff980bec18fe325d2cfb0b624f0a3b3c9911ccbb4cdbc16c5d40b3a47852619a'
WORLD_HEADER = struct.pack('>III', 0, 1, 1)
CHARACTER_FORMAT = 'thai-0.2.15.5-local-character-v1'


def appearance_end(data, start):
    # Native D6C6C0 reads a 140-byte header followed by up to 30
    # 40-byte face adjustment rows. Both create and roster use this codec.
    if len(data) < start + 140:
        raise ValueError('Truncated Thai character appearance')
    gender = struct.unpack_from('>I', data, start)[0]
    rows = struct.unpack_from('>I', data, start + 136)[0]
    end = start + 140 + rows * 40
    if gender not in (0, 1) or rows > 30 or end > len(data):
        raise ValueError('Invalid Thai character appearance')
    return end


def read_name(data, start):
    if len(data) < start + 4:
        raise ValueError('Missing Thai character name')
    size = struct.unpack_from('>I', data, start)[0]
    end = start + 4 + size
    name = data[start + 4:end]
    if not 2 <= size <= 128 or end > len(data) or not name.endswith(b'\0') or b'\0' in name[:-1]:
        raise ValueError('Invalid Thai character name')
    if any(ord(ch) < 32 for ch in name[:-1].decode('utf-8')):
        raise ValueError('Control character in character name')
    return name, end


def world_record(world, tail_bytes):
    if tail_bytes not in (10, 18) or len(world) < 12 + tail_bytes or world[:12] != WORLD_HEADER:
        raise ValueError('Expected a single Thai character roster template')
    if tail_bytes == 18 and world[-8:] != bytes(8):
        raise ValueError('Invalid Thai roster padding')
    record = world[12:-tail_bytes]
    _, name_end = read_name(record, 12)
    end = appearance_end(record, name_end + 4)
    if len(record) < end + 4:
        raise ValueError('Truncated Thai character record')
    return record, name_end, end


def empty_world(world, tail_bytes):
    return world[:8] + bytes(4) + world[-tail_bytes:]


def scene_with_vitals(body, actor_uid, *, current, maximum):
    """Seed both health fields in the local actor's Thai match scene."""
    if len(body) < 40 or struct.unpack_from('>Q', body, 28)[0] != actor_uid:
        raise ValueError('Expected the Thai match scene for the local actor')
    _, look_start = read_name(body, 36)
    look_end = appearance_end(body, look_start)
    # The original scene consumer initializes the maximum used by SetHealRatio.
    # Subsequent 1069 health deltas update a different maximum in the HUD.
    hp_offset = look_end + 28
    max_hp_offset = look_end + 283
    if len(body) < max_hp_offset + 4:
        raise ValueError('Truncated Thai scene health fields')
    updated = bytearray(body)
    struct.pack_into('>I', updated, hp_offset, current)
    struct.pack_into('>I', updated, max_hp_offset, maximum)
    return bytes(updated)


@dataclass(frozen=True)
class LocalCharacter:
    name: bytes  # Native UTF-8, including the NUL terminator.
    appearance: bytes
    appearance_setting: int

    @classmethod
    def from_submission(cls, packet):
        parsed = parse_create_request(packet)
        start = 34 + parsed['name_length_bytes']
        end = appearance_end(packet, start)
        tail = packet[end:]
        if len(tail) < 12:
            raise ValueError('Missing Thai creation fields')
        _, setting, rows = struct.unpack_from('>III', tail)
        size = 12 + rows * 8
        if rows > 30 or not (len(tail) == size or len(tail) == size + 8 and tail[-8:] == bytes(8)):
            raise ValueError('Invalid Thai creation equipment list')
        return cls(packet[34:start], packet[start:end], setting)

    @classmethod
    def load(cls, path):
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None
        if (not isinstance(data, dict) or set(data) != {'format', 'name', 'appearance', 'appearance_setting'}
                or data['format'] != CHARACTER_FORMAT or not isinstance(data['name'], str)
                or not isinstance(data['appearance'], str) or len(data['appearance']) > 1790
                or type(data['appearance_setting']) is not int or not 0 <= data['appearance_setting'] < 2**32):
            raise ValueError('Invalid local Thai character profile')
        name = data['name'].encode('utf-8') + b'\0'
        read_name(struct.pack('>I', len(name)) + name, 0)
        appearance = base64.b64decode(data['appearance'], validate=True)
        if appearance_end(appearance, 0) != len(appearance):
            raise ValueError('Trailing data in Thai character appearance')
        return cls(name, appearance, data['appearance_setting'])

    def save(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        data = dict(format=CHARACTER_FORMAT, name=self.name[:-1].decode('utf-8'),
                    appearance=base64.b64encode(self.appearance).decode('ascii'),
                    appearance_setting=self.appearance_setting)
        with NamedTemporaryFile(dir=path.parent, prefix='.character-', delete=False) as stream:
            temporary = Path(stream.name)
        try:
            temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def actor_record(self, world, tail_bytes):
        record, name_end, look_end = world_record(world, tail_bytes)
        # The client's own local-create builder copies the look and the
        # second post-look DWORD. Keep the template's actor UID and defaults.
        return (record[:12] + struct.pack('>I', len(self.name)) + self.name
                + record[name_end:name_end+4] + self.appearance
                + struct.pack('>I', self.appearance_setting) + record[look_end+4:])

    def world_body(self, world, tail_bytes):
        return WORLD_HEADER + self.actor_record(world, tail_bytes) + world[-tail_bytes:]

    def scene_body(self, body, actor_uid):
        # The 0DCF scene avatar writes its own name and appearance. It uses
        # the same look codec as the roster, with no DWORD before the look.
        if len(body) < 40 or struct.unpack_from('>Q', body, 28)[0] != actor_uid:
            raise ValueError('Expected the Thai match scene for the local character')
        _, look_start = read_name(body, 36)
        look_end = appearance_end(body, look_start)
        if len(body) < look_end + 4:
            raise ValueError('Truncated Thai scene appearance')
        return (body[:36] + struct.pack('>I', len(self.name)) + self.name + self.appearance
                + struct.pack('>I', self.appearance_setting) + body[look_end+4:])

    def room_body(self, body, actor_uid):
        # 6EF7's local one-member room has a room title and a separate member
        # nickname. Preserve the room title and the two actor UID fields.
        _, title_end = read_name(body, 8)
        owner = struct.pack('>Q', actor_uid)
        start = title_end + 12
        member = title_end + 28
        if (len(body) < member + 12 or body[start:start+8] != owner
                or body[member:member+8] != owner or body[start+12:start+16] != struct.pack('>I', 1)):
            raise ValueError('Expected a one-member Thai match room')
        _, end = read_name(body, member + 8)
        if len(body) != end + 4:
            raise ValueError('Unexpected Thai match room layout')
        return body[:member+8] + struct.pack('>I', len(self.name)) + self.name + body[end:]


def parse_create_request(packet):
    if len(packet) < 34 or int.from_bytes(packet[:4], 'big') != len(packet):
        raise ValueError('Invalid Thai application packet length')
    if packet[4:6] != b'\x02\xf9' or packet[22:26] != b'\0\0\x02\xf9':
        raise ValueError('Not a Thai character creation request')
    body = packet[26:]
    name, end = read_name(body, 4)
    return {'name': name[:-1].decode('utf-8'), 'name_length_bytes': len(name),
            'opaque_prefix_field': struct.unpack_from('>I', body)[0], 'appearance_bytes': len(body) - end}


def save_submission(packet, folder):
    parsed = parse_create_request(packet)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    record = {'format': 'thai-0.2.15.5-character-submission-v1',
              'status': 'submission_saved_not_yet_a_playable_character',
              'uid': 1, 'client_sha256': CLIENT_SHA256,
              'saved_at': datetime.datetime.now().astimezone().isoformat(),
              'request_sha256': hashlib.sha256(packet).hexdigest(),
              'request_base64': base64.b64encode(packet).decode('ascii'), **parsed}
    # Replace atomically; a failed experiment must not truncate an older record.
    temporary = folder / 'uid-1-submission.json.tmp'
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(folder / 'uid-1-submission.json')
    return record
