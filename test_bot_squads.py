import math
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from control_actions import ControlSession
from offline_bot_ai import BotAI
from offline_bot_descent import BotInsertion
from offline_bot_driving import remote_car_motion
from offline_bot_squads import BotSquads
from offline_bots import MOTION_STAND
from offline_collision import rotate
from offline_combat import BotCombat, Shot
from offline_gameplay import OfflineGameplay
from offline_population import WorldPopulation
from offline_round_result import LocalRoundResult
from offline_visibility import StaticVisibility
from test_bot_descent import Flat, roster
from test_control_panel import jeep_template


def setup(count=7):
    game=OfflineGameplay()
    game.actor_ready=True
    game.player_position=(120000,120000,6505)
    game.accept_self_position(game.player_position,100)
    bots=roster(count)
    squads=BotSquads(game,bots)
    population=WorldPopulation(ControlSession(game),Flat(),bots=bots)
    visibility=StaticVisibility(population.terrain,[])
    ai=BotAI(game,bots,population,visibility)
    ai.WARMUP=ai.EQUIP_DELAY=0
    for index,uid in enumerate(bots.vitals):
        point=(120000+index*400,121000,6505)
        bots.actors[uid]=dict(position=point,origin=point,created=0,landed_at=0,sequence=1)
        bots.active.add(uid)
    return game,bots,squads,ai,population


