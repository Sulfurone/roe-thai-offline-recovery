"""Exercise original Thai dying-HP and lobby membership consumers offline."""
import json
import struct
import sys

from native_codec_probe import NativeCodec, ROOT
from unicorn import UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_ECX, UC_X86_REG_EDX, UC_X86_REG_EIP, UC_X86_REG_ESP

sys.path.insert(0,str(ROOT))
from offline_lobby import NativeLobby
from offline_vitals import Vitals
from offline_match_status import room_kill_broadcast
from offline_peer_messages import ACTOR_ALIVE, ACTOR_DOWNED, ACTOR_END_RESCUE, ACTOR_RESCUE, actor_status

c=NativeCodec()
c.uc.mem_map(0,4096)
actor,manager=0x10900000,0x10910000
c.uc.mem_write(actor+0x7ec,b'\xdb')


def finish(value=0,cleanup=0):
    sp=c.uc.reg_read(UC_X86_REG_ESP)
    c.uc.reg_write(UC_X86_REG_EAX,value)
    c.uc.reg_write(UC_X86_REG_EDX,0)
    c.uc.reg_write(UC_X86_REG_EIP,c.read32(sp))
    c.uc.reg_write(UC_X86_REG_ESP,sp+4+cleanup)


c.uc.hook_add(UC_HOOK_CODE,lambda *_:finish(actor,8),begin=0x113e2c0,end=0x113e2c0)
c.uc.hook_add(UC_HOOK_CODE,lambda *_:finish(),begin=0x1130670,end=0x1130670)
c.uc.hook_add(UC_HOOK_CODE,lambda *_:finish(manager),begin=0x12933a0,end=0x12933a0)
# Stop at the movie/event boundary after the real membership setters ran.
for address in (0x128758a,0x128761f):
    c.uc.hook_add(UC_HOOK_CODE,lambda *_:c.uc.reg_write(UC_X86_REG_EIP,c.RETURN),
                  begin=address,end=address)

hp=Vitals()
hp.knock_allowed=lambda:True
hp.damage(1000)
health=[]
for expected in ((0,1000),(300,0)):
    if expected[0]:assert hp.revive()
    mid,body=hp.packet(0x1000000000100)
    decoded=c.decode_server(mid,body)
    assert decoded['code']==0 and decoded['consumed']==decoded['bytes'],decoded
    c.invoke(0x127b080,0,[c.ROOT_OBJECT+10])
    actual=tuple(c.read32(actor+offset)^0xa59cf5b6 for offset in (0x17c,0x94))
    assert actual==expected,(actual,expected)
    health.append(actual)

c.uc.mem_write(0x2952df7,b'\0')
lobby=NativeLobby((ROOT/'private/typed-gameplay/team.bin').read_bytes())
membership=[]
for mode,expected in ((1,3),(0,0),(1,3)):
    if mode==0:lobby.handle(0x7021,b'\0')
    else:lobby.handle(0x701d,struct.pack('>I',mode))
    mid,body=lobby.handle(0x702f,b'\0')[0]
    decoded=c.decode_server(mid,body)
    assert decoded['code']==0 and decoded['consumed']==decoded['bytes'],decoded
    dto=bytes(c.uc.mem_read(c.ROOT_OBJECT+10,0x264))
    c.uc.mem_write(c.OBJECT,struct.pack('<I',mid)+dto)
    c.invoke(0x1287520,0,[c.OBJECT])
    actual=c.read32(manager+0xc750)
    assert actual==expected,(mode,actual,expected)
    membership.append(dict(mode=mode,native_state=actual,team=c.read32(manager+0x13558)))

for mid,body in ((0xd65,struct.pack('>II',8,0)),(0xd67,struct.pack('>Q',0x1000000001100))):
    decoded=c.decode_server(mid,body)
    assert decoded['code']==0 and decoded['consumed']==decoded['bytes'],decoded

