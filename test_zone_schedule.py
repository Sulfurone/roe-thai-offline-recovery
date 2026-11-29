import json
import contextlib
from dataclasses import replace
import io
from pathlib import Path
import math
import random
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from offline_client_map import ThaiClientMap
from offline_gameplay import OfflineGameplay
from offline_zones import Circle
from offline_zone_schedule import ZonePlan,ZoneStage,ZoneSchedule


def plan():
    return ZonePlan(Circle(200000,200000,150000),
        (ZoneStage(Circle(205000,200000,100000),10,20),
         ZoneStage(Circle(210000,200000,50000),5,10)))


def schedule():
    game=OfflineGameplay();game.actor_ready=True;game.player_position=(200000,200000,6501)
    return ZoneSchedule(game,SimpleNamespace(height_at=lambda x,y:6500),plan())


class ZoneScheduleTests(unittest.TestCase):
    def test_bots_depart_two_minutes_early_with_a_detour_budget(self):
        daily=ZonePlan.read(Path(__file__).with_name('examples')/'thai-match-circle-plan.json')
        ground=schedule();pacing=ZoneSchedule(ground.game,ground.terrain,daily);pacing.started=120
        self.assertEqual(pacing.migration_target(301,(220000,200000,6500)),daily.stages[0].target)

    def test_far_bots_leave_before_the_last_minute_and_closed_zone_stops_running(self):
        daily=ZonePlan.read(Path(__file__).with_name('examples')/'thai-match-circle-plan.json')
        ground=schedule()
        pacing=ZoneSchedule(ground.game,ground.terrain,daily)
        pacing.started=120
        self.assertEqual(pacing.migration_target(140,(220000,200000,6500)),daily.initial)
        self.assertEqual(pacing.migration_target(140,(0,0,6500)),daily.stages[0].target)
        self.assertEqual(pacing.migration_target(200,(85000,80000,6500),500,True),daily.stages[0].target)
        self.assertEqual(pacing.migration_target(360,(220000,200000,6500)),daily.stages[0].target)
        self.assertIsNone(pacing.migration_target(1590,(220000,200000,6500)))

    def test_random_match_zones_are_repeatable_nested_and_keep_pacing(self):
        daily=ZonePlan.read(Path(__file__).with_name('examples')/'thai-match-circle-plan.json')
        terrain=SimpleNamespace(height_at=lambda x,y: 9500 if 85000<=x<=320000 and 85000<=y<=320000 else 6000)
        first=daily.randomize(random.Random(13),terrain)
        self.assertEqual(first,daily.randomize(random.Random(13),terrain))
        self.assertNotEqual(first,daily.randomize(random.Random(14),terrain))
        self.assertEqual(first.initial,daily.initial)
        self.assertEqual(first.reveal_delay,120)
        previous=first.initial
        for stage,template in zip(first.stages,daily.stages):
            circle=stage.target
            self.assertEqual((circle.radius,stage.wait,stage.shrink),(template.target.radius,template.wait,template.shrink))
            self.assertLessEqual(math.hypot(circle.x-previous.x,circle.y-previous.y)+circle.radius,previous.radius)
            previous=circle
        inner=first.stages[-2].target
        self.assertEqual((previous.x,previous.y),(inner.x,inner.y))
        for i in range(8):
            angle=i*math.tau/8
            self.assertGreaterEqual(terrain.height_at(inner.x+inner.radius*math.cos(angle),
                                                      inner.y+inner.radius*math.sin(angle)),6500)

    def test_daily_plan_reveals_each_target_and_sends_all_five_shrink_transitions(self):
        daily=ZonePlan.read(Path(__file__).with_name('examples')/'thai-match-circle-plan.json')
        self.assertEqual(daily.stages[-2].target.radius,12000)
        self.assertEqual(daily.stages[-1].target.radius,0)
        ground=schedule()
        pacing=ZoneSchedule(ground.game,ground.terrain,daily)
        for now in (0,119.99):
            self.assertEqual(pacing.tick(now),[])
            self.assertIsNone(pacing.countdown(now))
            self.assertIsNone(pacing.circle_at(now))

        windows=((120,420,660),(660,840,960),(960,1080,1200),(1200,1320,1380),
                 (1380,1500,1590))
        self.assertEqual(len(daily.stages),len(windows))
        for stage,(reveal,start,finish) in zip(daily.stages,windows):
            with self.subTest(reveal=reveal):
                wait_packet=pacing.tick(reveal)[0]
                self.assertEqual(wait_packet[0],0x47b)
                wait=struct.unpack('>IfIiifiif',wait_packet[1])
                target=stage.target
                self.assertEqual(wait[:3],(0,0.,start-reveal))
                self.assertEqual(wait[6:],(target.x,target.y,target.radius or pacing.MIN_MAP_RADIUS))
                self.assertEqual(pacing.countdown(reveal),(0,start-reveal))
                self.assertEqual(pacing.tick(start-.01),[])
                shrink_packet=pacing.tick(start)[0]
                self.assertEqual(shrink_packet[0],0x47b)
                self.assertEqual(struct.unpack('>IfIiifiif',shrink_packet[1])[:3],
                                 (2,0.,finish-start))
                self.assertEqual(pacing.countdown(start),(2,finish-start))
                self.assertEqual(pacing.tick(finish-.01),[])

        self.assertEqual(pacing.circle_at(1545)[2],6000)
        self.assertEqual(pacing.circle_at(1590)[2],0)
        closed_packet=pacing.tick(1590)[0][1]
        self.assertEqual(struct.unpack('>IfIiifiif',closed_packet)[5::3],
                         (pacing.MIN_MAP_RADIUS,pacing.MIN_MAP_RADIUS))
        self.assertEqual(pacing.countdown(1590),(3,0))
        self.assertTrue(pacing.finished)
        for x in (0,409600):
            for y in (0,409600):
                self.assertLessEqual((x-daily.initial.x)**2+(y-daily.initial.y)**2,daily.initial.radius**2)

    def test_ground_readiness_wait_shrink_skip_and_final_snapshot(self):
        pacing=schedule()
        pacing.game.seated=True
        self.assertEqual(pacing.tick(0),[])
        pacing.game.seated=False;pacing.game.player_position=(200000,200000,75000)
        self.assertEqual(pacing.tick(1),[])
        pacing.game.player_position=(200000,200000,6501)
        self.assertEqual(pacing.tick(2),[])
        self.assertEqual(pacing.tick(4.99),[])
        def state(now):
            packets=pacing.tick(now)
            self.assertEqual([m for m,_ in packets],[0x47b])
            return struct.unpack('>IfIiifiif',packets[0][1])
        self.assertEqual(state(5)[:3],(0,0.,10))
        self.assertEqual(pacing.countdown(7.2),(0,8))
        self.assertEqual(pacing.tick(5.5),[])
        self.assertEqual(state(15)[:3],(2,0.,20))
        self.assertEqual(pacing.tick(25),[])
        self.assertEqual(pacing.countdown(25),(2,10))
        # A delayed loop sends the current state, not obsolete phase packets.
        self.assertEqual(state(42)[:3],(2,2.,10))
        self.assertEqual(pacing.last_event['stage'],1)
        final=state(50)
        self.assertEqual(final[:3],(0,0.,1))
        self.assertEqual(final[3:6],final[6:9])
        self.assertEqual(pacing.tick(60),[])
        self.assertTrue(pacing.finished)
        self.assertIsNone(pacing.countdown(60))

    def test_stale_water_dead_and_interrupted_ground_readiness_do_not_arm(self):
        pacing=schedule();game=pacing.game
        self.assertEqual(pacing.tick(0),[])
        game.seated=True;self.assertEqual(pacing.tick(2),[])
        game.seated=False;self.assertEqual(pacing.tick(3),[])
        self.assertEqual(pacing.tick(5),[])
        self.assertIsNone(pacing.started)
        game.require_self_position_for_drop=True
        self.assertEqual(pacing.tick(6),[])
        game.accept_self_position(game.player_position,now=7)
        self.assertEqual(pacing.tick(7),[])
        game.vitals.damage(1000)
        self.assertEqual(pacing.tick(10),[])
        self.assertIsNone(pacing.started)
        pacing=schedule();pacing.terrain.height_at=lambda x,y:6400
        self.assertEqual(pacing.tick(100),[])

    def test_aircraft_round_starts_at_boarding_even_if_landing_is_late(self):
        game=OfflineGameplay(vehicle_config=4,auto_board=True,aircraft_route_speed=5000)
        daily=ZonePlan.read(Path(__file__).with_name('examples')/'thai-match-circle-plan.json')
        pacing=ZoneSchedule(game,SimpleNamespace(height_at=lambda x,y:7000),daily)
        game.actor_ready=True
        game.player_position=(200000,200000,7000)
        self.assertEqual(pacing.tick(200),[])
        game.board(now=400)
        game.leave(now=420,position=(200000,200000,40000))
        self.assertIsNone(game.route_started)
        game.require_self_position_for_drop=True
        game.deployment_phase='descending'
        self.assertEqual(pacing.tick(519.99),[])
        packet=pacing.tick(520.25)[0]
        self.assertEqual(packet[0],0x47b)
        self.assertEqual(struct.unpack('>IfIiifiif',packet[1])[:3],(0,.25,300))
        self.assertEqual(pacing.started,520)
        self.assertEqual(game.aircraft_boarded_at,400)
        self.assertEqual(pacing.tick(819.99),[])
        self.assertEqual(struct.unpack('>IfIiifiif',pacing.tick(820)[0][1])[:3],(2,0.,240))

    def test_legacy_aircraft_plan_waits_for_exit_and_fresh_feet(self):
        game = OfflineGameplay(vehicle_config=4, auto_board=True)
        game.actor_ready = True
        game.require_self_position_for_drop = True
        terrain = SimpleNamespace(height_at=lambda x,y: 7000)
        daily = ZonePlan.read(Path(__file__).with_name('examples')/'thai-match-circle-plan.json')
        pacing = ZoneSchedule(game, terrain, replace(daily,reveal_delay=0))
        ground = (200000,200000,7000)
        for now in (0,3,500):
            game.accept_self_position(ground, now)
            self.assertEqual(pacing.tick(now), [])
        self.assertIsNone(pacing.ready_since)
        game.board(now=501)
        game.accept_self_position(ground, 502)
        self.assertEqual(pacing.tick(502), [])
        game.leave(now=502.5, position=(200000,200000,75000))
        self.assertEqual(pacing.tick(503), [])
        game.accept_self_position((200000,200000,18000), 504)
        self.assertEqual(pacing.tick(504), [])
        self.assertIsNone(pacing.ready_since)
        for now in (505,506,507,508):
            game.accept_self_position(ground, now)
            packets = pacing.tick(now)
            if now < 508:
                self.assertEqual(packets, [])
        self.assertEqual(struct.unpack('>IfIiifiif', packets[0][1])[:3], (0,0.,300))
        self.assertEqual(pacing.tick(807), [])
        self.assertEqual(pacing.countdown(807), (0,1))
        self.assertEqual(struct.unpack('>IfIiifiif', pacing.tick(808)[0][1])[:3], (2,0.,240))

    def test_interpolation_roundoff_does_not_block_dry_ground(self):
        pacing=schedule();pacing.terrain.height_at=lambda x,y:6499.999999999999
        self.assertEqual(pacing.tick(0),[])
        self.assertEqual(len(pacing.tick(3)),1)
        pacing=schedule();pacing.terrain.height_at=lambda x,y:6499.99
        self.assertEqual(pacing.tick(0),[])
        self.assertEqual(pacing.tick(3),[])

    def test_legacy_thai_low_quay_plan_uses_fresh_feet(self):
        game=OfflineGameplay()
        game.actor_ready=True
        game.require_self_position_for_drop=True
        field=SimpleNamespace(width=409600,height_at=lambda x,y:6487.5 if x>=270000 else 1867.3)
        terrain=ThaiClientMap(field,b'',[],[])
        daily=ZonePlan.read(Path(__file__).with_name('examples')/'thai-match-circle-plan.json')
        pacing=ZoneSchedule(game,terrain,replace(daily,reveal_delay=0))
        for now in range(100,105):
            game.accept_self_position((6265,11120,4445),now)
            self.assertEqual(pacing.tick(now),[])
        for now in range(105,110):
            game.accept_self_position((279335,379468,75000),now)
            self.assertEqual(pacing.tick(now),[])
        self.assertIsNone(pacing.ready_since)
        for now in range(110,114):
            game.accept_self_position((279335,379468,6486),now)
            # An older motion report must not override last-read feet.
            game.player_position=(279335,379468,75000)
            packets=pacing.tick(now)
            if now<113:self.assertEqual(packets,[])
        self.assertEqual([mid for mid,_ in packets],[0x047b])
        self.assertEqual(pacing.started,113)
        self.assertEqual(pacing.countdown(113),(0,300))

    def test_plan_schema_bounds_and_strictly_contained_shrinking_circles(self):
        data=dict(version=1,initial=dict(x=200000,y=200000,radius=150000),
                  stages=[dict(target=dict(x=205000,y=200000,radius=100000),wait=10,shrink=20)])
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'plan.json';path.write_text(json.dumps(data),encoding='utf8')
            self.assertEqual(ZonePlan.read(path),ZonePlan(plan().initial,plan().stages[:1]))
            path.write_text(json.dumps(dict(data,reveal_delay=120)),encoding='utf8')
            self.assertEqual(ZonePlan.read(path).reveal_delay,120)
            for change in ('unknown','bool','outside','same','time','oversize','bad_delay','long_delay'):
                broken=json.loads(json.dumps(data))
                if change=='unknown':broken['command']='ignored?'
                if change=='bool':broken['version']=True
                if change=='outside':broken['stages'][0]['target']['x']=400000
                if change=='same':broken['stages'][0]['target']=broken['initial']
                if change=='time':broken['stages'][0]['wait']=0
                if change=='oversize':broken['stages']*=21
                if change=='bad_delay':broken['reveal_delay']=True
                if change=='long_delay':broken['reveal_delay']=3601
                path.write_text(json.dumps(broken),encoding='utf8')
                with self.assertRaises(ValueError):ZonePlan.read(path)
            path.write_text(' '*16385,encoding='utf8')
            with self.assertRaises(ValueError):ZonePlan.read(path)
            import local_server
            for argv,expected in ((['local_server.py','--world-zone-plan',str(path)],'requires'),
                (['local_server.py','--world-zone-plan',str(path),'--gameplay-prototype',
                  '--world-populate','--gameplay-inventory','--gameplay-ground-loot',
                  '--world-client-ground'],'Cannot prepare local circle plan')):
                stderr=io.StringIO()
                with patch('sys.argv',argv),contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as error:local_server.main()
                self.assertEqual(error.exception.code,2)
                self.assertIn(expected,stderr.getvalue())


if __name__=='__main__':unittest.main()