class SquadTests(unittest.TestCase):
    def test_remote_enemy_squad_can_find_and_drive_a_roadside_vehicle(self):
        game,bots,squads,ai,population=setup()
        bots.keep_loaded=True
        enemy=bots.FIRST_UID+3
        car_position=(184900,181400,6600)
        population.terrain.roadside=lambda _: [car_position]
        population.control.vehicle_template=jeep_template()
        for uid in squads.members(enemy):
            position=(185000,180000+(uid-enemy)*420,6505)
            bots.actors[uid].update(position=position,origin=position)
        bots.zones=SimpleNamespace(migration_target=lambda _:SimpleNamespace(x=201000,y=180000,radius=600))
        driven=False
        for step in range(40):
            packets=ai.tick(100+step*.25)
            population.unload_far(game.player_position)
            if any(message==0x6575 for message,_ in packets):
                driven=True
                break
        self.assertTrue(driven)
        car_uid,=population.remote_vehicle_ids
        driver=population.control.bot_drivers[car_uid]
        self.assertTrue(squads.same_team(driver,enemy))
        self.assertNotIn(driver,ai.detailed)
        self.assertNotEqual(population.control.vehicles[car_uid].vehicle_position,car_position)

    def test_rescue_interrupts_circle_run_and_resumes_it_after_revive(self):
        for detailed in (True,False):
            with self.subTest(detailed=detailed):
                game,bots,squads,ai,_=setup()
                uid,target,other=squads.members(game.actor_uid)[1:]
                for enemy,actor in bots.actors.items():
                    if not squads.same_team(uid,enemy):
                        actor['position']=(160000,160000,6505)
                game.seated=True
                bots.zones=SimpleNamespace(migration_target=lambda *_:
                                           SimpleNamespace(x=140000,y=121000,radius=4000))
                ai.tick(100)
                ai.tick(100.25)
                actor=bots.actors[uid]
                before=actor['position']
                actor['zone_running']=True
                bots.actors[target]['position']=(before[0]-180,before[1],before[2])
                bots.actors[other]['position']=(before[0]+1800,before[1],before[2])
                with patch('offline_vitals.time.monotonic',return_value=100.4):
                    bots.damage(target,1000)
                if not detailed:
                    ai.detailed=set()
                ai.tick(100.5)
                self.assertEqual(squads.rescues[uid][:2],(target,100.5))
                self.assertEqual(ai.brains[uid].phase,'reviving')
                self.assertFalse(actor.get('zone_running'))
                ai.tick(104)
                self.assertEqual(actor['position'],before)
                ai.tick(108.5)
                self.assertGreater(bots.vitals[target].current,0)
                self.assertTrue(actor['zone_running'])
                self.assertGreater(actor['position'][0],before[0])

    def test_ai_uses_unoccupied_car_to_reach_circle_and_releases_it(self):
        game, bots, _, ai, population = setup()
        control = population.control
        control.vehicle_template = jeep_template()
        control.exit_visibility = ai.visibility
        uid = bots.FIRST_UID+3
        for other in tuple(bots.active - {uid}):
            bots.active.remove(other)
            bots.actors[other]['position'] = (100000, 100000, 6505)
        bots.actors[uid]['position'] = (120000, 121000, 6505)
        position = (120050, 121050, 6505)
        control.spawn_vehicle(position)
        car_uid, car = next(iter(control.vehicles.items()))
        bots.zones = SimpleNamespace(migration_target=lambda *_: SimpleNamespace(x=128000, y=121050, radius=600))
        replies = dict(ai.tick(100))
        self.assertEqual(struct.unpack('>QIQ', replies[0x656d]), (car_uid, 0, uid))
        self.assertEqual(struct.unpack_from('>QII', replies[0x6542], 16), (uid, 1, 0))
        self.assertEqual(control.handle(0x6541, struct.pack('>QI', car_uid, 1)),
                         [car.board_notice(game.actor_uid, 1, error=1)])
        self.assertFalse(game.seated)
        motion = dict(ai.tick(100.25))[0x6575]
        self.assertEqual(len(motion), 69)
        self.assertEqual(struct.unpack_from('>Q', motion)[0], car_uid)
        self.assertGreater(car.vehicle_position[0], position[0])
        self.assertEqual(car.vehicle_position, bots.actors[uid]['position'])
        forward=rotate(struct.unpack_from('>4f',motion,len(motion)-16),(0,1,0))
        velocity=struct.unpack_from('>3f',motion,26)[:2]
        for axis in range(2):
            self.assertAlmostEqual(forward[axis],velocity[axis]/math.hypot(*velocity),delta=.012)
        for step in range(2, 49):
            replies = dict(ai.tick(100 + step * .25))
            if 0x6544 in replies:
                break
        self.assertIn(0x6544, replies)
        self.assertGreater(car.vehicle_position[0], 126900)
        self.assertNotIn(car_uid, control.bot_drivers)
        self.assertNotIn('vehicle_config', bots.actors[uid])
        self.assertNotEqual(car.vehicle_position, bots.actors[uid]['position'])

    def test_remote_car_model_faces_heading_in_all_four_directions(self):
        for heading in (0,math.pi/2,math.pi,-math.pi/2):
            with self.subTest(heading=heading):
                _,body=remote_car_motion(1,1,(0,0,0),(0.,0.,0.),heading)
                forward=rotate(struct.unpack_from('>4f',body,len(body)-16),(0,1,0))
                for actual,expected in zip(forward,(math.cos(heading),math.sin(heading),0)):
                    self.assertAlmostEqual(actual,expected,places=6)

    def test_circle_driver_parks_inside_the_safe_margin(self):
        game,bots,_,ai,population=setup()
        game.seated=True
        uid=bots.FIRST_UID
        point=bots.actors[uid]['position']
        control=population.control
        control.vehicle_template=jeep_template()
        control.spawn_vehicle(point)
        car=next(iter(control.vehicles.values()))
        zone=SimpleNamespace(x=point[0]+16000,y=point[1],radius=15000)
        bots.zones=SimpleNamespace(migration_target=lambda _:zone)
        self.assertTrue(ai.driving.board(uid,car,(zone.x,zone.y,point[2]),100,zone_run=True))
        bots.active.intersection_update({uid})
        for other,actor in bots.actors.items():
            if other!=uid:actor['position']=(60000,60000,6505)
        for step in range(50):
            ai.tick(100+step*.25)
            if uid not in ai.driving.trips:break
        self.assertNotIn(uid,ai.driving.trips)
        self.assertEqual(ai.driving.events[-1]['reason'],'safe_zone')
        self.assertGreater(zone.x-car.vehicle_position[0],9000)

    def test_driver_checks_clearance_beyond_the_next_step_and_parks_at_a_wall(self):
        game,bots,_,ai,population=setup()
        uid=bots.FIRST_UID
        control=population.control
        control.vehicle_template=jeep_template()
        control.exit_visibility=ai.visibility
        start=bots.actors[uid]['position']
        control.spawn_vehicle(start)
        car_uid,car=next(iter(control.vehicles.items()))
        destination=(start[0]+8000,start[1],start[2])
        with patch.object(ai.driving,'destination_step',return_value=None):
            self.assertEqual(ai.driving.board(uid,car,destination,97),[])
        self.assertNotIn(car_uid,control.bot_drivers)
        self.assertTrue(ai.driving.board(uid,car,destination,100))
        obstacle=(start[0]+450,start[1]+150,start[2]+100,30)
        ai.driving.visibility=StaticVisibility(population.terrain,[obstacle])
        self.assertIsNone(ai.driving.destination_step(car_uid,start,0,40,850,5))
        self.assertIsNotNone(ai.driving.destination_step(car_uid,start,0,40,200,5))
        wall=[(start[0]+180,start[1]+y,start[2]+100,140) for y in range(-1800,1801,90)]
        ai.driving.visibility=StaticVisibility(population.terrain,wall)
        replies={}
        for now in (100.25,101.0,101.9):
            replies.update(dict(ai.driving.tick(now,10,True,lambda *_:False)))
        self.assertIn(0x6544,replies)
        self.assertEqual(struct.unpack_from('>3f',replies[0x6575],26),(0.,0.,0.))
        self.assertEqual(car.vehicle_position,start)
        self.assertNotIn(car_uid,control.bot_drivers)
        self.assertNotIn('vehicle_config',bots.actors[uid])
        self.assertEqual(ai.driving.events[0]['reason'],'blocked')

    def test_driver_parks_after_steering_across_the_azimuth_boundary(self):
        for side in (-1, 1):
            with self.subTest(side=side):
                _, bots, _, ai, population = setup()
                uid = bots.FIRST_UID
                control = population.control
                control.vehicle_template = jeep_template()
                x, y, z = bots.actors[uid]['position']
                control.spawn_vehicle((x, y, z))
                car_uid, car = next(iter(control.vehicles.items()))
                driving = ai.driving
                self.assertTrue(driving.board(uid, car, (x-8000, y+side*800, z), 100))
                trip = driving.trips[uid]
                trip.retarget((x-8000, y-side*3600, z), 100.1)
                driving.tick(100.25, 10, True, lambda *_: None)
                self.assertGreater(side * trip.heading, math.pi)

                with patch.object(driving, 'destination_step', return_value=None):
                    driving.tick(100.5, 15, True, lambda *_: None)
                    stopped = dict(driving.tick(102.1, 47, True, lambda *_: None))

                self.assertIn(0x6544, stopped)
                actor, _, _, _, _, stance = struct.unpack_from('>QH3iB', stopped[0x25])
                self.assertEqual((actor, stance), (uid, MOTION_STAND))
                _, azimuth, _, _ = struct.unpack('>bHHI', stopped[0x25][-9:])
                facing = (2 * azimuth / 65535 - 1) * math.pi
                self.assertAlmostEqual(facing, math.remainder(trip.heading, math.tau), delta=.0001)
                self.assertNotIn(uid, driving.trips)
                self.assertNotIn(car_uid, control.bot_drivers)
                self.assertEqual(driving.events[0]['reason'], 'blocked')

    def test_driver_keeps_its_seat_when_a_temporary_obstacle_clears(self):
        _,bots,_,ai,population=setup()
        uid=bots.FIRST_UID
        control=population.control
        control.vehicle_template=jeep_template()
        start=bots.actors[uid]['position']
        control.spawn_vehicle(start)
        car_uid,car=next(iter(control.vehicles.items()))
        destination=(start[0]+8000,start[1],start[2])
        self.assertTrue(ai.driving.board(uid,car,destination,100))
        with patch.object(ai.driving,'destination_step',return_value=None):
            replies=dict(ai.driving.tick(100.25,10,True,lambda *_:None))
        self.assertNotIn(0x6544,replies)
        self.assertEqual(control.bot_drivers[car_uid],uid)
        replies=dict(ai.driving.tick(100.5,15,True,lambda *_:None))
        self.assertNotIn(0x6544,replies)
        self.assertGreater(car.vehicle_position[0],start[0])
        self.assertIsNone(ai.driving.trips[uid].blocked_at)

    def test_all_inserted_participants_load_early_and_allies_keep_their_models(self):
        game,bots,squads,_,population=setup(63)
        bots.keep_loaded=True
        game.player_position=(200,200,6505)
        for step in range(21):bots.update_interest(game.player_position,100+step*.2)
        self.assertEqual(len(bots.active),63)
        self.assertTrue(set(squads.members(game.actor_uid)[1:]).issubset(bots.active))
        game.player_position=(400000,400000,6505)
        self.assertFalse(any(mid==0x605 for mid,_ in bots.update_interest(game.player_position,110)))
        self.assertEqual(len(bots.active),63)

    def test_ally_landing_avoids_compound_and_stays_fixed_near_touchdown(self):
        class Compound(Flat):
            def peer_walkable(self,x,y):
                return None if x<121000 else 6500
        game=OfflineGameplay(vehicle_config=4,aircraft_continue_route=True,
                             aircraft_route_end=(409400,204800,75000),aircraft_route_speed=5000)
        bots=roster(63);BotSquads(game,bots)
        population=WorldPopulation(ControlSession(game),Compound(),bots=bots)
        insertion=population.insertion
        landing=insertion.nearby_landing((120000,120000,6505),1)
        self.assertIsNotNone(landing)
        self.assertGreaterEqual(landing[0],121000)
        self.assertEqual(landing[2],6505)
        game.route_origin=(200,204800,75000);game.route_started=100
        insertion.start()
        game.aircraft_exit_at=112;game.player_position=(120000,120000,6505)
        insertion.plan_allies(112)
        original=insertion.routes[bots.FIRST_UID]
        game.player_position=(150000,150000,6505)
        insertion.plan_allies(150)
        self.assertEqual(insertion.routes[bots.FIRST_UID],original)

    def test_opening_flight_keeps_v12_map_path_until_manual_jump(self):
        game,bots,_,_,_=setup()
        game.vehicle_config=4
        squads=BotSquads(game,bots)
        # The first position arrives before automatic boarding. Do not
        # cache the self row in that interval, or during the flight itself.
        self.assertEqual(squads.tick(100),[])
        self.assertEqual(squads.next_snapshot,0)
        game.board(now=102)
        self.assertEqual(squads.tick(102),[])
        self.assertEqual(squads.tick(130),[])
        with patch('offline_gameplay.time.monotonic',return_value=131):
            replies=game.handle(0x6566,b'\0')
        self.assertIn(0x6544,[mid for mid,_ in replies])
        self.assertEqual([mid for mid,_ in squads.tick(131)],[0xd70])
        self.assertEqual(squads.tick(131.1),[])
        self.assertEqual([mid for mid,_ in squads.tick(131.5)],[0xd70])

    def test_automatic_aircraft_exit_also_enables_team_snapshots(self):
        game,bots,_,_,_=setup()
        game.vehicle_config=4;game.auto_exit_after=5
        squads=BotSquads(game,bots)
        game.board(now=100)
        self.assertEqual(squads.tick(104),[])
        self.assertIn(0x6544,[mid for mid,_ in game.tick(105)])
        self.assertEqual([mid for mid,_ in squads.tick(105)],[0xd70])

    def test_native_map_preserves_the_live_aircraft_state_and_position(self):
        game,bots,squads,_,_=setup()
        game.seated=True;game.vehicle_config=4
        game.vehicle_position=(200000,210000,75000)
        body=squads.native_snapshot()[1]
        length=struct.unpack_from('>I',body,12)[0]
        offset=16+length
        self.assertEqual(struct.unpack_from('>3i',body,offset),game.vehicle_position)
        self.assertEqual(struct.unpack_from('>I',body,offset+29)[0],4)
        game.seated=False
        body=squads.native_snapshot()[1]
        self.assertEqual(struct.unpack_from('>I',body,offset+29)[0],0)

    def test_legacy_duo_choice_also_allocates_matching_teams(self):
        game=OfflineGameplay();bots=roster(63)
        squads=BotSquads(game,bots,size=2)
        self.assertEqual(len(squads.members(game.actor_uid)),2)
        self.assertEqual(len(set(squads.teams.values())),32)

    def test_allies_follow_player_outside_the_next_circle(self):
        from types import SimpleNamespace
        game,bots,_,ai,_=setup()
        uid=bots.FIRST_UID
        for enemy in range(uid+3,uid+7):
            bots.actors[enemy]['position']=(160000,160000,6505)
        bots.zones=SimpleNamespace(migration_target=lambda *_:SimpleNamespace(x=120000,y=121000,radius=500))
        ai.previous_tick=100
        ai.brain_for(uid,100)
        game.player_position=(125000,121000,6505)
        game.accept_self_position(game.player_position,100)
        before=bots.actors[uid]['position']
        ai.tick(100.5)
        self.assertGreater(bots.actors[uid]['position'][0],before[0])
        self.assertEqual(ai.brains[uid].phase,'follow_squad')
        self.assertFalse(bots.actors[uid].get('zone_running'))

    def test_q_waypoint_redirects_allies_and_holds_them_until_a_minute_without_q(self):
        for detailed in (True,False):
            with self.subTest(detailed=detailed):
                game,bots,squads,ai,_=setup()
                allies=squads.members(game.actor_uid)[1:]
                for uid,actor in bots.actors.items():
                    if uid not in allies:
                        actor['position']=(160000,160000,6505)
                if not detailed:
                    bots.active.clear()

                def ping(point,now):
                    body=struct.pack('>3iB3iB3iB',*game.player_position,0,*point,0,*point,0)
                    self.assertEqual(squads.handle(0xd7a,body,now),
                                     [(0xd7b,struct.pack('>Q3iBB',game.actor_uid,*point,0,0))])

                first=(123000,121000,6505)
                ping(first,100)
                start={uid:bots.actors[uid]['position'] for uid in allies}
                ai.tick(100)
                ai.tick(100.5)
                for uid in allies:
                    self.assertLess(math.dist(bots.actors[uid]['position'],first),math.dist(start[uid],first))

                latest=(120400,123800,6505)
                ping(latest,101)
                for step in range(20):
                    ai.tick(101+step*.5)
                held={uid:bots.actors[uid]['position'] for uid in allies}
                for point in held.values():
                    self.assertLessEqual(math.dist(point,latest),squads.WAYPOINT_ARRIVAL)

                ping(latest,150)
                self.assertEqual(squads.handle(0xd7a,b'',200),[])
                ai.tick(201)
                ai.tick(209.5)
                self.assertEqual({uid:bots.actors[uid]['position'] for uid in allies},held)
                ai.tick(210)
                for uid in allies:
                    self.assertLess(math.dist(bots.actors[uid]['position'],game.player_position),
                                    math.dist(held[uid],game.player_position))

    def test_horn_recruits_only_allies_to_free_passenger_seats(self):
        for config,expected_seats in ((101,[2,3,4]),(102,[2])):
            with self.subTest(config=config):
                game,bots,squads,ai,population=setup()
                control=population.control
                control.bot_ai=ai
                control.vehicle_template=jeep_template()
                control.exit_visibility=ai.visibility
                control.spawn_vehicle(game.player_position,config)
                car=next(iter(control.vehicles.values()))
                allies=squads.members(game.actor_uid)[1:]
                for index,uid in enumerate(allies):
                    bots.actors[uid]['position']=(120000+index*25,120300,6505)
                enemy=allies[-1]+1
                bots.actors[enemy]['position']=(120000,120300,6505)
                for uid in range(enemy+1,enemy+4):
                    bots.actors[uid]['position']=(160000,160000,6505)

                control.handle(0x6541,struct.pack('>QI',car.vehicle_uid,1))
                self.assertTrue(game.seated)
                controls=struct.pack('>IBQB',1,0,car.vehicle_uid,1)
                control.handle(0x6572,controls)
                self.assertEqual(ai.driving.passengers,{})
                self.assertIsNone(ai.driving.pickup)
                horn=controls[:-1]+b'\x21'
                with patch('control_actions.time.monotonic',return_value=100):
                    self.assertEqual(control.handle(0x6572,horn),[(0x6573,horn)])
                control.active_vehicle_speed=1200
                self.assertFalse(any(mid==0x6542 for mid,_ in ai.tick(100)))
                self.assertEqual(ai.driving.passengers,{})
                control.active_vehicle_speed=0
                boards=[struct.unpack_from('>QII',body,16) for mid,body in ai.tick(100.25) if mid==0x6542]
                self.assertEqual(boards,list(zip(allies,expected_seats,[0]*len(expected_seats))))
                self.assertEqual(set(ai.driving.passengers),set(allies[:len(expected_seats)]))
                self.assertEqual(struct.unpack_from('>I',control.handle(0x6547,struct.pack('>I',2))[0][1],24)[0],1)
                self.assertEqual(game.seat,1)
                initial_position=car.vehicle_position
                movement=bytearray(61)
                struct.pack_into('>Q',movement,0,car.vehicle_uid)
                struct.pack_into('>3i',movement,13,130900,120000,6505)
                control.handle(0x6549,movement)
                ai.tick(100.5)
                for uid in ai.driving.passengers:
                    self.assertEqual(bots.actors[uid]['position'],car.vehicle_position)
                    bots.actors[uid].update(crouched=True,walking=True,motion_end=999)
                with patch('control_actions.time.monotonic',return_value=100.6):
                    exits=control.handle(0x6543,b'\0')
                self.assertEqual([mid for mid,_ in exits],[0x27,0x6544,0x25]*len(expected_seats)+[0x6544,0x656d])
                for index,uid in enumerate(allies[:len(expected_seats)]):
                    (_,reset),(_,leave),(_,stand)=exits[3*index:3*index+3]
                    point=struct.unpack_from('>3i',leave,28)
                    self.assertEqual(struct.unpack_from('>Q3iBBB',reset),(uid,*point,0,3,0x0e))
                    self.assertEqual(struct.unpack_from('>Q',leave,12)[0],uid)
                    self.assertEqual(struct.unpack_from('>QH3iB',stand),(uid,0,*point,MOTION_STAND))
                    self.assertFalse(bots.actors[uid].get('crouched'))
                    self.assertFalse(bots.actors[uid].get('walking'))
                    self.assertNotIn('motion_end',bots.actors[uid])
                    self.assertLess(math.dist(point,car.vehicle_position),360)
                    self.assertGreater(math.dist(point,initial_position),10000)
                    self.assertEqual(bots.actors[uid]['ground_wire_position'],point)
                    self.assertEqual(bots.actors[uid]['position'],point)
                self.assertEqual(struct.unpack_from('>Q',exits[-2][1],12)[0],game.actor_uid)
                with patch('control_actions.time.monotonic',return_value=100.8):
                    self.assertEqual(control.handle(0x6543,b'\0'),exits[-2:])
                self.assertEqual(ai.driving.passengers,{})
                self.assertIsNone(ai.driving.pickup)
                self.assertTrue(all('vehicle_config' not in bots.actors[uid] for uid in allies))

    def test_full_match_is_one_human_three_allies_and_fifteen_enemy_squads(self):
        game,bots,squads,_,_=setup(63)
        self.assertEqual(len(set(squads.teams.values())),16)
        self.assertEqual(squads.members(game.actor_uid),
                         (game.actor_uid,*range(bots.FIRST_UID,bots.FIRST_UID+3)))
        for team in set(squads.teams.values()):
            self.assertEqual(list(squads.teams.values()).count(team),4)
        with self.assertRaises(ValueError):BotSquads(game,roster(6))

    def test_damage_rejects_friends_but_preserves_enemy_and_zone_damage(self):
        game,bots,squads,ai,_=setup()
        ally=bots.FIRST_UID; enemy=ally+3
        self.assertEqual(bots.damage(ally,1000,killer=game.actor_uid,weapon=50001),[])
        self.assertEqual(ai.damage_player(ally,game.player_position),[])
        self.assertEqual(ai.damage_rival(enemy,enemy+1,10201),[])
        self.assertEqual(bots.vitals[ally].current,1000)
        bots.damage(enemy,100,killer=ally,weapon=10201)
        self.assertEqual(bots.vitals[enemy].current,900)
        bots.damage(ally,25)
        self.assertEqual(bots.vitals[ally].current,975)

    def test_friendly_collision_consumes_the_shot_without_hit_or_kill_feedback(self):
        game,bots,_,_,_=setup()
        combat=BotCombat(game,bots)
        ally=bots.FIRST_UID
        point=bots.actors[ally]['position']
        shot=Shot(100,game.player_position,point,10201,1)
        combat.shots.append(shot)
        self.assertEqual(combat.apply_hit(shot,ally,point,point,2,source='test'),[])
        self.assertFalse(combat.shots)
        self.assertEqual(bots.vitals[ally].current,1000)
        self.assertEqual(combat.last_event['reason'],'friendly_fire')

    def test_rival_selection_excludes_all_teammates(self):
        _,bots,_,ai,_=setup()
        enemy=bots.FIRST_UID+3
        point=bots.actors[enemy]['position']
        origin=(*point[:2],point[2]+150)
        for _ in range(5):
            rival=ai.find_rival(enemy,point,origin,100)
            self.assertFalse(bots.same_team(enemy,rival))
        for uid in range(bots.FIRST_UID,bots.FIRST_UID+3):bots.vitals[uid].current=0
        self.assertIsNone(ai.find_rival(enemy,point,origin,100))

    def test_allies_do_not_choose_the_human_and_follow_without_teleporting(self):
        game,bots,_,ai,_=setup()
        ally=bots.FIRST_UID
        for uid in range(ally+3,ally+7):bots.vitals[uid].current=0
        start=(125000,120000,6505)
        bots.actors[ally].update(position=start,origin=start)
        ai.tick(100)
        game.accept_self_position(game.player_position,100.5)
        packets=ai.tick(100.5)
        self.assertIsNone(ai.brains[ally].opponent)
        self.assertEqual(ai.brains[ally].phase,'follow_squad')
        moved=math.dist(start,bots.actors[ally]['position'])
        self.assertGreater(moved,0)
        self.assertLessEqual(moved,ai.RUN_SPEED*.5+1)
        self.assertTrue(any(mid==0x25 for mid,_ in packets))

    def test_allies_attack_visible_enemies_while_following_or_on_a_waypoint_order(self):
        for detailed in (True,False):
            for order in ('follow','move_to_ping','hold_at_ping'):
                with self.subTest(detailed=detailed,order=order):
                    game,bots,squads,ai,_=setup()
                    ally=bots.FIRST_UID
                    enemy=ally+3
                    ai.AIM_SECONDS=ai.AIM_ERROR_DEGREES=0
                    ai.WARMUP=5
                    start=(125000,120000,6505)
                    bots.actors[ally].update(position=start,landed_at=94)
                    bots.actors[enemy].update(position=(126500,120000,6505),landed_at=94)
                    ai.brain_for(ally,94)
                    for uid in range(enemy+1,enemy+4):
                        bots.actors[uid]['position']=(160000,160000,6505)
                    if not detailed:
                        bots.active.discard(ally)
                    if order!='follow':
                        mark=(125000,125000,6505) if order=='move_to_ping' else start
                        body=struct.pack('>3iB3iB3iB',*game.player_position,0,*mark,0,*mark,0)
                        squads.handle(0xd7a,body,100)

                    packets=[]
                    hits=[]
                    for now in (100,100.25,100.5):
                        packets.extend(ai.tick(now))
                        hits.extend(event for event in ai.events if event['action']=='bot_peer_hit'
                                    and event['shooter_uid']==ally)
                    self.assertTrue(any(hit['target_uid']==enemy for hit in hits))
                    self.assertEqual(bots.actors[ally]['position'],start)
                    if detailed:
                        self.assertTrue(any(mid==0x11d4 and body[-1]==0
                                            and struct.unpack_from('>Q',body)[0]==ally for mid,body in packets))

                    bots.actors[enemy]['position']=(160000,160000,6505)
                    ai.tick(101)
                    ai.tick(101.5)
                    expected_phase='follow_squad' if order=='follow' else 'follow_waypoint'
                    self.assertEqual(ai.brains[ally].phase,expected_phase)
                    self.assertEqual(bots.actors[ally]['position']==start,order=='hold_at_ping')

    def test_ally_fights_before_answering_the_vehicle_horn(self):
        for detailed in (True,False):
            with self.subTest(detailed=detailed):
                game,bots,squads,ai,population=setup()
                control=population.control
                control.bot_ai=ai
                control.vehicle_template=jeep_template()
                control.spawn_vehicle(game.player_position,101)
                car=next(iter(control.vehicles.values()))
                control.handle(0x6541,struct.pack('>QI',car.vehicle_uid,1))
                self.assertTrue(game.seated)
                ai.driving.summon_passengers(car,100)
                ai.AIM_SECONDS=ai.AIM_ERROR_DEGREES=0

                ally,enemy=bots.FIRST_UID,bots.FIRST_UID+3
                for uid in (*squads.members(game.actor_uid)[2:],*range(enemy+1,enemy+4)):
                    bots.vitals[uid].current=0
                start=(120000,120300,6505)
                bots.actors[ally].update(position=start,origin=start)
                bots.actors[enemy]['position']=(121500,120300,6505)
                if not detailed:
                    bots.active.discard(ally)
                    ai.offscreen_cursor=1

                hits=[]
                for now in (100,100.25,100.5):
                    ai.tick(now)
                    hits.extend(event for event in ai.events if event.get('shooter_uid')==ally)
                    self.assertNotIn(ally,ai.driving.passengers)
                self.assertTrue(any(hit['target_uid']==enemy for hit in hits))
                self.assertEqual(bots.actors[ally]['position'],start)

                bots.vitals[enemy].current=0
                bots.active.add(ally)
                ai.tick(101)
                self.assertIn(ally,ai.driving.passengers)

    def test_ally_keeps_a_visible_target_and_looks_past_hidden_enemies(self):
        _,bots,_,ai,_=setup()
        ally=bots.FIRST_UID
        first_enemy=ally+3
        positions=[(121000+index*400,121000,6505) for index in range(4)]
        for uid,position in enumerate(positions,first_enemy):
            bots.actors[uid]['position']=position
        point=bots.actors[ally]['position']
        brain=ai.brain_for(ally,100)
        visible_x={positions[-1][0]}
        with patch.object(ai,'sight_clear',side_effect=lambda _,target,**kwargs: target[0] in visible_x):
            self.assertTrue(ai.observe(brain,point,100,False,True)[2])
            self.assertEqual(brain.opponent,first_enemy+3)
            brain.phase='aim'
            visible_x.add(positions[0][0])
            ai.observe(brain,point,100.25,False,True)
            self.assertEqual(brain.opponent,first_enemy+3)
            self.assertEqual(brain.phase,'aim')
            visible_x.remove(positions[-1][0])
            ai.observe(brain,point,100.5,False,True)
            self.assertEqual(brain.opponent,first_enemy)
            self.assertEqual(brain.phase,'search')

    def test_only_fresh_observations_are_shared_and_friends_cannot_be_reported(self):
        game,bots,squads,_,_=setup()
        ally=bots.FIRST_UID; enemy=ally+3
        squads.report(ally,game.actor_uid,game.player_position,100)
        self.assertIsNone(squads.contact(ally+1,101))
        seen=bots.actors[enemy]['position']
        squads.report(ally,enemy,seen,100)
        bots.actors[enemy]['position']=(200000,200000,6505)
        self.assertEqual(squads.contact(ally+1,101),(100,enemy,seen))
        self.assertIsNone(squads.contact(ally+1,109))
        self.assertIsNone(squads.contact(enemy,101))
        squads.report(ally,enemy,seen,110)
        bots.vitals[enemy].current=0
        self.assertIsNone(squads.contact(ally,111))

    def test_squad_promotes_a_surviving_leader_and_human_allies_stay_grouped(self):
        game,bots,squads,_,_=setup()
        enemy=bots.FIRST_UID+3
        self.assertEqual(squads.leader(enemy+2),enemy)
        bots.vitals[enemy].current=0
        self.assertEqual(squads.leader(enemy+2),enemy+1)
        game.vitals.current=0
        self.assertEqual(squads.leader(bots.FIRST_UID+2),bots.FIRST_UID)

    def test_human_death_does_not_end_round_while_allies_survive(self):
        game,bots,_,_,_=setup()
        result=LocalRoundResult(game,bots)
        game.vitals.current=0
        self.assertFalse(result.tick())
        for uid in range(bots.FIRST_UID+3,bots.FIRST_UID+7):bots.vitals[uid].current=0
        self.assertTrue(result.tick())
        self.assertEqual((result.state,result.placement,result.size),('won',1,2))

    def test_loss_and_rank_count_teams_instead_of_individual_bots(self):
        game,bots,_,_,_=setup(63)
        result=LocalRoundResult(game,bots)
        game.vitals.current=0
        for uid in range(bots.FIRST_UID,bots.FIRST_UID+3):bots.vitals[uid].current=0
        self.assertTrue(result.tick())
        self.assertEqual((result.state,result.placement,result.size),('lost',16,16))

    def test_snapshot_includes_real_uid_names_health_and_positions_at_bounded_rate(self):
        game,bots,squads,_,_=setup()
        squads.player_name=b'Local\0'
        ally=bots.FIRST_UID
        bots.vitals[ally].current=765
        messages=squads.tick(100)
        self.assertEqual([mid for mid,_ in messages],[0xd70])
        self.assertEqual(squads.tick(100.1),[])
        self.assertTrue(squads.tick(100.5))
        body=messages[0][1]
        self.assertEqual(struct.unpack_from('>I',body)[0],4)
        offset=4
        for uid in squads.members(game.actor_uid):
            actor,length=struct.unpack_from('>QI',body,offset)
            self.assertEqual(actor,uid)
            offset+=12
            self.assertTrue(body[offset:offset+length].endswith(b'\0'))
            offset+=length
            self.assertEqual(struct.unpack_from('>3i',body,offset),squads.position(uid))
            health=struct.unpack_from('>I',body,offset+17)[0]
            self.assertEqual(health,765 if uid==ally else 1000)
            offset+=65
        self.assertEqual(struct.unpack_from('>Q',body,offset)[0],1)
        self.assertEqual(len(body),offset+8)

    def test_squads_drop_together_and_allies_wait_for_the_human_jump(self):
        game=OfflineGameplay(vehicle_config=4,aircraft_continue_route=True,
                             aircraft_route_end=(409400,204800,75000),aircraft_route_speed=5000)
        bots=roster(63);BotSquads(game,bots)
        population=WorldPopulation(ControlSession(game),Flat(),bots=bots)
        insertion=population.insertion
        game.route_origin=(200,204800,75000);game.route_started=100
        game.player_position=game.route_origin;game.seated=True
        insertion.start()
        for _ in range(20):insertion.plan()
        self.assertEqual(len(insertion.routes),60)
        self.assertNotIn(bots.FIRST_UID,insertion.routes)
        for first in range(bots.FIRST_UID+3,bots.FIRST_UID+63,4):
            drops=[insertion.routes[first+i] for i in range(4)]
            self.assertEqual(len({drop.jump_at for drop in drops}),1)
            self.assertTrue(all(math.dist(drop.landing,drops[0].landing)<1600 for drop in drops))
        game.seated=False;game.aircraft_exit_at=112
        game.player_position=(60200,204800,60000)
        insertion.plan_allies(112)
        self.assertEqual(len(insertion.routes),63)
        self.assertEqual(insertion.routes[bots.FIRST_UID].start,game.route_position_at(12))
        self.assertEqual(insertion.routes[bots.FIRST_UID].jump_at,112)

    def test_opening_retains_native_launch_without_spurious_airdrop_event(self):
        origin=(409400,45262,75000);end=(200,388621,75000)
        game=OfflineGameplay(vehicle_config=4,aircraft_continue_route=True,
                             aircraft_route_end=end,aircraft_route_speed=5000)
        game.vehicle_position=origin
        packets=game.board(now=100)
        self.assertNotIn(0x4a6,[mid for mid,_ in packets])
        self.assertFalse(game.board(now=101))
        game.actor_ready=True
        targets=[struct.unpack_from('>3i',body,8) for mid,body in game.tick(100.25) if mid==0x6563]
        self.assertTrue(targets)
        self.assertLess(math.dist(origin,targets[0]),5000)


if __name__=='__main__':unittest.main()
