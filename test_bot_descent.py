import math
import struct
import unittest
from unittest.mock import patch

from control_actions import ControlSession
from offline_bot_ai import BotAI
from offline_bot_descent import BotInsertion, Descent
from offline_bot_parcels import BotParcels
from offline_bots import BotRoster, POSITION_MARKER
from offline_gameplay import OfflineGameplay
from offline_population import WorldPopulation
from offline_visibility import StaticVisibility


class Flat:
    def height_at(self, x, y):
        return 6500


def roster(count):
    profile = struct.pack('>IIQI', 3, 1, 1, 12) + b'OfflineBot1\0' + POSITION_MARKER
    return BotRoster(profile, count)


class BotDescentTests(unittest.TestCase):
    def test_staged_interest_keeps_distant_bots_simulated_and_loads_them_one_at_a_time(self):
        game=OfflineGameplay()
        game.player_position=(120000,120000,6505)
        bots=roster(6)
        insertion=BotInsertion(WorldPopulation(ControlSession(game),Flat(),bots=bots))
        insertion.anchors=[(.1,(120000,120000,75000))]
        insertion.started=100
        insertion.unplanned.clear()
        insertion.staged=insertion.defer_distant=True
        near=bots.FIRST_UID
        for index,x in enumerate((120000,142000,280000)):
            insertion.routes[near+index]=Descent((x,120000,8305),(x,120500,6505),100)
        insertion.tick(100)
        self.assertEqual(bots.active,{near})
        self.assertEqual(len(bots.actors),3)
        packets=insertion.tick(102.25,settling=True)
        self.assertTrue(all(not actor['airborne'] for actor in bots.actors.values()))
        self.assertEqual(bots.active,{near})
        self.assertFalse(any(mid==0xbe7 for mid,_ in packets))
        insertion.defer_distant=False
        insertion.tick(103)
        self.assertEqual(len(bots.active),2)
        insertion.tick(103.2)
        self.assertEqual(len(bots.active),2)
        insertion.tick(103.5)
        self.assertEqual(len(bots.active),3)

    def test_landing_quiet_period_defers_new_models_but_keeps_landing_pose(self):
        game=OfflineGameplay(vehicle_config=4,aircraft_continue_route=True,
                             aircraft_route_end=(409400,204800,75000),aircraft_route_speed=5000)
        bots=roster(6)
        insertion=WorldPopulation(ControlSession(game),Flat(),bots=bots).insertion
        insertion.anchors=[(.1,(120000,120000,75000))]
        insertion.started=100
        insertion.unplanned.clear()
        existing,new=bots.FIRST_UID,bots.FIRST_UID+1
        descent=Descent((120000,120000,8305),(121000,120000,6505),100)
        insertion.routes[existing]=descent
        insertion.tick(100)
        insertion.routes[new]=descent
        packets=insertion.tick(102.25,quiet=True)
        self.assertFalse(any(mid==0x565 for mid,_ in packets))
        self.assertTrue(any(mid==0x25 and body[35]==1 for mid,body in packets))
        self.assertFalse(bots.actors[new]['airborne'])
        self.assertNotIn(new,bots.active)
        self.assertTrue(any(mid==0x565 for mid,_ in insertion.tick(102.5)))

    def test_distant_descent_sends_fewer_waypoints_and_keeps_its_wire_path_contiguous(self):
        game=OfflineGameplay(vehicle_config=4,aircraft_continue_route=True,
                             aircraft_route_end=(409400,204800,75000),aircraft_route_speed=5000)
        game.player_position=(10000,10000,6505)
        bots=roster(6)
        insertion=WorldPopulation(ControlSession(game),Flat(),bots=bots).insertion
        insertion.anchors=[(.1,(120000,120000,20000))]
        insertion.started=100
        insertion.unplanned.clear()
        uid=bots.FIRST_UID
        descent=Descent((120000,120000,20000),(122000,120000,6505),100)
        insertion.routes[uid]=descent
        initial=insertion.tick(100)
        self.assertTrue(any(mid==0x565 for mid,_ in initial))
        self.assertFalse(any(mid==0x25 for mid,_ in insertion.tick(100.2)))
        self.assertEqual(bots.actors[uid]['position'],descent.sample(100.2)[0])
        packets=insertion.tick(101)
        latest=next(body for mid,body in packets if mid==0x25)
        self.assertEqual(struct.unpack_from('>3i',latest,10),descent.start)
        self.assertTrue(any(mid==0x11ec for mid,_ in insertion.tick(101.27)))

    def test_aircraft_exit_replays_for_a_reloaded_actor(self):
        game=OfflineGameplay();bots=roster(6)
        population=WorldPopulation(ControlSession(game),Flat(),bots=bots)
        insertion=BotInsertion(population);insertion.started=100
        uid=bots.FIRST_UID
        descent=Descent((120000,120000,75000),(121000,120000,6505),100)
        bots.actors[uid]=dict(position=descent.sample(101)[0],sequence=1,airborne=True,descent_phase='freefall')
        first=insertion.move_peer(uid,descent,101,announce=True)
        self.assertEqual(first[0][1][35],24)
        self.assertEqual(insertion.move_peer(uid,descent,102)[0][1][35],0)
        bots.actors[uid]['position']=descent.sample(102)[0]
        bots.actors[uid]['descent_needs_pose']=True
        again=insertion.move_peer(uid,descent,102.1)
        self.assertEqual(again[0][1][35],24)

    def test_offscreen_survivor_keeps_running_into_zone_after_leaving_interest(self):
        from types import SimpleNamespace

        game=OfflineGameplay()
        bots=roster(63)
        terrain=Flat()
        ai=BotAI(game,bots,WorldPopulation(ControlSession(game),terrain,bots=bots),
                 StaticVisibility(terrain,[]))
        uid=bots.FIRST_UID
        start=(120000,120000,6505)
        bots.actors[uid]=dict(position=start,origin=start,created=100,sequence=1,activation=1)
        center=SimpleNamespace(x=121000,y=start[1],radius=400)
        bots.zones=SimpleNamespace(migration_target=lambda *_:center)
        self.assertEqual(ai.tick(150),[])
        self.assertEqual(bots.actors[uid]['position'],(120000+ai.RUN_SPEED//2,120000,6505))
        for now in (150.5,151,151.5,152):
            self.assertEqual(ai.tick(now),[])
        self.assertFalse(bots.actors[uid].get('zone_running'))
        point=bots.actors[uid]['position']
        self.assertEqual(bots.actors[uid]['origin'],point)
        self.assertTrue(ai.inside_safe_zone(point,center))
        self.assertLess(point[0],center.x)

    def test_large_roster_rotates_active_updates_after_spending_time_slice(self):
        game=OfflineGameplay()
        bots=roster(63)
        terrain=Flat()
        ai=BotAI(game,bots,WorldPopulation(ControlSession(game),terrain,bots=bots),
                 StaticVisibility(terrain,[]))
        for uid in range(bots.FIRST_UID,bots.FIRST_UID+3):
            bots.active.add(uid)
            bots.actors[uid]=dict(position=(120000,120000,6505),created=100,sequence=1)
        with patch('offline_bot_ai.time.perf_counter',side_effect=(0,.02,1,1.02,2,2.02)):
            for now in (100,100.05,100.10):
                ai.tick(now)
        self.assertEqual(list(ai.actor_updates.values()),[100,100.05,100.10])

    def test_visible_mid_descent_refreshes_pose_after_client_requests_profile(self):
        game=OfflineGameplay()
        bots=roster(6)
        population=WorldPopulation(ControlSession(game),Flat(),bots=bots)
        insertion=BotInsertion(population)
        insertion.started=100
        descent=Descent((120000,120000,20000),(122000,120000,6505),99)
        uid=bots.FIRST_UID
        point,phase=descent.sample(101)
        bots.active.add(uid)
        bots.actors[uid]=dict(position=point,sequence=1,airborne=True,descent_phase=phase)
        first=insertion.move_peer(uid,descent,101,announce=True)
        self.assertEqual([mid for mid,_ in first],[0x25])
        self.assertEqual(first[0][1][35],24)
        old_end=struct.unpack_from('>I',first[0][1],37)[0]
        self.assertEqual([mid for mid,_ in bots.handle(0xbe6,struct.pack('>IIQ',2,1,uid))],[0xbe7,0x1069])
        updated=insertion.move_peer(uid,descent,101.2)
        next_frame=updated[0][1]
        self.assertEqual([mid for mid,_ in updated],[0x25])
        self.assertGreater(struct.unpack_from('>I',next_frame,24)[0],old_end)
        self.assertEqual(next_frame[35],24)
        self.assertEqual([mid for mid,_ in insertion.move_peer(uid,descent,101.5)],[0x25,0x11ec])
        self.assertEqual([mid for mid,_ in insertion.move_peer(uid,descent,101.7)],[0x25])
        self.assertEqual(insertion.move_peer(uid,descent,102.3)[0][1][35],0)

    def test_rivals_get_a_landing_grace_period_and_need_sustained_hits(self):
        game=OfflineGameplay()
        bots=roster(6)
        surface=Flat()
        population=WorldPopulation(ControlSession(game),surface,bots=bots)
        ai=BotAI(game,bots,population,StaticVisibility(surface,[]))
        shooter,victim=bots.FIRST_UID,bots.FIRST_UID+1
        for uid in (shooter,victim):
            bots.actors[uid]=dict(position=(120000,120000,6505),landed_at=100)
        self.assertFalse(ai.rival_ready(victim,100+ai.RIVAL_GRACE-.1))
        self.assertTrue(ai.rival_ready(victim,100+ai.RIVAL_GRACE))
        for _ in range(11):
            ai.damage_rival(shooter,victim,10201)
        self.assertEqual(bots.vitals[victim].current,10)
        ai.damage_rival(shooter,victim,10201)
        self.assertFalse(bots.vitals[victim].alive)
        self.assertEqual(game.vitals.current,1000)

    def test_full_roster_leaves_the_plane_and_lands_without_player_ground_spawn(self):
        game = OfflineGameplay(vehicle_config=4, aircraft_continue_route=True,
                               aircraft_route_end=(409400, 204800, 75000), aircraft_route_speed=5000)
        bots = roster(63)
        population = WorldPopulation(ControlSession(game), Flat(), seed=21, bots=bots)
        BotAI(game, bots, population, StaticVisibility(population.terrain, []))
        game.player_position = (44000, 204800, 75000)
        game.seated = True
        game.actor_ready = True
        self.assertEqual(population.tick(), [])
        self.assertFalse(bots.actors)
        game.route_origin = (200, 204800, 75000)
        game.route_started = 100
        for step in range(25):
            with patch('offline_population.time.monotonic', return_value=100 + step * .25):
                population.tick()
        self.assertEqual(len(population.insertion.routes), 63)
        first = min(population.insertion.routes.values(), key=lambda route: route.jump_at)
        self.assertEqual(first.start, game.route_position_at(first.jump_at - game.route_started))
        self.assertGreater(math.dist(first.start[:2],first.landing[:2]),15000)
        past_exit = first.jump_at + .5
        with patch('offline_population.time.monotonic', return_value=past_exit):
            packets = population.tick()
        self.assertIn(0x565, [mid for mid, _ in packets])
        self.assertTrue(any(actor['airborne'] for actor in bots.actors.values()))
        self.assertIn(24, [body[35] for mid, body in packets if mid == 0x25])
        self.assertGreater(first.position_at(past_exit)[0][2], 70000)
        opens_at = first.jump_at + first.freefall_duration
        early,early_next=(first.sample(first.jump_at+t)[0] for t in (2,3))
        later,later_next=(first.sample(opens_at+t)[0] for t in (1,2))
        self.assertGreater(early[2]-early_next[2],later[2]-later_next[2])
        self.assertGreater(later[2]-later_next[2],0)
        self.assertGreater(math.dist(later[:2],later_next[:2]), math.dist(early[:2],early_next[:2]))
        flying_uid = next(iter(bots.actors))
        self.assertEqual(bots.damage(flying_uid, 1000), [])

        # Keep the trajectory moving while the separate glider cue is queued.
        with patch('offline_population.time.monotonic', return_value=opens_at + .1):
            packets = population.tick()
        self.assertEqual(bots.actors[flying_uid]['descent_phase'],'gliding')
        self.assertFalse(any(mid == 0x11ec for mid,_ in packets))
        opened = []
        for seconds in (.2, .4, .6, .8, 1.0):
            with patch('offline_population.time.monotonic', return_value=opens_at + seconds):
                opened.extend(body for mid, body in population.tick() if mid == 0x11ec)
        self.assertTrue(opened)
        self.assertTrue(all(struct.unpack('<IQI', body[4:])[0] == 7 for body in opened))
        opened_uid = struct.unpack('<IQI', opened[0][4:])[1]
        self.assertEqual(opened.count(opened[0]),1)

        # The aircraft timer may be cleared once it arrives at the far edge.
        game.route_started = None
        with patch('offline_population.time.monotonic', return_value=220):
            packets = population.tick()
        self.assertTrue(any(mid == 0x25 and body[35] == 1 and struct.unpack_from('>Q', body)[0] == opened_uid
                            for mid, body in packets))
        landed = {uid: actor['position'] for uid, actor in bots.actors.items()}
        self.assertEqual(len(landed), 63)
        self.assertEqual(len(set(landed.values())), 63)
        self.assertGreater(max(p[0] for p in landed.values()) - min(p[0] for p in landed.values()), 200000)
        self.assertTrue(all(not a['airborne'] and a['position'] == a['origin'] for a in bots.actors.values()))
        game.player_position = (310000, 295000, 6505)
        with patch('offline_population.time.monotonic', return_value=310):
            population.tick()
        self.assertEqual({uid: actor['position'] for uid, actor in bots.actors.items()}, landed)

    def test_rival_fire_waits_after_landing_and_keeps_cooldown_when_visibility_changes(self):
        game = OfflineGameplay()
        bots = roster(6)
        surface = Flat()
        ai = BotAI(game, bots, WorldPopulation(ControlSession(game), surface, bots=bots),
                   StaticVisibility(surface, []))
        ai.AIM_ERROR_DEGREES = ai.AIM_SECONDS = ai.WARMUP = ai.EQUIP_DELAY = 0
        shooter, victim = bots.FIRST_UID, bots.FIRST_UID + 1
        for uid, x in ((shooter, 120000), (victim, 122000)):
            point = (x, 120000, 6505)
            bots.actors[uid] = dict(position=point, origin=point, sequence=1, created=100, landed_at=100)
        hp = bots.vitals[victim]
        health = hp.current
        ready_at=100+ai.RIVAL_GRACE
        ai.tick(ready_at-.5)
        self.assertEqual(hp.current, health)
        ai.tick(ready_at)
        self.assertEqual(hp.current, health - ai.RIVAL_DAMAGE)
        bots.active.update((shooter, victim))
        with patch.object(ai, 'walk_towards', return_value=[]):
            next_shot=int(ai.RIVAL_INTERVAL*10)
            for i in range(1,next_shot):
                ai.tick(ready_at+i/10)
            self.assertEqual(hp.current, health - ai.RIVAL_DAMAGE)
            for i in range(next_shot,next_shot+6):
                ai.tick(ready_at+i/10)
                if hp.current < health - ai.RIVAL_DAMAGE:
                    break
            self.assertEqual(hp.current, health - 2 * ai.RIVAL_DAMAGE)
        visible_fire_at = ai.brains[shooter].rival_at - ai.RIVAL_INTERVAL
        bots.active.clear()
        ai.tick(visible_fire_at + 2)
        self.assertEqual(hp.current, health - 2 * ai.RIVAL_DAMAGE)

    def test_rivals_fire_on_land_and_create_existing_death_parcel_and_credit(self):
        for visible in (True, False):
            with self.subTest(visible=visible):
                game = OfflineGameplay(inventory_enabled=True, ground_loot_enabled=True)
                bots = roster(6)
                surface = Flat()
                population = WorldPopulation(ControlSession(game), surface, bots=bots, bot_start_delay=45)
                population.insertion = object()
                population.bot_spawn_at = 145
                ai = BotAI(game, bots, population, StaticVisibility(surface, []))
                ai.AIM_ERROR_DEGREES = ai.AIM_SECONDS = ai.WARMUP = ai.EQUIP_DELAY = 0
                ai.RIVAL_GRACE = 0
                shooter, victim = bots.FIRST_UID, bots.FIRST_UID + 1
                for uid, x in ((shooter, 120000), (victim, 122000)):
                    point = (x, 120000, 6505)
                    bots.actors[uid] = dict(position=point, origin=point, sequence=1, created=100, airborne=True)
                if visible:
                    bots.active.update((shooter, victim))
                bots.vitals[victim].current = ai.RIVAL_DAMAGE
                parcels = BotParcels(game, bots, ai)
                bots.death_parcel = parcels.drop
                kills = []
                bots.death_notice = lambda uid, killer, weapon, _: kills.append((uid, killer, weapon)) or []
                self.assertEqual(ai.tick(100), [])
                self.assertEqual(bots.vitals[victim].current, ai.RIVAL_DAMAGE)
                for actor in bots.actors.values():
                    actor.update(airborne=False, landed_at=101)
                with patch.object(ai.visibility, 'sight_clear', return_value=False):
                    ai.tick(101)
                self.assertEqual(bots.vitals[victim].current, ai.RIVAL_DAMAGE)
                game.actor_ready = True
                game.accept_self_position((124000, 120000, 6505), 102)
                replies = [packet for index in range(9) for packet in ai.tick(102 + index * .1)]
                self.assertEqual(bots.vitals[victim].current, 0)
                self.assertEqual(kills, [(victim, shooter, ai.brains[shooter].weapon)])
                self.assertEqual(parcels.owners, {victim})
                self.assertIn(0x821, [mid for mid, _ in replies])
                if visible:
                    self.assertIn(0x11d4, [mid for mid, _ in replies])
                self.assertEqual(game.vitals.current, 1000)
