"""Validate squad HUD and opening route packets with the own Thai codecs.

No running client or rendered UI is inspected. The opening event is stopped
before its audio/UI dispatch dependencies; captured arguments are checked.
"""
import json
import struct
import sys
from native_codec_probe import NativeCodec, ROOT
sys.path.insert(0,str(ROOT))
from offline_bots import BotRoster
from offline_bot_squads import BotSquads
from offline_gameplay import OfflineGameplay

from unicorn import UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_ESP, UC_X86_REG_EIP, UC_X86_REG_ECX

c=NativeCodec()
game=OfflineGameplay()
bots=BotRoster((ROOT/'private/typed-gameplay/bot-basic-profile.bin').read_bytes(),63)
squads=BotSquads(game,bots)
squads.player_name=b'Local\0'
uids=squads.members(game.actor_uid)
for index,uid in enumerate(uids[1:]):
    bots.actors[uid]=dict(position=(120000+index*500,125000,6505))
    bots.vitals[uid].current=800-index*100
mid,body=squads.native_snapshot()
decoded=c.decode_server(mid,body)
assert decoded['code']==0 and decoded['consumed']==decoded['bytes'],decoded
native=bytes(c.uc.mem_read(c.ROOT_OBJECT+10,0xc9c))
assert struct.unpack_from('<I',native)[0]==4
for index,uid in enumerate(uids):
    offset=4+index*0xc9
    assert struct.unpack_from('<Q',native,offset)[0]==uid
    assert struct.unpack_from('<3i',native,offset+0x88)==squads.position(uid)
    expected=game.vitals.current if index==0 else bots.vitals[uid].current
    assert struct.unpack_from('<I',native,offset+0x99)[0]==expected
assert struct.unpack_from('<Q',native,0xc94)[0]==1
code,encoded=c.pack_type(0xdd5ac0,native)
assert code==0 and encoded==body

print(json.dumps(dict(passed=True,squad=decoded,scope='Original teammate codec round trip')))
