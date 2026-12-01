"""Behavior transitions and the real session mailbox, using synthetic actors."""
import json
import math
import struct
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_bot_ai import setup
from control_actions import ControlSession
from offline_bots import MOTION_FLOAT, MOTION_STAND, MOTION_SWIM
from offline_control import ControlHub,validate_command
from offline_bot_navigation import LocalDetour, ZoneNavigation
from offline_collision import bounds_entry
from offline_visibility import StaticVisibility
from offline_vitals import Vitals
from ingame_bridge import IngameMailbox
from ingame_client import MailboxClient,bot_hint


class BotModeTests(unittest.TestCase):
    def test_circle_route_swims_when_there_is_no_dry_crossing(self):
        class River:
            width=22400
            bot_water_height=6500
            dry_crossing=False
            def height_at(self,x,y):return 5000 if 6400<=x<12800 and (not self.dry_crossing or y<12800) else 6500

        start=(4800,11200,6505)
        target=(17600,11200,6505)
        for dry_crossing in (False,True):
            terrain=River()
            terrain.dry_crossing=dry_crossing
            navigation=ZoneNavigation(terrain)
            navigation.prepare(target[:2])
            while navigation.frontier:navigation.advance()
            point=start
            route=[]
            for _ in range(10):
                point=navigation.waypoint(point,target)
                route.append(point)
                if point==target:break
            self.assertEqual(route[-1],target)
            self.assertEqual(any(6400<=x<12800 and z==6415 for x,_,z in route),not dry_crossing)

    def test_swim_movement_enters_floats_and_leaves_the_water(self):
        class Creek:
            bot_water_height=6500
            def height_at(self,x,y):return max(6100,6500-max(0,min(x-6000,7200-x)))

        game,bots,ai,uid=setup()
        ai.population.terrain=Creek()
        ai.visibility=StaticVisibility(ai.population.terrain,[])
        bots.actors[uid]['position']=(5980,10000,6505)
        ai.brain_for(uid,100)
        ai.previous_tick=100
        destination=(7350,10000,6505)
        transitions=[]
        floated=False
        for _ in range(40):
            ai.previous_tick+=.2
            packets=ai.walk_towards(uid,destination,.2,speed=ai.RUN_SPEED,arrival=10)
            for mid,body in packets:
                if mid==0x25 and body[35]:
                    transitions.append(body[35])
                    if body[35]==MOTION_SWIM:
                        self.assertEqual(struct.unpack_from('>H',body,8)[0],ai.SWIM_SPEED)
            if transitions==[MOTION_SWIM] and not floated:
                _,body=ai.stop_walking(uid)[0]
                self.assertEqual(body[22],MOTION_FLOAT)
                floated=True
        self.assertEqual(transitions,[MOTION_SWIM,MOTION_SWIM,MOTION_STAND])
        self.assertEqual(bots.actors[uid]['position'],destination)
        blocked=StaticVisibility(Creek(),[(6500,10000,6500,150)])
        self.assertIsNone(blocked.travel((6200,10000,6415),(6800,10000,6415)))

    def test_full_roster_migrates_and_keeps_nearby_motion_buffered(self):
        from test_bot_squads import setup as squad_setup
        game,bots,_,ai,_=squad_setup(63)
        bots.keep_loaded=True
        near=bots.FIRST_UID+3
        far=near+9
        for uid,actor in bots.actors.items():
            x=120000 if uid==near else 185000
            actor['position']=actor['origin']=(x,121000,6505)
        zone=SimpleNamespace(x=240000,y=121000,radius=40000)
        bots.zones=SimpleNamespace(migration_target=lambda now:zone)
        ai.tick(100)
        previous_end=None
        for now in (100.05,100.13,100.20,100.37,100.45,100.64,100.7,100.79,100.86,101.01):
            packets=ai.tick(now)
            body=next(body for mid,body in packets if mid==0x25 and struct.unpack_from('>Q',body)[0]==near)
            first=struct.unpack_from('>I',body,24)[0]
            end=struct.unpack_from('>I',body,37)[0]
            if previous_end is not None:
                self.assertEqual(first,previous_end)
            previous_end=end
            self.assertGreater(end,ai.motion_tick(now))
        self.assertGreater(bots.actors[near]['position'][0],120600)
        self.assertGreater(bots.actors[far]['position'][0],185600)
        self.assertEqual(ai.detailed,{near})

    def test_remote_circle_updates_are_split_and_reach_every_bot(self):
        from test_bot_squads import setup as squad_setup
        game,bots,squads,ai,_=squad_setup(63)
        bots.keep_loaded=True
        ai.mode='patrol'
        ai.detailed=set()
        ai.REMOTE_ZONE_SLICE_SECONDS=1
        zone=SimpleNamespace(x=240000,y=121000,radius=40000)
        bots.zones=SimpleNamespace(migration_target=lambda _:zone)
        for actor in bots.actors.values():
            actor['position']=(120000,121000,6505)
        ai.offscreen_zone(100)
        self.assertEqual(sum('remote_zone_at' in actor for actor in bots.actors.values()),ai.REMOTE_ZONE_BATCH)
        for tick in range(1,14):
            ai.offscreen_zone(100+tick*.06)
        self.assertTrue(all(actor['position'][0]>120300 for actor in bots.actors.values()))

    def test_distant_motion_limits_bursts_without_skipping_actors(self):
        from test_bot_squads import setup as squad_setup
        game,bots,_,ai,_=squad_setup(63)
        bots.keep_loaded=True
        ai.detailed=set()
        actors=tuple(bots.active_actors())
        for uid,actor in actors:
            actor.update(position=(180500,120000,6505),ground_wire_position=(180000,120000,6505),
                         distant_motion_at=100)
        sent=[]
        for step in range(math.ceil(len(actors)/ai.DISTANT_MOTION_BATCH)):
            ai.previous_tick=100+step*.05
            batch=ai.sync_distant_motion(actors,ai.previous_tick)
            self.assertLessEqual(len(batch),ai.DISTANT_MOTION_BATCH)
            sent.extend(struct.unpack_from('>Q',body)[0] for _,body in batch)
        self.assertCountEqual(sent,[uid for uid,_ in actors])

    def test_shared_circle_route_goes_around_a_water_barrier(self):
        # A direct path to the circle crosses water; the north end is dry.
        class Barrier:
            width=32000
            def height_at(self,x,y):
                return 5000 if 12800<=x<19200 and y<22400 else 6500

        navigation=ZoneNavigation(Barrier())
        start=(8000,11200,6505)
        target=(27200,11200,6505)
        navigation.prepare(target[:2])
        for _ in range(100):
            navigation.advance()
            if not navigation.frontier:break
        point=start
        route=[]
        while point!=target:
            point=navigation.waypoint(point,target)
            self.assertNotIn(point,route)
            route.append(point)
        self.assertTrue(any(y>=22400 for _,y,_ in route))
        self.assertTrue(all(Barrier().height_at(x,y)==6500 for x,y,_ in route))
        _,_,ai,uid=setup()
        ai.zone_navigation=navigation
        brain=ai.brain_for(uid,100)
        self.assertEqual(ai.zone_run_waypoint(brain,start,target,100),route[0])
        brain.route=[route[0]]
        self.assertEqual(ai.zone_run_waypoint(brain,start,target,107),route[0])
        brain.route.clear()
        alternative=ai.zone_run_waypoint(brain,start,target,107)
        self.assertNotEqual(alternative,route[0])
        self.assertNotEqual(alternative,target)
        self.assertEqual(ai.events[-1]['action'],'bot_zone_reroute')

    def test_circle_detour_resumes_search_and_navigates_around_a_long_wall(self):
        def walk(start,end):
            for i in range(9):
                x,y=(a+(b-a)*i/8 for a,b in zip(start[:2],end[:2]))
                if 10700<=x<11000 and abs(y-10000)<1550:
                    return None
            return end

        visibility=SimpleNamespace(walk=walk)
        start=(10000,10000,6505)
        target=(15000,10000,6505)
        search=LocalDetour(start,target)
        self.assertIsNone(search.advance(visibility))
        for _ in range(500):
            route=search.advance(visibility)
            if route is not None:break
        self.assertTrue(route)
        self.assertGreater(route[-1][0],11000)
        self.assertTrue(any(abs(y-10000)>=1550 for _,y,_ in route))
        self.assertTrue(all(walk(a,b) for a,b in zip([start]+route,route)))

    def test_following_reuses_its_detour_when_the_leader_moves(self):
        _,bots,ai,uid=setup()
        start=(10000,10000,6505)
        goal=(15000,10000,6505)
        walls=(((10700,8500,6400),(10900,11500,6700)),
               ((9000,8400,6400),(10900,8500,6700)),
               ((9000,11500,6400),(10900,11600,6700)))

        def walk(a,b):
            b=tuple(map(round,b))
            if any(bounds_entry(a,b,lower,upper) is not None for lower,upper in walls):
                return None
            return b

        actor=bots.actors[uid]
        actor['position']=start
        brain=ai.brain_for(uid,100)
        brain.phase='follow_squad'
        ai.visibility=SimpleNamespace(walk=walk)
        leader_moved=False
        positions=[start]
        for tick in range(420):
            ai.previous_tick=now=100+tick*.1
            ai.advance_navigation(now)
            if brain.route and not leader_moved:
                goal=(goal[0],goal[1]+750,goal[2])
                leader_moved=True
            ai.walk_towards(uid,goal,.1,speed=ai.RUN_SPEED)
            positions.append(actor['position'])
            if math.dist(actor['position'],goal)<ai.ARRIVAL_DISTANCE:break
        self.assertTrue(leader_moved)
        self.assertLess(min(x for x,_,_ in positions),9000)
        self.assertLess(math.dist(actor['position'],goal),ai.ARRIVAL_DISTANCE)
        self.assertTrue(all(walk(a,b) is not None for a,b in zip(positions,positions[1:])))

    def test_remote_circle_movement_checks_dry_obstacles(self):
        from test_bot_squads import setup as squad_setup
        _,bots,_,ai,_=squad_setup(63)
        bots.keep_loaded=True
        ai.detailed=set()
        ai.mode='patrol'
        start=(10000,10000,6505)
        goal=(15000,10000,6505)
        for actor in bots.actors.values():actor['position']=goal
        actor=bots.actors[bots.FIRST_UID]
        actor['position']=start
        wall=((10700,8450,6400),(11000,11550,6700))

        def walk(a,b):
            b=tuple(map(round,b))
            return None if bounds_entry(a,b,*wall) is not None else b

        ai.visibility=SimpleNamespace(walk=walk)
        zone=SimpleNamespace(x=goal[0],y=goal[1],radius=300)
        bots.zones=SimpleNamespace(migration_target=lambda _:zone)
        for tick in range(420):
            ai.previous_tick=now=100+tick*.1
            ai.advance_navigation(now)
            before=actor['position']
            ai.offscreen_zone(now)
            self.assertIsNotNone(walk(before,actor['position']))
            if ai.inside_safe_zone(actor['position'],zone):break
        self.assertTrue(ai.inside_safe_zone(actor['position'],zone))

    def test_distant_squad_follower_can_request_a_detour_on_its_next_turn(self):
        _,bots,ai,uid=setup()
        ai.detailed=set()
        ai.visibility=SimpleNamespace(walk=lambda start,end:None)
        point=bots.actors[uid]['position']
        goal=(point[0]+3000,*point[1:])
        ai.brain_for(uid,100)
        ai.walk_towards(uid,goal,.5,now=100)
        self.assertFalse(ai.navigation_jobs)
        ai.walk_towards(uid,goal,.5,now=103.5)
        self.assertIn(uid,ai.navigation_jobs)

    def test_active_combat_bot_runs_toward_next_circle(self):
        game,bots,ai,uid=setup()
        actor=bots.actors[uid]
        x,y,z=actor['position']
        game.accept_self_position((x,y+ai.DETECT_DISTANCE+1000,z),100)
        zone=SimpleNamespace(x=x+4000,y=y,radius=3500)
        bots.zones=SimpleNamespace(migration_target=lambda *_:zone)
        ai.tick(100)
        game.accept_self_position(game.player_position,100.2)
        replies=ai.tick(100.2)
        self.assertEqual(ai.brains[uid].phase,'zone_run')
        self.assertGreater(actor['position'][0],x)
        self.assertEqual(actor['position'][1],y)
        movement=next(body for message,body in replies if message==0x25)
        self.assertEqual(struct.unpack_from('>H',movement,8)[0],ai.RUN_SPEED)
        self.assertNotIn(0x11d4,[message for message,_ in replies])

    def test_safe_bots_hold_separate_positions_until_the_circle_moves(self):
        game,bots,ai,uid=setup()
        actor=bots.actors[uid]
        x,y,z=actor['position']
        zone=SimpleNamespace(x=x+12000,y=y,radius=14000)
        bots.zones=SimpleNamespace(migration_target=lambda _:zone)
        inside=(zone.x-8000,y,z)
        self.assertIsNone(ai.zone_goal(inside,zone))
        game.accept_self_position((x,y+50000,z),100)
        for step in range(40):
            now=100+step*.25
            game.accept_self_position(game.player_position,now)
            ai.tick(now)
        near=actor['position']
        self.assertEqual(ai.brains[uid].phase,'zone_hold')
        self.assertFalse(actor.get('walking'))
        self.assertGreater(zone.x-near[0],9000)

        bots.streamed=True
        actor['position']=(zone.x+12000,y,z)
        for step in range(40):
            ai.offscreen_zone(110+step*.5)
        far=actor['position']
        self.assertGreater(far[0]-zone.x,9000)
        self.assertFalse(actor.get('zone_running'))
        self.assertGreater(math.dist(near,far),18000)
        self.assertEqual(ai.offscreen_zone(131),[])
        self.assertEqual(actor['position'],far)

        zone.x-=8000
        zone.radius=4000
        ai.offscreen_zone(132)
        self.assertLess(actor['position'][0],far[0])
        self.assertTrue(actor['zone_running'])

    def test_remote_enemy_searches_the_players_area_before_it_can_see_them(self):
        game,bots,ai,uid=setup()
        bots.streamed=bots.keep_loaded=True
        bots.active.add(uid)
        actor=bots.actors[uid]
        start=actor['position']
        player=(start[0]-40000,start[1],start[2])
        zone=SimpleNamespace(x=start[0]-20000,y=start[1],radius=50000)
        bots.zones=SimpleNamespace(migration_target=lambda _:zone)

        game.accept_self_position(player,100)
        packets=ai.tick(100)
        self.assertNotIn(uid,ai.detailed)
        self.assertEqual(ai.brains[uid].phase,'hunt_player')
        self.assertIsNone(ai.brains[uid].opponent)
        self.assertLess(math.dist(actor['position'],player),math.dist(start,player))
        self.assertNotIn(0x11d4,[mid for mid,_ in packets])
        near=(start[0]-ai.DETECT_DISTANCE+10,start[1],start[2])
        game.accept_self_position(near,101)
        ai.tick(101)
        self.assertIn(uid,ai.detailed)
        self.assertEqual(ai.brains[uid].opponent,game.actor_uid)

    def test_enemy_searches_while_player_is_obscured_and_ignores_teammates(self):
        from test_bot_squads import setup as squad_setup
        game,bots,squads,ai,_=squad_setup()
        ally=bots.FIRST_UID
        enemy=ally+3
        start=(127000,121000,6505)
        bots.actors[enemy]['position']=start
        bots.actors[ally]['position']=(120000,120800,6505)
        for uid in range(enemy+1,enemy+4):
            bots.actors[uid]['position']=(160000,160000,6505)
        bots.zones=SimpleNamespace(migration_target=lambda _:
                                   SimpleNamespace(x=120000,y=120000,radius=38000))
        with patch.object(ai.visibility,'sight_clear',return_value=False):
            ai.tick(100)
            packets=ai.tick(100.5)
        self.assertEqual(ai.brains[enemy].phase,'hunt_player')
        self.assertIsNone(ai.brains[enemy].target)
        self.assertLess(math.dist(bots.actors[enemy]['position'],game.player_position),
                        math.dist(start,game.player_position))
        self.assertEqual(bots.actors[ally]['position'],(120000,120800,6505))
        self.assertNotIn(0x11d4,[mid for mid,_ in packets])

    def test_outside_enemy_keeps_running_until_inside_on_both_simulation_paths(self):
        from test_bot_squads import setup as squad_setup
        for detailed in (True,False):
            with self.subTest(detailed=detailed):
                game,bots,_,ai,_=squad_setup()
                shooter=bots.FIRST_UID+3
                rival=bots.FIRST_UID
                start=(120000,121000,6505)
                game.seated=True
                for uid,actor in bots.actors.items():
                    actor['position']=(start if uid==shooter else
                                       (140000+(uid-shooter)*7000,121000,6505))
                if not detailed:
                    bots.active.clear()
                bots.zones=SimpleNamespace(migration_target=lambda *_:
                                           SimpleNamespace(x=180000,y=121000,radius=4000))
                ai.AIM_SECONDS=ai.AIM_ERROR_DEGREES=0
                ai.tick(100)
                ai.tick(100.25)
                actor=bots.actors[shooter]
                before=actor['position']
                self.assertGreater(before[0],start[0])
                # Revisit the hidden shooter first for each simulated perception sample.
                bots.actors[rival]['position']=(before[0]+600,before[1],before[2])
                ai.offscreen_cursor=list(bots.actors).index(shooter)
                ai.tick(100.5)
                ai.offscreen_cursor=list(bots.actors).index(shooter)
                ai.tick(100.75)
                self.assertTrue(actor['zone_running'])
                self.assertGreater(actor['position'][0],before[0])
                self.assertIsNone(ai.brains[shooter].opponent)
                self.assertFalse(any(uid==shooter for _,uid,_ in ai.shots))
                x,y,_=actor['position']
                bots.zones=SimpleNamespace(migration_target=lambda *_:
                                           SimpleNamespace(x=x,y=y,radius=4000))
                for now in (101,101.25):
                    ai.offscreen_cursor=list(bots.actors).index(shooter)
                    ai.tick(now)
                self.assertEqual(ai.brains[shooter].opponent,rival)
                self.assertFalse(actor.get('zone_running'))
                self.assertTrue(any(uid==shooter for _,uid,_ in ai.shots))

    def test_active_bot_prioritizes_the_circle_over_an_empty_gun_and_stale_player_position(self):
        game,bots,ai,uid=setup()
        actor=bots.actors[uid]
        x,y,_=actor['position']
        bots.zones=SimpleNamespace(migration_target=lambda *_:SimpleNamespace(x=x+2000,y=y,radius=1000))
        ai.brain_for(uid,100).magazine=0
        ai.tick(100)
        game.seated=True
        replies=ai.tick(100.25)
        self.assertTrue(actor['zone_running'])
        self.assertGreater(actor['position'][0],x)
        self.assertIn(0x25,[mid for mid,_ in replies])

    def test_streamed_bot_runs_to_a_visible_target_and_sweeps_last_observation(self):
        game,bots,ai,uid=setup()
        bots.streamed=True
        bots.active.add(uid)
        actor=bots.actors[uid]
        actor['position']=(game.player_position[0]+ai.FIRE_DISTANCE+500,271700,6505)
        ai.tick(100)
        game.accept_self_position(game.player_position,100.1)
        packets=ai.tick(100.1)
        movement=next(body for message,body in packets if message==0x25)
        self.assertEqual(struct.unpack_from('>H',movement,8)[0],ai.RUN_SPEED)

        brain=ai.brains[uid]
        last=actor['position']
        brain.last_known=last
        hidden=(game.player_position[0],game.player_position[1]+3000,game.player_position[2])
        visited=set()
        with patch.object(ai.visibility,'sight_clear',return_value=False):
            for frame in range(1,121):
                now=100.2+frame*.1
                game.accept_self_position(hidden,now)
                self.assertNotIn(0x11d4,[message for message,_ in ai.tick(now)])
                if brain.last_known is None:
                    break
                self.assertEqual(brain.last_known,last)
                visited.add(brain.search_step)
        self.assertEqual(visited,set(range(len(ai.SEARCH_ANGLES))))
        self.assertIsNone(brain.last_known)
        self.assertIn(brain.phase,('patrol','patrol_run'))

    def test_patrol_switches_between_walking_and_running_without_position_gaps(self):
        game,bots,ai,uid=setup()
        ai.set_mode('patrol')
        ai.tick(100)
        actor=bots.actors[uid]
        positions=[]
        speeds=set()
        last_tick=None
        for frame in range(1,401):
            now=100+frame*.05
            game.accept_self_position(game.player_position,now)
            movement=[body for message,body in ai.tick(now) if message==0x25]
            self.assertEqual(len(movement),1)
            speed=struct.unpack_from('>H',movement[0],8)[0]
            self.assertEqual(movement[0][41],0x21 if speed==ai.RUN_SPEED else 1)
            start_tick,end_tick=(struct.unpack_from('>I',movement[0],offset)[0] for offset in (24,37))
            self.assertGreater(end_tick,start_tick)
            if last_tick is not None:self.assertEqual(last_tick,start_tick)
            last_tick=end_tick
            speeds.add(speed)
            positions.append(actor['position'])
        self.assertEqual(len(set(positions)),len(positions))
        self.assertNotEqual(ai.brains[uid].patrol_waypoint,0)
        self.assertEqual(speeds,{ai.WALK_SPEED,ai.RUN_SPEED})

    def test_fire_stop_is_delayed_once_and_pausing_cancels_fire_without_refilling(self):
        g,bots,ai,uid=setup()
        ai.tick(100)
        g.accept_self_position(g.player_position,100.8)
        shot=ai.tick(100.8)
        self.assertEqual([b[-1] for m,b in shot if m==0x11d4],[0])
        self.assertNotIn(0x11d4,[m for m,b in ai.tick(100.85)])
        self.assertEqual([b[-1] for m,b in ai.tick(100.93) if m==0x11d4],[1])
        self.assertNotIn(0x11d4,[m for m,b in ai.tick(100.99)])
        ai.brains[uid].firing=(bots.actors[uid]['position'],g.player_position)
        before=(ai.brains[uid].magazine,ai.brains[uid].reserve)
        self.assertEqual([b[-1] for m,b in ai.set_mode('target')],[1])
        g.accept_self_position(g.player_position,101)
        point=bots.actors[uid]['position']
        self.assertEqual(ai.tick(101),[])
        self.assertEqual(bots.actors[uid]['position'],point)
        self.assertEqual((ai.brains[uid].magazine,ai.brains[uid].reserve),before)
        ai.set_mode('patrol')
        g.accept_self_position(g.player_position,101.5)
        packets=ai.tick(101.5)
        self.assertIn(0x25,[m for m,b in packets])
        self.assertNotIn(0x11d4,[m for m,b in packets])

    def test_stationary_facing_matches_the_locked_shot_direction(self):
        game,bots,ai,uid=setup()
        actor=bots.actors[uid]
        x,y,z=actor['position']
        actor.update(heading=-math.pi/2,walking=True)
        game.accept_self_position((x,y+500,z),100)
        aim=ai.tick(100)
        game.accept_self_position((x,y+500,z),100.8)
        shot=ai.tick(100.8)
        for packets in (aim,shot):
            facing=next(body for message,body in packets if message==0x30)
            actor_uid,azimuth,elevation=struct.unpack('>QHH',facing)
            self.assertEqual(actor_uid,uid)
            self.assertAlmostEqual((2*azimuth/65535-1)*math.pi,math.pi/2,places=4)
            self.assertAlmostEqual(2*elevation/65535-1,-60/math.hypot(500,60),places=4)
        self.assertEqual(actor['position'],(x,y,z))
        self.assertLess([mid for mid,_ in shot].index(0x30),[mid for mid,_ in shot].index(0x11d4))

    def test_switching_to_combat_requires_new_reaction_and_dead_bot_stays_dead(self):
        g,bots,ai,uid=setup()
        ai.set_mode('target');ai.tick(100)
        ai.set_mode('combat')
        g.accept_self_position(g.player_position,101)
        self.assertEqual([mid for mid,_ in ai.tick(101)],[0x30])
        g.accept_self_position(g.player_position,101.8)
        self.assertIn(0x11d4,[m for m,b in ai.tick(101.8)])
        bots.vitals[uid].current=0
        self.assertEqual([b[-1] for m,b in ai.tick(101.81) if m==0x11d4],[1])
        ai.set_mode('patrol');ai.set_mode('combat')
        g.accept_self_position(g.player_position,105)
        self.assertEqual(ai.tick(105),[])
        self.assertEqual(bots.vitals[uid].current,0)

    def test_reload_finishes_while_target_stale_and_never_refills_twice(self):
        g,bots,ai,uid=setup();ai.tick(100)
        brain=ai.brains[uid];brain.magazine=0;brain.reserve=7
        ai.tick(100.1)
        ai.tick(102)  # stale; used to lose the reload deadline
        self.assertEqual((brain.magazine,brain.reserve),(0,7))
        self.assertIn(0x547,[m for m,b in ai.tick(103.1)])
        self.assertEqual((brain.magazine,brain.reserve),(7,0))
        ai.tick(110)
        self.assertEqual((brain.magazine,brain.reserve),(7,0))

    def test_streamed_bot_crouches_for_reload_and_stands_afterward(self):
        game,bots,ai,uid=setup()
        bots.streamed=True
        bots.active.add(uid)
        ai.tick(100)
        ai.brains[uid].magazine=0
        game.accept_self_position(game.player_position,100.1)
        start=ai.tick(100.1)
        self.assertEqual([body[22] for mid,body in start if mid==0x25],[2])
        game.accept_self_position(game.player_position,101)
        self.assertEqual(ai.tick(101),[])
        game.accept_self_position(game.player_position,103.2)
        end=ai.tick(103.2)
        self.assertEqual([body[22] for mid,body in end if mid==0x25],[1])
        self.assertFalse(bots.actors[uid]['crouched'])

    def test_lost_target_search_uses_last_observation_and_expires(self):
        g,bots,ai,uid=setup();ai.tick(100)
        known=ai.brains[uid].last_known
        with patch.object(ai.visibility,'sight_clear',return_value=False),patch.object(ai,'walk_towards',return_value=[]) as walk:
            g.accept_self_position((300000,270000,6505),101)
            ai.tick(101)
            self.assertEqual(walk.call_args.args[1],known)
            expired=100+ai.MEMORY_SECONDS+.1
            g.accept_self_position((300000,270000,6505),expired)
            ai.tick(expired)
            self.assertIsNone(ai.brains[uid].last_known)
            self.assertNotEqual(walk.call_args.args[1],known)

    def test_recent_nearby_gunfire_provides_a_fixed_investigation_target(self):
        for distance, age in ((2800,.4),(7000,.4),(2800,3)):
            game,bots,ai,uid=setup()
            x,y,z=bots.actors[uid]['position']
            gunshot=(x+distance,y,z+90)
            with patch.object(ai.visibility,'sight_clear',return_value=False):
                ai.tick(100)
                ai.hear_shot(gunshot,100)
                game.accept_self_position((x,y+4000,z),100+age)
                packets=ai.tick(100+age)
            brain=ai.brains[uid]
            self.assertNotIn(0x11d4,[mid for mid,_ in packets])
            if distance==2800 and age<1:
                self.assertEqual((brain.phase,brain.last_known),('investigate',gunshot))
                self.assertGreater(bots.actors[uid]['position'][0],x)
                self.assertEqual(bots.actors[uid]['position'][1],y)
            else:
                self.assertIsNone(brain.last_known)

    def test_enemy_ignores_gunfire_outside_and_prioritizes_player_gunfire_inside(self):
        from test_bot_squads import setup as squad_setup
        game,bots,squads,ai,_=squad_setup()
        uid=bots.FIRST_UID+3
        ally=uid+1
        enemy=bots.FIRST_UID
        point=bots.actors[uid]['position']
        noise=(point[0],point[1]+2400,point[2]+150)
        bots.zones=SimpleNamespace(migration_target=lambda *_:
                                   SimpleNamespace(x=point[0]+10000,y=point[1],radius=4000))
        game.seated=True
        with patch.object(ai.visibility,'sight_clear',return_value=False):
            ai.tick(100)
            ai.hear_shot(noise,100.05,shooter=enemy)
            ai.hear_shot(point,100.1,shooter=ally)
            ai.hear_shot(point,100.15,shooter=uid)
            ai.tick(100.25)
            self.assertGreater(bots.actors[uid]['position'][0],point[0])
            self.assertTrue(bots.actors[uid].get('zone_running'))
            self.assertIsNone(ai.brains[uid].last_known)
            x,y,_=bots.actors[uid]['position']
            bots.zones=SimpleNamespace(migration_target=lambda *_:
                                       SimpleNamespace(x=x,y=y,radius=5000))
            ai.hear_shot(noise,100.3)
            ai.hear_shot((x+2500,y,point[2]+150),100.35,shooter=enemy)
            ai.tick(100.5)
        self.assertEqual(ai.brains[uid].last_known,noise)
        self.assertEqual(ai.brains[uid].phase,'investigate')
        self.assertFalse(bots.actors[uid].get('zone_running'))

    def test_aim_noise_is_bounded_and_does_not_adjust_during_reaction(self):
        g,bots,ai,uid=setup();ai.AIM_ERROR_DEGREES=1.2
        origin=(0,0,150);target=(6000,0,90)
        samples=[ai.aim_at(origin,target) for _ in range(40)]
        self.assertTrue(any(p[1]<0 for p in samples) and any(p[1]>0 for p in samples))
        for p in samples:self.assertLessEqual(abs(math.degrees(math.atan2(p[1],p[0]))),1.2)
        ai.tick(100);locked=ai.brains[uid].target
        g.accept_self_position((325800,271800,6505),100.4);ai.tick(100.4)
        self.assertEqual(ai.brains[uid].target,locked)

    def test_native_menu_round_trip_and_status_use_same_bot_state(self):
        g,bots,ai,uid=setup();ai.tick(100)
        control=ControlSession(g);control.peer_positions=bots.actors;control.bot_ai=ai
        with tempfile.TemporaryDirectory() as folder:
            mailbox=IngameMailbox(folder);hub=ControlHub()
            hub.update(**control.snapshot());mailbox.publish(hub.snapshot())
            client=MailboxClient(mailbox.directory)
            for mode in (0,1,2):
                client.send(dict(action='bots',mode=mode));mailbox.poll(hub)
                cmd=hub.take();self.assertEqual(cmd['mode'],mode)
                replies,message=control.execute(cmd);hub.finish(cmd['id'],'sent',message)
                hub.update(**control.snapshot());mailbox.publish(hub.snapshot());state=client.state()
                self.assertEqual(state['bot_mode'],ai.MODES[mode])
                self.assertIn('AI-1',bot_hint(state))
                self.assertIn(f'HP {bots.vitals[uid].current}',bot_hint(state))
            self.assertEqual(json.loads(state['peers'])[0]['hp'],bots.vitals[uid].current)
        for command in ({'action':'bots','mode':3},{'action':'bots','mode':True},{'action':'bots','mode':1,'count':100}):
            with self.assertRaises(ValueError):validate_command(command)
        with self.assertRaises(ValueError):ControlSession(g).execute(dict(action='bots',mode=1))

    def test_mailbox_changes_damage_and_aim_without_recreating_bots(self):
        game,bots,ai,uid=setup()
        control=ControlSession(game,clock_enabled=True)
        control.bot_ai=ai
        rival=uid+1
        bots.actors[rival]=dict(bots.actors[uid])
        bots.vitals[rival]=Vitals()
        with tempfile.TemporaryDirectory() as folder:
            mailbox=IngameMailbox(folder)
            hub=ControlHub()
            client=MailboxClient(mailbox.directory)
            hub.update(**control.snapshot())
            mailbox.publish(hub.snapshot())
            self.assertNotIn('bot_zone_pursuit',client.state())
            self.assertEqual(client.state()['bot_rival_damage'],'90')
            for action in (dict(action='bot_settings',damage=0,rival_damage=0,accuracy=100),
                           dict(action='bot_settings',damage=200,rival_damage=200,accuracy=100),
                           dict(action='bot_settings',damage=40,accuracy=100),dict(action='time',hour=0)):
                seq=client.send(action)
                mailbox.poll(hub)
                command=hub.take()
                self.assertEqual({key:command[key] for key in action},action)
                replies,message=control.execute(command)
                if action['action']=='time':self.assertEqual((replies[0][0],replies[0][1][:4]),(0x4816,bytes(4)))
                hub.finish(command['id'],'sent',message)
                hub.update(**control.snapshot())
                mailbox.publish(hub.snapshot())
                state=client.state()
                self.assertEqual(state['seq'],str(seq))
                if action.get('rival_damage')==0:
                    impact=(*game.player_position[:2],game.player_position[2]+90)
                    self.assertEqual(ai.damage_player(uid,impact),[])
                    self.assertEqual(ai.damage_rival(uid,rival,10201),[])
                    self.assertEqual((game.vitals.current,bots.vitals[rival].current),(1000,1000))
            self.assertEqual((state['bot_damage'],state['bot_accuracy'],state['hour'],state['clock_synced']),('40','100','0','1'))
            self.assertEqual(state['bot_rival_damage'],'200')
            ai.damage_rival(uid,rival,10201)
            self.assertEqual(bots.vitals[rival].current,800)
            # After the one-shot match clock is synced, changing hour queues it for the next match instead of sending a dead duplicate 0x4816.
            seq2=client.send(dict(action='time',hour=21))
            mailbox.poll(hub)
            cmd2=hub.take()
            replies2,message2=control.execute(cmd2)
            self.assertEqual(replies2,[])
            self.assertIn('下一局',message2)
            hub.finish(cmd2['id'],'sent',message2)
            hub.update(**control.snapshot())
            mailbox.publish(hub.snapshot())
            self.assertEqual((client.state()['seq'],client.state()['hour']),(str(seq2),'21'))
        game.inventory=None
        ai.damage_player(uid,(*game.player_position[:2],game.player_position[2]+90))
        self.assertEqual(game.vitals.current,960)
        ai.AIM_ERROR_DEGREES=1.2
        with patch.object(ai.rng,'uniform',return_value=0) as choose:
            ai.aim_at((100,100,100),(200,100,100))
        choose.assert_called_once_with(-.3,.3)
        for command in (dict(action='bot_settings',damage=-1,accuracy=100),
                        dict(action='bot_settings',damage=1001,accuracy=50),
                        dict(action='bot_settings',damage=40,rival_damage=1001,accuracy=50),
                        dict(action='bot_settings',damage=40,rival_damage=-1,accuracy=50),
                        dict(action='bot_settings',damage=40,accuracy=101),
                        dict(action='bot_settings',damage=40,accuracy=50,zone_pursuit=2),dict(action='time',hour=24)):
            with self.assertRaises(ValueError):validate_command(command)

    def test_pre_match_time_and_bot_settings_work_while_connected_in_lobby(self):
        game,bots,ai,_=setup()
        game.actor_ready=False
        control=ControlSession(game,clock_enabled=True,initial_hour=12)
        control.bot_ai=ai
        with tempfile.TemporaryDirectory() as folder:
            mailbox=IngameMailbox(folder)
            hub=ControlHub()
            client=MailboxClient(mailbox.directory)
            snap=control.snapshot()
            snap['connected']=True
            snap['ready']=False
            hub.update(**snap)
            mailbox.publish(hub.snapshot())
            state=client.state()
            self.assertEqual((state['connected'],state['ready'],state['hour'],state['clock_synced']),('1','0','12','0'))
            with self.assertRaises(RuntimeError):
                client.send(dict(action='weather',weather_id=2,transition=15))
            seq=client.send(dict(action='time',hour=22))
            mailbox.poll(hub)
            cmd=hub.take()
            replies,message=control.execute(cmd)
            self.assertEqual(replies,[])
            self.assertIn('开局时间',message)
            hub.finish(cmd['id'],'sent',message)
            snap=control.snapshot(); snap['connected']=True; snap['ready']=False
            hub.update(**snap); mailbox.publish(hub.snapshot())
            state=client.state()
            self.assertEqual((state['seq'],state['hour'],state['clock_synced']),(str(seq),'22','0'))


if __name__=='__main__':unittest.main()
