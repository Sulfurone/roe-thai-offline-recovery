"""Replay captured door hits into the local state and original Thai callback."""
import argparse
import math
import struct
import sys
from collections import deque
from pathlib import Path

from native_codec_probe import NativeCodec, ROOT
from unicorn import UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_ECX, UC_X86_REG_EDX, UC_X86_REG_EIP, UC_X86_REG_ESP

sys.path.insert(0, str(ROOT))
from offline_doors import DoorState
from offline_dynamic_doors import read_doors


def captured_hits(path, doors):
    data = path.read_bytes()
    offset = 0
    recent_shots = deque(maxlen=20)
    while offset + 26 <= len(data):
        length, message = struct.unpack_from('>IH', data, offset)
        if length < 26 or offset + length > len(data):
            break
        body = data[offset+26:offset+length]
        offset += length
        if message == 0x11d3 and len(body) in (29,37) and body[28] == 0:
            shot = struct.unpack_from('>6f', body)
            if all(map(math.isfinite, shot)) and math.dist(shot[:3], shot[3:]) > 1:
                recent_shots.append((offset, shot))
        elif message == 0x6f59 and len(body) in (100,108):
            entity = struct.unpack_from('>I', body)[0]
            if entity not in doors:
                continue
            point = struct.unpack_from('<3f', body, 40)
            # Pair the impact with a recent shot on the same geometric line.
            # A capture does not establish whether the player held aim.
            matches = []
            for end, shot in recent_shots:
                distance = math.dist(point, shot[:3])
                if not 0 < distance < 10000 or offset - end > 15000:
                    continue
                aim = [b-a for a,b in zip(shot[:3],shot[3:])]
                alignment = sum(a*(b-c) for a,b,c in zip(aim,point,shot[:3]))/(distance*math.hypot(*aim))
                if alignment > .999:
                    matches.append((alignment,distance))
            if matches:
                yield max(matches)[1],body


def native_health(codec, message, body, actor, damaged_part):
    info = codec.decode_server(message,body)
    if info['code'] or info['consumed'] != info['bytes']:
        raise ValueError(info)
    callback, manager, record, status, component, model, model_parts, vector = range(0x10900000,0x10908000,0x1000)
    count = 4
    seen = []
    codec.uc.mem_map(0,4096)  # SEH slot for the isolated original callback.

    def put(address, *values):
        codec.uc.mem_write(address,struct.pack('<'+'I'*len(values),*values))

    def args(n):
        return struct.unpack('<'+'I'*n,codec.uc.mem_read(codec.uc.reg_read(UC_X86_REG_ESP)+4,n*4))

    def done(value=0, cleanup=0, high=0):
        sp = codec.uc.reg_read(UC_X86_REG_ESP)
        codec.uc.reg_write(UC_X86_REG_EAX,value)
        codec.uc.reg_write(UC_X86_REG_EDX,high)
        codec.uc.reg_write(UC_X86_REG_EIP,codec.read32(sp))
        codec.uc.reg_write(UC_X86_REG_ESP,sp+4+cleanup)

    def hook(address, function):
        codec.uc.hook_add(UC_HOOK_CODE,lambda *_:function(),begin=address,end=address)

    door_id = struct.unpack_from('>I',body,4)[0]
    put(0x29d49c8,manager)
    put(manager+0x34,manager+0x100)
    put(manager+0x110,door_id,1)
    put(record+0x34,status,status+count*8)
    put(component+0x10,model)
    put(component+0x38,1)
    put(component+0x4c,model_parts,model_parts+count*12)
    for part in range(count):
        put(status+part*8,9,30)
        put(model_parts+part*12+8,30)

    def allocate_vector():
        length,_ = args(2)
        put(codec.uc.reg_read(UC_X86_REG_ECX),vector,vector+4*length,vector+4*length)
        done(cleanup=8)

    hook(0xbb24f0,allocate_vector)
    hook(0x1130670,lambda:done(actor&0xffffffff,high=actor>>32))
    hook(0xc1da50,lambda:done(record,4))
    hook(0x65b7c0,lambda:done(cleanup=4))
    hook(0xbb7460,lambda:done(component,4))
    hook(0xc08080,lambda:done(component if args(1)[0]==0x29d4e28 else 0,4))
    hook(0xb93ed0,done)
    hook(0xca53f0,lambda:done(model))
    hook(0xcb4bb0,done)
    hook(0xcb4790,lambda:(seen.append('remove part'),done(1,4)))
    hook(0x65ae90,done)

    put(callback,0x6f56)
    codec.uc.mem_write(callback+4,bytes(codec.uc.mem_read(codec.ROOT_OBJECT+10,0xbc)))
    codec.invoke(0x1288240,0,[callback])
    health = [codec.read32(model_parts+part*12+8) for part in range(count)]
    if health[damaged_part] != 0 or any(value != 30 for index,value in enumerate(health) if index != damaged_part):
        raise ValueError(f'Original destructible part health differs: {health}')
    if seen != ['remove part']:
        raise ValueError(f'Original removal call not reached: {seen}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture',type=Path)
    args = parser.parse_args()
    doors = {door.entity:door for door in read_doors(
        ROOT/'private/client-map/World_EU_KillZone_2048_RemainingFiles/ENTITYSTATUSINPXSCENE.XML') if door.parts}
    controls = {}
    for distance,body in captured_hits(args.capture,doors):
        if not (distance < 300 or 1000 < distance < 3000):
            continue
        scope = 'near' if distance < 300 else 'farther'
        if scope in controls:
            continue
        actor, part = struct.unpack_from('<QI',body,28)
        replies = DoorState(doors).damage(body,actor)
        if len(replies)==1 and struct.unpack_from('>I',replies[0][1],16+part*4)[0]==0:
            controls[scope] = (distance,actor,part,replies[0])
    if controls.keys() != {'near','farther'}:
        raise ValueError('Need a breaking hit below 3 m and another beyond 10 m in the capture')
    for scope,(distance,actor,part,(message,body)) in controls.items():
        native_health(NativeCodec(),message,body,actor,part)
        print(f'{scope}: {distance/100:.2f} m, original callback reduced part {part} to zero and reached removal')


if __name__ == '__main__':
    main()
