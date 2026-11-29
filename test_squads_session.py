"""Squad configuration reaches teammate HUD packets over the AES transport."""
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
from offline_bots import POSITION_MARKER
from test_control_panel import jeep_template
from tpdu import decrypt,encrypt,frame,read_frame


class SquadSessionTests(unittest.TestCase):
    def test_squad_startup_and_teammate_hp_use_the_real_encrypted_stream(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            terrain=root/'surface.repx'
            terrain.write_text('<root><PxHeightField><NbRows>2</NbRows><NbColumns>2</NbColumns>'
                '<samples>6500 6500 6500 6500</samples></PxHeightField><PxRigidStatic>'
                '<GlobalPose>.5 .5 .5 .5 0 0 0</GlobalPose><PxHeightFieldGeometry>'
                '<RowScale>1000000</RowScale><ColumnScale>1000000</ColumnScale>'
                '<HeightScale>1</HeightScale></PxHeightFieldGeometry></PxRigidStatic></root>')
            profile=root/'peer.bin'
            profile.write_bytes(struct.pack('>IIQI',3,1,1,12)+b'OfflineBot1\0'+POSITION_MARKER)
            vehicle=root/'jeep.bin';vehicle.write_bytes(jeep_template())
            ready=root/'ready.bin';ready.write_bytes(b'ready')
            occlusion=root/'static.xml'
            occlusion.write_text('<r ObjName="x.eu_killzone_2048.ClientTable.RigidStaticInPxScene">'
                '<mItems mID="1" mBoundingX="10000" mBoundingY="10000" mBoundingZ="6600" mBoundingRadius="500"/>'
                '</r>')
            with socket.socket() as reservation:
                reservation.bind(('127.0.0.1',0));port=reservation.getsockname()[1]
            argv=['local_server.py','--seconds','8','--port',str(port),'--single-session',
                  '--gameplay-prototype','--gameplay-inventory','--gameplay-ground-loot','--gameplay-vitals',
                  '--launcher-control',
                  '--world-populate','--world-terrain',str(terrain),'--control-vehicle-template',str(vehicle),
                  '--world-bots','7','--world-bot-profile',str(profile),'--world-bot-combat',
                  '--world-bot-ai','--world-bot-squads','--world-bot-occlusion',str(occlusion),
                  '--push-after-load-success',f'0x1234:{ready}']
            output=io.StringIO();errors=queue.Queue()
            def serve():
                try:local_server.main()
                except BaseException as error:errors.put(error)
            with patch.object(local_server,'__file__',str(root/'recovery/local_server.py')), \
                    patch('sys.argv',argv),contextlib.redirect_stdout(output), \
                    patch.object(local_server,'OverlayProcess',return_value=contextlib.nullcontext()):
                worker=threading.Thread(target=serve,daemon=True);worker.start()
                client=None;deadline=time.monotonic()+3
                while time.monotonic()<deadline:
                    try:client=socket.create_connection(('127.0.0.1',port),timeout=.1);break
                    except OSError:
                        if not errors.empty():raise errors.get()
                        time.sleep(.02)
                self.assertIsNotNone(client,output.getvalue())
                try:
                    with client:
                        client.settimeout(3)
                        client.sendall(frame(3,struct.pack('>IIII',3,0,3,1)+b'\0'))
                        _,extension,*_=read_frame(client);client.sendall(frame(9,extension))
                        self.assertEqual(read_frame(client)[0],4)
                        self.assertEqual(read_frame(client)[0],1)
                        def send(mid,body):
                            packet=struct.pack('>IH',26+len(body),mid)+bytes(16)+struct.pack('>I',mid)+body
                            client.sendall(frame(0,body=encrypt(packet,bytes(16))))
                        send(0xdcd,bytes(4));send(0xdcd,bytes(4))
                        send(0x2a,struct.pack('>I3i',1,325800,271700,6505))
                        deadline=time.monotonic()+3
                        snapshot=None
                        while time.monotonic()<deadline:
                            _,_,cipher,*_=read_frame(client)
                            packet=decrypt(cipher,bytes(16))
                            if struct.unpack_from('>H',packet,4)[0]==0xd70:
                                snapshot=packet[10:];break
                        self.assertIsNotNone(snapshot)
                        self.assertEqual(struct.unpack_from('>I',snapshot)[0],4)
                        self.assertEqual(snapshot[16:23],b'Player\0')
                        offset=4;members=[]
                        for _ in range(4):
                            uid,length=struct.unpack_from('>QI',snapshot,offset)
                            members.append(uid);offset+=12+length
                            self.assertEqual(struct.unpack_from('>I',snapshot,offset+17)[0],1000)
                            offset+=65
                        self.assertEqual(len(set(members)),4)
                        self.assertEqual(struct.unpack_from('>Q',snapshot,len(snapshot)-8)[0],1)
                        target=struct.pack('>Q',members[1])
                        for mid,response_id,expected in ((0xd64,0xd65,struct.pack('>II',8,1)),
                                                         (0xd66,0xd67,target)):
                            send(mid,target)
                            deadline=time.monotonic()+3
                            response=None
                            while time.monotonic()<deadline:
                                _,_,cipher,*_=read_frame(client)
                                packet=decrypt(cipher,bytes(16))
                                if struct.unpack_from('>H',packet,4)[0]==response_id:
                                    response=packet[10:]
                                    break
                            # A healthy teammate cannot be revived. Both
                            # original request IDs must reach the squad adapter.
                            self.assertEqual(response,expected)
                        client.sendall(frame(13))
                finally:worker.join(4)
                self.assertFalse(worker.is_alive())
                if not errors.empty():raise errors.get()
            events=[json.loads(line) for line in output.getvalue().splitlines()]
            allocation=next(event for event in events if event['event']=='bot_squads_ready')
            self.assertEqual(allocation['teams'],2)
            self.assertEqual(len(allocation['allies']),3)


if __name__=='__main__':unittest.main()
