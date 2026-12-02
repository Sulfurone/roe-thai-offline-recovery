"""Packet floods must not multiply background work or delay interactions."""
import contextlib
from collections import deque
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
from unittest.mock import Mock, patch

import local_server
from offline_population import WorldPopulation
from service_pacing import LandingTraffic, ServiceCadence
from tpdu import decrypt, encrypt, frame, read_frame


class ServicePacingTests(unittest.TestCase):
    def test_landing_traffic_stays_prioritized_until_touchdown_settles(self):
        from types import SimpleNamespace
        game = SimpleNamespace(aircraft_continue_route=True,aircraft_exit_at=1,
                               actor_ready=True,seated=False,self_position=(100,100,9000),
                               player_position=(100,100,9000),
                               has_fresh_self_position=lambda now: True)
        terrain = SimpleNamespace(height_at=lambda x,y: 6500)
        traffic = LandingTraffic()
        self.assertTrue(traffic.update(game,terrain,10))
        game.self_position=game.player_position=(100,100,6800)
        self.assertTrue(traffic.update(game,terrain,11))
        self.assertFalse(traffic.update(game,terrain,17))
        self.assertTrue(traffic.defer_distant(17,1))
        self.assertFalse(traffic.defer_distant(30,1))
        self.assertFalse(LandingTraffic().defer_distant(100,1))

    def test_touchdown_after_long_glide_keeps_full_landing_budget(self):
        from types import SimpleNamespace
        game=SimpleNamespace(aircraft_continue_route=True,aircraft_exit_at=1,actor_ready=True,
                             seated=False,self_position=(100,100,9100),has_fresh_self_position=lambda now: True)
        terrain=SimpleNamespace(height_at=lambda x,y:6500)
        traffic=LandingTraffic()
        self.assertTrue(traffic.update(game,terrain,80))
        game.self_position=(100,100,6800)
        self.assertTrue(traffic.update(game,terrain,98))
        self.assertTrue(traffic.update(game,terrain,103))
        self.assertFalse(traffic.update(game,terrain,104))
        self.assertTrue(traffic.defer_distant(115,1))
        self.assertFalse(traffic.defer_distant(116,1))

    def test_landing_world_batch_sends_nearest_ground_items_first(self):
        from types import SimpleNamespace
        stacks={1:SimpleNamespace(position=(0,0,6500)),2:SimpleNamespace(position=(500,0,6500)),
                3:SimpleNamespace(position=(9000,0,6500))}
        peer=(0x25,b'peer movement')
        pending=deque([peer,
                       (0x821,struct.pack('>IQ',0,1)+bytes(10)),
                       (0x821,struct.pack('>IQ',0,3)+bytes(10)),
                       (0x821,struct.pack('>IQ',0,2)+bytes(10))])
        result=LandingTraffic().world_batch(pending,stacks,(0,0,6500))
        self.assertEqual([struct.unpack_from('>Q',body,4)[0] for _,body in result[:2]],[1,2])
        self.assertEqual(result[2],peer)
        self.assertEqual([struct.unpack_from('>Q',body,4)[0] for _,body in pending],[3])
    def test_diagnostic_disk_stall_does_not_hold_gameplay_thread(self):
        from service_log import ServiceLog
        entered=threading.Event()
        release=threading.Event()
        records=[]
        class SlowFile:
            def open(self,*args,**kwargs):return self
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def flush(self):pass
            def write(self,value):
                entered.set()
                if not release.wait(2):raise OSError('Writer was not released')
                records.append(json.loads(value))
        small_queue=queue.Queue(maxsize=1)
        with patch('service_log.queue.Queue',return_value=small_queue):
            log=ServiceLog(SlowFile())
        try:
            log.emit(dict(event='sent',sequence=1))
            self.assertTrue(entered.wait(1))
            log.emit(dict(event='sent',sequence=2))
            log.emit(dict(event='sent',sequence=3))
            self.assertEqual(log.dropped,1)
            self.assertEqual(records,[])
        finally:
            release.set()
            log.close()
        self.assertEqual([row['sequence'] for row in records],[1,2])

    def test_quiet_launcher_keeps_file_diagnostics_after_stdout_disconnects(self):
        from service_log import ServiceLog
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'server.jsonl'
            with patch('service_log.print',side_effect=BrokenPipeError,create=True) as output:
                log=ServiceLog(path,verbose_console=False)
                for event in ('bot_ai','listening','connection_ended'):
                    log.emit(dict(event=event))
                log.close()
            output.assert_called_once()
            self.assertEqual(json.loads(output.call_args.args[0])['event'],'listening')
            self.assertEqual([json.loads(line)['event'] for line in path.read_text().splitlines()],
                             ['bot_ai','listening','connection_ended'])

    def test_quiet_sessions_do_not_start_raw_capture_workers(self):
        from service_log import CaptureFile
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'packets.bin'
            with CaptureFile(path, enabled=False) as capture:
                capture.write(b'packet')
                self.assertEqual(capture.dropped, 0)
            self.assertFalse(path.exists())
            with CaptureFile(path) as capture:
                capture.write(b'packet')
            self.assertEqual(path.read_bytes(), b'packet')

    def test_mailbox_retries_file_errors_without_ending_the_game(self):
        from service_mailbox import BufferedMailbox
        mailbox = Mock()
        retried = threading.Event()
        mailbox.poll.side_effect = [PermissionError('file busy'), None]
        mailbox.publish.side_effect = lambda _: retried.set()
        hub = Mock()
        worker = BufferedMailbox(mailbox, hub)
        try:
            worker.publish({'ready': True})
            deadline = time.perf_counter()+2
            while worker.status_error() != 'file busy' and time.perf_counter() < deadline:
                time.sleep(.005)
            self.assertEqual(worker.status_error(), 'file busy')
            self.assertTrue(retried.wait(2))
            while worker.status_error() is not None and time.perf_counter() < deadline:
                time.sleep(.005)
            self.assertIsNone(worker.status_error())
            self.assertTrue(worker.thread.is_alive())
            mailbox.publish.assert_called_with({'ready': True})
        finally:
            worker.close()

    def test_cadence_coalesces_missed_work_and_does_not_follow_packet_rate(self):
        cadence = ServiceCadence()
        calls = sum(cadence.due('population', i / 10000) for i in range(10000))
        self.assertEqual(calls, 5)
        self.assertTrue(cadence.due('population', 30))
        self.assertFalse(cadence.due('population', 30))
        self.assertTrue(cadence.due('position', 30))
        self.assertTrue(cadence.due('control', 30))

    def test_background_overrun_defers_world_work_without_consuming_its_turn(self):
        cadence = ServiceCadence()
        with patch('service_pacing.time.perf_counter', return_value=1.016), \
                patch('service_pacing.time.monotonic', return_value=1.016):
            self.assertFalse(cadence.background_due('population', 1.010))
            self.assertTrue(cadence.due('combat'))
            self.assertTrue(cadence.background_due('population', 1.026))
            self.assertFalse(cadence.background_due('population', 1.026))

    def test_aircraft_does_not_schedule_indoor_geometry(self):
        from types import SimpleNamespace
        from control_actions import ControlSession
        from test_control_panel import ready_game
        game = ready_game()
        game.seated = True
        finder = unittest.mock.Mock()
        terrain = SimpleNamespace(indoor_floors=finder, houses=[])
        population = WorldPopulation(ControlSession(game), terrain)
        self.assertEqual(population.tick(), [])
        finder.ready_buildings.assert_not_called()

    def test_pending_client_packets_get_priority_with_a_bounded_world_wait(self):
        cadence = ServiceCadence()
        self.assertFalse(cadence.background_ready(True,1.))
        self.assertFalse(cadence.background_ready(True,1.03))
        self.assertTrue(cadence.background_ready(True,1.05))
        self.assertFalse(cadence.background_ready(True,1.06))
        self.assertTrue(cadence.background_ready(False,1.061))
        self.assertFalse(cadence.background_ready(True,1.1))

    def test_encrypted_flood_keeps_door_pickup_and_reload_responsive(self):
        self.run_encrypted_flood()

    def test_landing_loot_and_door_bypass_queued_peer_updates(self):
        self.run_encrypted_flood(landing=True)

    def run_encrypted_flood(self, *, landing=False):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            from test_control_panel import jeep_template
            jeep=root/'jeep.bin';jeep.write_bytes(jeep_template())
            terrain = root/'terrain.xml'
            terrain.write_text('<root><PxHeightField><NbRows>2</NbRows><NbColumns>2</NbColumns>'
                '<samples>6500 6500 6500 6500</samples></PxHeightField><PxRigidStatic>'
                '<GlobalPose>.5 .5 .5 .5 0 0 0</GlobalPose><PxHeightFieldGeometry>'
                '<RowScale>1000000</RowScale><ColumnScale>1000000</ColumnScale>'
                '<HeightScale>1</HeightScale></PxHeightFieldGeometry></PxRigidStatic></root>')
            with socket.socket() as reserved:
                reserved.bind(('127.0.0.1', 0)); port = reserved.getsockname()[1]
            argv = ['local_server.py','--seconds','12','--port',str(port),'--single-session',
                    '--gameplay-prototype','--gameplay-inventory','--gameplay-ground-loot',
                    '--gameplay-doors','--world-populate','--world-terrain',str(terrain),
                    '--ingame-overlay','--control-vehicle-template',str(jeep),'--control-client-boarding',
                    '--gameplay-reload-seconds','.15']
            errors = queue.Queue(); output = io.StringIO(); calls = []
            original_tick = WorldPopulation.tick
            original_landing_loot = WorldPopulation.landing_loot
            landing_entities = set()
            added_burst = False
            first_batch_marker = struct.pack('>QI', 0x100, 1)
            last_batch_marker = struct.pack('>QI', 0x100, 2)

            def slow_tick(population):
                nonlocal added_burst
                calls.append(time.monotonic())
                time.sleep(.006)  # Repeated per packet this exceeds 3 seconds.
                replies = original_tick(population)
                if replies and not added_burst:
                    added_burst = True
                    if landing:
                        game=population.control.gameplay
                        game.aircraft_continue_route=True
                        game.aircraft_exit_at=time.monotonic()
                        game.accept_self_position(game.player_position)
                    return [(0x2b, first_batch_marker)] * 80 + replies + [(0x2c, last_batch_marker)]
                return replies

            def serve():
                try: local_server.main()
                except BaseException as error: errors.put(error)

            def track_landing_loot(population, position, now):
                replies = original_landing_loot(population, position, now)
                landing_entities.update(struct.unpack_from('>Q', body, 4)[0]
                                        for mid, body in replies if mid == 0x821)
                return replies

            with patch.object(local_server,'__file__',str(root/'recovery/local_server.py')), \
                    patch('sys.argv',argv), patch.object(WorldPopulation,'tick',slow_tick), \
                    patch.object(WorldPopulation,'landing_loot',track_landing_loot), \
                    patch.object(local_server,'OverlayProcess',return_value=contextlib.nullcontext()), \
                    contextlib.redirect_stdout(output), contextlib.ExitStack() as cleanup:
                server = threading.Thread(target=serve,daemon=True);server.start()
                cleanup.callback(server.join,4)
                client = None
                deadline = time.monotonic()+3
                while time.monotonic()<deadline and server.is_alive():
                    try:
                        client = socket.create_connection(('127.0.0.1',port),timeout=.1);break
                    except OSError: time.sleep(.01)
                self.assertIsNotNone(client,output.getvalue())
                with client:
                    client.settimeout(3)
                    client.sendall(frame(3,struct.pack('>IIII',3,0,3,1)+b'\0'))
                    _, extension, *_ = read_frame(client)
                    client.sendall(frame(9,extension))
                    self.assertEqual(read_frame(client)[0],4)
                    self.assertEqual(read_frame(client)[0],1)

                    def request(mid,body=b''):
                        app=struct.pack('>IH',26+len(body),mid)+bytes(16)+struct.pack('>I',mid)+body
                        return frame(0,body=encrypt(app,bytes(16)))

                    vehicle_uid = None

                    def receive_until(wanted,limit,*,landing_only=False):
                        nonlocal vehicle_uid
                        while time.monotonic()<limit:
                            _,_,cipher,*_=read_frame(client)
                            app=decrypt(cipher,bytes(16));mid=struct.unpack_from('>H',app,4)[0]
                            if mid==0x654b and vehicle_uid is None:
                                vehicle_uid=struct.unpack_from('>Q',app,10)[0]
                            if landing_only and mid==0x2c:
                                self.fail('Landing loot was delayed until after the peer backlog')
                            if mid==wanted and (not landing_only or struct.unpack_from('>Q',app,14)[0] in landing_entities):
                                return app[10:]
                        self.fail(f'No {wanted:#x} response')

                    client.sendall(request(0xdcd,bytes(4)))
                    client.sendall(request(0x2a,struct.pack('>I3i',1,325800,271700,6501)))
                    if landing:
                        loot=receive_until(0x821,time.monotonic()+2,landing_only=True)
                        entity,name_size=struct.unpack_from('>QI',loot,4)
                        position=struct.unpack_from('>3i',loot,16+name_size+10)
                        pickup=struct.pack('>IIQBHB3iB',entity,0,0,0,0,1,*position,0)
                        client.sendall(request(0x6f57,struct.pack('>II',17415,1))+request(0x3b63,pickup))
                        self.assertEqual(receive_until(0x6f55,time.monotonic()+2),struct.pack('>5I',17415,1,1,0,0))
                        self.assertEqual(struct.unpack('>Q',receive_until(0x82b,time.monotonic()+2))[0],entity)
                        client.sendall(frame(13))
                        server.join(4)
                        self.assertFalse(server.is_alive())
                        if not errors.empty():raise errors.get()
                        self.assertIn('"event": "landing_loot_sent"',output.getvalue())
                        return
                    receive_until(0x821,time.monotonic()+2)
                    self.assertEqual(receive_until(0x2b,time.monotonic()+2),first_batch_marker)
                    client.sendall(request(0x6f57,struct.pack('>II',17415,1)))
                    self.assertEqual(receive_until(0x6f55,time.monotonic()+2),struct.pack('>5I',17415,1,1,0,0))
                    pickup=struct.pack('>IIQBHB3iB',0x400001,0,0,0,0,1,325800,271700,6501,0)
                    client.sendall(request(0x3b63,pickup))
                    self.assertEqual(struct.unpack('>Q',receive_until(0x82b,time.monotonic()+2))[0],0x400001)
                    self.assertEqual(receive_until(0x2c,time.monotonic()+2),last_batch_marker)
                    flood=request(0x3783,bytes(120))*600
                    started=time.monotonic()
                    client.sendall(flood+request(0x6f57,struct.pack('>II',17415,1)))
                    self.assertEqual(receive_until(0x6f55,started+2),struct.pack('>5I',17415,1,1,0,0))
                    elapsed=time.monotonic()-started
                    self.flood_elapsed=elapsed
                    self.assertLess(elapsed,1.5, 'Background work still runs for every incoming packet')
                    self.assertLess(len(calls),20)
                    started=time.monotonic()
                    client.sendall(flood+request(0x3b63,struct.pack('>I',0x400000)+pickup[4:]))
                    receive_until(0x3b66,started+2)
                    self.assertLess(time.monotonic()-started,1.5)
                    # A finite timed reload still advances with traffic queued.
                    shot=struct.pack('>6fIB',1,2,3,1,102,3,1,0)
                    client.sendall(request(0x11d3,shot)+request(0x49c,struct.pack('>I',1)))
                    receive_until(0x49d,time.monotonic()+2)
                    door=request(0x6f57,struct.pack('>II',17415,0))
                    client.sendall(flood+door[:16])
                    receive_until(0x4a0,time.monotonic()+2)
                    # The trailing door frame is not complete until after
                    # the reload finishes. Gameplay timers must still run.
                    client.sendall(door[16:])
                    receive_until(0x6f55,time.monotonic()+2)
                    self.assertIsNotNone(vehicle_uid)
                    client.sendall(request(0x6541,struct.pack('>QI',vehicle_uid,1)))
                    receive_until(0x6542,time.monotonic()+2)
                    physics = struct.pack('>QIB3i',vehicle_uid,1,0,326100,271700,6600)+bytes(36)
                    started=time.monotonic()
                    client.sendall(request(0x6549,physics)*600+request(0x6543,b'\x25')*21)
                    leave=receive_until(0x6544,started+2)
                    self.assertEqual(struct.unpack_from('>Q',leave)[0],vehicle_uid)
                    self.assertLess(time.monotonic()-started,1.5)
                    client.sendall(request(0x6f57,struct.pack('>II',17415,1)))
                    receive_until(0x6f55,time.monotonic()+2)
                    client.sendall(frame(13))
                server.join(4)
                self.assertFalse(server.is_alive())
            if not errors.empty():raise errors.get()
            log=next((root/'recovery/logs').glob('*/server.jsonl'))
            rows=[json.loads(line) for line in log.read_text(encoding='utf8').splitlines()]
            first_door=next(i for i,row in enumerate(rows) if row.get('message_id')==0x6f55)
            first_pickup=next(i for i,row in enumerate(rows) if row.get('message_id')==0x82b)
            first_world=next(i for i,row in enumerate(rows) if row['event']=='world_population_sent')
            self.assertLess(first_door,first_world, 'A door response waited for the entire world update')
            self.assertLess(first_pickup,first_world, 'A pickup response waited for the entire world update')
            self.assertEqual(sum(x['event']=='application_message' and x.get('message_id')==0x3783 for x in rows),1800)
            self.assertEqual(sum(x['event']=='application_message' and x.get('message_id')==0x6549 for x in rows),600)
            exits=[x for x in rows if x['event']=='vehicle_exit_request']
            self.assertEqual(sum(not x['retry'] for x in exits),1)
            self.assertLess(len(exits),5)
            self.assertNotIn('"event": "application_message"',output.getvalue())
            self.assertTrue(any(x['event']=='service_loop_statistics' for x in rows))


if __name__=='__main__':unittest.main()
