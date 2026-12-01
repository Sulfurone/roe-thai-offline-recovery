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
from offline_bot_squads import BotSquads
from offline_bots import BotRoster, POSITION_MARKER
from offline_gameplay import ACTOR_UID
from offline_peer_messages import ACTOR_ALIVE, ACTOR_END_RESCUE, actor_status
from test_control_panel import jeep_template
from test_native_lobby import team_template
from tpdu import decrypt,encrypt,frame,read_frame


class SquadSessionTests(unittest.TestCase):
    def test_squad_startup_and_teammate_hp_use_the_real_encrypted_stream(self):
        self.check_team_startup(native_lobby=False, auto_fill=True, map_marks=True)

    def test_player_rescue_restores_teammate_and_releases_local_actor_over_encrypted_stream(self):
        self.check_team_startup(native_lobby=False,auto_fill=True,rescue=True)

    def test_native_team_fill_controls_the_number_of_teammates(self):
        for auto_fill in (True, False):
            with self.subTest(auto_fill=auto_fill):
                self.check_team_startup(native_lobby=True, auto_fill=auto_fill)

    def check_team_startup(self, *, native_lobby, auto_fill, rescue=False, map_marks=False):
        size = 4 if auto_fill else 1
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
            if native_lobby:
                team = root/'team.bin'
                team.write_bytes(team_template())
                scene = root/'scene.bin'
                avatar = bytes(28) + struct.pack('>QI',ACTOR_UID,2) + b'T\0' + bytes(140)
                scene_tail = bytearray(707)
                struct.pack_into('>I',scene_tail,28,100)
                struct.pack_into('>I',scene_tail,283,100)
                scene.write_bytes(avatar+scene_tail)
                struct.pack_into('>I',scene_tail,28,1000)
                struct.pack_into('>I',scene_tail,283,1000)
                expected_scene=avatar+scene_tail
                argv.extend(['--native-lobby', '--team-body-file', str(team),
                             '--push-after-team', f'0x0dcf:{scene}'])
            output=io.StringIO();errors=queue.Queue()
            handle=BotSquads.handle
            prepared=[]
            def prepare_rescue(squads,message,body,now):
                if message==0xd64 and not prepared:
                    uid=BotRoster.FIRST_UID
                    point=squads.position(uid)
                    squads.game.accept_self_position(point,now)
                    squads.bots.damage(uid,1000)
                    prepared.append(squads)
                if message==0xd64:
                    squads.game.accept_self_position(squads.position(BotRoster.FIRST_UID),now)
                return handle(squads,message,body,now)
            def serve():
                try:local_server.main()
                except BaseException as error:errors.put(error)
            with patch.object(local_server,'__file__',str(root/'recovery/local_server.py')), \
                    patch('sys.argv',argv),contextlib.redirect_stdout(output), \
                    (patch.object(BotSquads,'handle',prepare_rescue) if rescue else contextlib.nullcontext()), \
                    (patch.object(BotSquads,'RESCUE_SECONDS',1) if rescue else contextlib.nullcontext()), \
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
                        def receive():
                            _,_,cipher,*_=read_frame(client)
                            packet=decrypt(cipher,bytes(16))
                            return struct.unpack_from('>H',packet,4)[0], packet[10:]
                        if not native_lobby:
                            send(0xdcd,bytes(4));send(0xdcd,bytes(4))
                        else:
                            send(0x0dcd,bytes(4))  # Lobby scene.
                            send(0x702b,struct.pack('>I',1))  # Legacy duo tab.
                            self.assertEqual(receive(),(0x702c,struct.pack('>II',0,2)))
                            fill_flag = struct.pack('>I',int(not auto_fill))
                            send(0x702d,fill_flag)
                            self.assertEqual(receive(),(0x702e,bytes(4)+fill_flag))
                            send(0x6e29,struct.pack('>I',3))
                            self.assertEqual(receive(),(0x0dcf,expected_scene))
                            send(0x0dcd,struct.pack('>I',1))  # Match scene.
                        send(0x2a,struct.pack('>I3i',1,325800,271700,6505))
                        deadline=time.monotonic()+3
                        snapshot=None
                        while time.monotonic()<deadline:
                            message,body=receive()
                            if message==0xd70:
                                snapshot=body;break
                        self.assertIsNotNone(snapshot)
                        self.assertEqual(struct.unpack_from('>I',snapshot)[0],size)
                        player_name=b'Test\0' if native_lobby else b'Player\0'
                        self.assertEqual(snapshot[16:16+len(player_name)],player_name)
                        offset=4;members=[]
                        for _ in range(size):
                            uid,length=struct.unpack_from('>QI',snapshot,offset)
                            members.append(uid);offset+=12+length
                            self.assertEqual(struct.unpack_from('>I',snapshot,offset+17)[0],1000)
                            offset+=65
                        self.assertEqual(len(set(members)),size)
                        self.assertEqual(struct.unpack_from('>Q',snapshot,len(snapshot)-8)[0],1)
                        if map_marks:
                            point=(326000,271700,6505)
                            send(0xd7a,struct.pack('>3iB3iB3iB',325800,271700,6505,0,*point,0,*point,0))
                            end=time.monotonic()+2
                            ping=None
                            while time.monotonic()<end:
                                message,body=receive()
                                if message==0xd7b:
                                    ping=body
                                    break
                            self.assertEqual(ping,struct.pack('>Q3iBB',members[0],*point,0,0))

                            def receive_mark():
                                while True:
                                    message, body = receive()
                                    if message == 0xd70:
                                        name_bytes, = struct.unpack_from('>I', body, 12)
                                        return struct.unpack_from('>2i', body, 16 + name_bytes + 37)

                            for mark in ((256455,165045), (215550,290060), (-1,-1)):
                                send(0xd71, struct.pack('>3iBI', *mark, 0, 0, 0))
                                end = time.monotonic() + 2
                                echoed = receive_mark()
                                while echoed != mark and time.monotonic() < end:
                                    echoed = receive_mark()
                                self.assertEqual(echoed, mark)
                                self.assertEqual(receive_mark(), mark)
                        target=struct.pack('>Q',BotRoster.FIRST_UID)
                        send(0xd64,target)
                        deadline=time.monotonic()+3
                        response=None
                        while time.monotonic()<deadline:
                            message,body=receive()
                            if message==0xd65:
                                response=body
                                break
                        if rescue:
                            self.assertEqual(response,struct.pack('>II',1,0))
                            time.sleep(.55)
                            send(0xd64,target)  # Fresh feet, with the original timer preserved.
                            revived=[]
                            while time.monotonic()<deadline:
                                packet=receive()
                                revived.append(packet)
                                if packet==(0xd67,target):
                                    break
                            self.assertIn(actor_status(BotRoster.FIRST_UID,ACTOR_ALIVE),revived)
                            self.assertIn(actor_status(members[0],ACTOR_END_RESCUE),revived)
                            self.assertIn((0xd67,target),revived)
                            self.assertEqual(prepared[0].health(BotRoster.FIRST_UID).current,300)
                        else:
                            self.assertEqual(response,struct.pack('>II',8,1))
                            send(0xd66,target)
                            send(0xd66,bytes(8))
                            send(0xd64,target)  # Drain through a known response.
                            while time.monotonic()<deadline:
                                message,body=receive()
                                self.assertNotEqual(message,0xd67)
                                if message==0xd65:
                                    break
                        client.sendall(frame(13))
                finally:worker.join(4)
                self.assertFalse(worker.is_alive())
                if not errors.empty():raise errors.get()
            events=[json.loads(line) for line in output.getvalue().splitlines()]
            allocation=[event for event in events if event['event']=='bot_squads_ready'][-1]
            self.assertEqual(allocation['teams'],2)
            self.assertEqual(len(allocation['allies']),size-1)


if __name__=='__main__':unittest.main()
