"""Exercise the original Thai teammate-to-map vehicle state branch offline."""
import json
import struct
import sys
from native_codec_probe import NativeCodec,ROOT
sys.path.insert(0,str(ROOT))
from offline_gameplay import OfflineGameplay
from offline_bots import BotRoster
from offline_bot_squads import BotSquads
from unicorn import UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_EBP,UC_X86_REG_ESI,UC_X86_REG_EDI,UC_X86_REG_EIP

c=NativeCodec()
g=OfflineGameplay(vehicle_config=4)
g.actor_ready=True;g.seated=True;g.vehicle_position=(198981,200,75000)
b=BotRoster((ROOT/'private/typed-gameplay/bot-basic-profile.bin').read_bytes(),63)
s=BotSquads(g,b)
mid,body=s.native_snapshot();result=c.decode_server(mid,body)
assert result['code']==0 and result['consumed']==result['bytes']
record=bytes(c.uc.mem_read(c.ROOT_OBJECT+14,0xc9))
assert struct.unpack_from('<I',record,0xa5)[0]==4
assert struct.unpack_from('<3i',record,0x88)==g.vehicle_position
source,member,game,table,rows=range(0x10900000,0x10905000,0x1000)
frame=0x20110000
def put(address,*values):c.uc.mem_write(address,struct.pack('<'+'I'*len(values),*values))
put(0x2eedb58,game);put(game+0x5f0,table)
put(table+0x40,rows,rows+0x74);put(rows,4,3)
put(member+0x2c,1000)
states=[]
def setup(uc,*_):
    uc.reg_write(UC_X86_REG_EDI,source);uc.reg_write(UC_X86_REG_ESI,member)
    uc.reg_write(UC_X86_REG_EBP,frame)
def stop(uc,*_):
    states.append(c.read32(frame-0x14));uc.reg_write(UC_X86_REG_EIP,c.RETURN)
c.uc.hook_add(UC_HOOK_CODE,setup,begin=0x1292fe0,end=0x1292fe0)
c.uc.hook_add(UC_HOOK_CODE,stop,begin=0x129307e,end=0x129307e)
for config,expected in ((0,0),(4,8)):
    row=bytearray(record);struct.pack_into('<I',row,0xa5,config)
    c.uc.mem_write(source,bytes(row));c.invoke(0x1292fe0,0,[])
    assert states[-1]==expected,states
names=[]
for state in states:
    pointer=c.invoke(0xfb5b50,0,[state]);name=bytes(c.uc.mem_read(pointer,32)).split(b'\0')[0].decode('ascii')
    names.append(name)
assert names==['Normal','Chopper'],names
print(json.dumps(dict(passed=True,states=names,wire=result,position=g.vehicle_position,
                      scope='Original map-state branch and state-name consumer; rendered map awaits live confirmation')))