for knocked in (False,True):
    mid,body=room_kill_broadcast(1,b'Player',2,b'AI-1',10201,64,knocked=knocked)
    decoded=c.decode_server(mid,body)
    assert decoded['code']==0 and decoded['consumed']==decoded['bytes'],decoded
    assert bytes(c.uc.mem_read(c.ROOT_OBJECT+10+0x1a8,1))==bytes([int(knocked)])

peer, vtable, fsm, statuses, entries, requests = range(0x10920000,0x10926000,0x1000)
peer_uid=0x1000000001100
status_uid=peer_uid


def put(address, value):
    c.uc.mem_write(address,struct.pack('<I',value))


def hook(address, callback):
    c.uc.hook_add(UC_HOOK_CODE,lambda *_:callback(),begin=address,end=address)


def lookup():
    sp=c.uc.reg_read(UC_X86_REG_ESP)
    assert struct.unpack('<Q',c.uc.mem_read(sp+4,8))[0]==status_uid
    finish(peer)


put(peer,vtable)
put(vtable+4,0xe99730)  # native actor class getter
put(peer+0x7c8,fsm)
put(fsm+4,peer)
put(fsm+0xbc,manager)
put(fsm+0xc0,1)
put(fsm+0x38,requests)
put(fsm+0x3c,requests)
put(fsm+0x40,requests+0x100)
put(0x29a0fa0,statuses)
put(statuses+0xc,entries)
put(statuses+0x10,entries+4*0x3c)
for index,status in enumerate((ACTOR_DOWNED,ACTOR_ALIVE,ACTOR_RESCUE,ACTOR_END_RESCUE)):
    c.uc.mem_write(entries+index*0x3c,struct.pack('<II',status,9))
hook(0x1130320,lookup)
hook(0x67b4c0,lambda:finish(1,cleanup=4))

life_states=[]
def life_transition():
    sp=c.uc.reg_read(UC_X86_REG_ESP)
    state,owner=struct.unpack('<II',c.uc.mem_read(sp+4,8))
    assert owner==fsm+0xbc
    life_states.append(state)
    finish(cleanup=8)


use_states=[]
def use_transition():
    assert c.uc.reg_read(UC_X86_REG_ECX)==fsm
    assert c.read32(fsm+0x3c)==requests+4
    use_states.append(c.read32(requests))
    put(fsm+0x3c,requests)
    finish()


hook(0x13b9cc0,life_transition)
hook(0x12acfa0,use_transition)
for status in (ACTOR_DOWNED,ACTOR_ALIVE,ACTOR_RESCUE,ACTOR_END_RESCUE):
    mid,body=actor_status(peer_uid,status)
    decoded=c.decode_server(mid,body)
    assert decoded['code']==0 and decoded['consumed']==decoded['bytes'],decoded
    c.invoke(0x1279d10,0,[c.ROOT_OBJECT+6])
assert life_states==[2,0],life_states
assert use_states==[9],use_states

status_uid=0x1000000000100
use, use_table=0x10926000,0x10927000
put(fsm+8,use)
put(use,use_table)
put(use_table+0x10,0xbae420)
c.uc.mem_write(peer+0x2f8,b'\1')
c.uc.mem_write(0x2952df5,b'\0')
hook(0xbae420,lambda:finish(9))
local_exit=[]

def stop_local_rescue():
    sp=c.uc.reg_read(UC_X86_REG_ESP)
    local_exit.append((c.uc.reg_read(UC_X86_REG_ECX),c.read32(sp+4)))
    finish(cleanup=4)

hook(0xe50b60,stop_local_rescue)
mid,body=actor_status(status_uid,ACTOR_END_RESCUE)
decoded=c.decode_server(mid,body)
assert decoded['code']==0 and decoded['consumed']==decoded['bytes'],decoded
c.invoke(0x1279d10,0,[c.ROOT_OBJECT+6])
assert local_exit==[(peer,0)],local_exit

print(json.dumps(dict(passed=True,health_and_dying_hp=health,membership=membership,knock_flag=True,
                     life_states=life_states,rescue_action=use_states[0],local_rescue_exit=True,
                     scope='Original status dispatch with synthetic actor and animation interfaces')))
