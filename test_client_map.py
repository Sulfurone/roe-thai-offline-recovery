"""Synthetic checks for the Thai client coordinate system and spawn rules."""
import random
import struct
import unittest
import threading
from types import SimpleNamespace

from offline_client_map import ClientHeightfield, ThaiClientMap, HEIGHT_SCALE, LANDMARK_YARDS
from offline_population import WorldPopulation
from control_actions import ControlSession
from test_control_panel import ready_game,jeep_template


def tile(values):
    return struct.pack('<III',0xff000001,257,257)+b''.join(struct.pack('<H',values(x,y))
        for y in range(257) for x in range(257))


class ClientMapTests(unittest.TestCase):
    def test_late_descent_prepares_vehicles_for_first_ground_tick(self):
        data=ThaiClientMap(SimpleNamespace(width=409600,height_at=lambda x,y:7000),b'',
                           [(103500,203000,900,7000)],[])
        data._roadside_candidates=lambda key: [(102500,200000,7100),(103500,200000,7100),(104500,200000,7100)]
        data.enable_background_roads()
        game=ready_game()
        control=ControlSession(game,jeep_template())
        population=WorldPopulation(control,data,loot=False)
        try:
            game.player_position=(100000,200000,20000)
            self.assertEqual(population.tick(),[])
            self.assertFalse(data.road_jobs)
            game.player_position=(100000,200000,15000)
            game.seated=True
            self.assertEqual(population.tick(),[])
            self.assertFalse(data.road_jobs)
            game.seated=False
            self.assertEqual(population.tick(),[])
            next(iter(data.road_jobs.values())).result(timeout=2)
            self.assertFalse(population.visited)
            self.assertFalse(control.vehicles)
            game.player_position=(100000,200000,7020)
            self.assertEqual([m for m,_ in population.tick()],[0x654b,0x6554,0x656e])
        finally:
            data.close()

    def test_background_road_scan_does_not_block_or_lose_late_vehicle_generation(self):
        entered=threading.Event();release=threading.Event()
        data=ThaiClientMap(SimpleNamespace(width=409600,height_at=lambda x,y:7000),b'',
                           [(103500,203000,900,7000)],[])
        def compute(key):
            entered.set()
            if not release.wait(3):raise ValueError('Unreleased synthetic road worker')
            return [(102500,200000,7100),(103500,200000,7100),(104500,200000,7100)]
        data._roadside_candidates=compute
        data.enable_background_roads()
        game=ready_game();game.player_position=(100000,200000,7020)
        control=ControlSession(game,jeep_template())
        population=WorldPopulation(control,data,loot=False)
        try:
            self.assertEqual(population.tick(),[])
            self.assertTrue(entered.wait(1))
            self.assertEqual(len(control.vehicles),0)
            self.assertTrue(population.visited)
            self.assertEqual(population.tick(),[])
            release.set()
            next(iter(data.road_jobs.values())).result(timeout=2)
            replies=population.tick()
            self.assertEqual([m for m,_ in replies],[0x654b,0x6554,0x656e])
            self.assertEqual(len(control.vehicles),1)
            self.assertEqual(population.tick(),[])
            self.assertEqual(len(control.vehicles),1)
        finally:
            release.set();data.close()

    def test_peer_search_widens_when_nearby_coast_has_no_dry_ground(self):
        class Coast(ThaiClientMap):
            def __init__(self):pass
            def peer_walkable(self,x,y):
                return 7000 if ((x-100000)**2+(y-200000)**2)**.5>=6000 else None
        spot=Coast().spawn_spot((100000,200000,6501),random.Random(7),'peer',[])
        self.assertIsNotNone(spot)
        self.assertTrue(6000<=((spot[0]-100000)**2+(spot[1]-200000)**2)**.5<=12000)
        self.assertEqual(spot[2],7005)

    def test_height_axes_bilinear_interpolation_and_outer_edge(self):
        field=ClientHeightfield({(0,0):tile(lambda x,y:1000+2*x+3*y)},side=1)
        self.assertAlmostEqual(field.height_at(100,100),1002.5*HEIGHT_SCALE)
        self.assertAlmostEqual(field.height_at(200,0),1002*HEIGHT_SCALE)
        self.assertAlmostEqual(field.height_at(51200,51200),2280*HEIGHT_SCALE)
        self.assertIsNone(field.height_at(-1,0))
        self.assertIsNone(field.height_at(float('nan'),0))

    def test_indoor_loot_and_roadside_vehicles_are_distinct(self):
        field=ClientHeightfield({(0,0):tile(lambda x,y:6000)},side=1)
        road=bytearray(2048*2048*4)
        for row in range(1,120):
            road[(row*2048+50)*4+3]=255
        data=ThaiClientMap(field,road,[(10000,10000,1000,10000)],[(9000,10000,10000,1,0)])
        item=data.spawn_spot((15000,12000,11000),random.Random(2),'loot',[])
        self.assertGreater(item[0],9000)
        self.assertLess(item[0],9300)
        self.assertEqual(item[2],10010)
        vehicle=data.spawn_spot((15000,12000,11000),random.Random(2),'vehicle',[])
        self.assertIsNotNone(vehicle)
        self.assertFalse(data.is_road(*vehicle[:2]))
        self.assertTrue(any(data.is_road(vehicle[0]+dx,vehicle[1]+dy)
            for dx,dy in ((400,0),(-400,0),(0,400),(0,-400))))
        self.assertGreaterEqual(((vehicle[0]-10000)**2+(vehicle[1]-10000)**2)**.5,1200)
        self.assertAlmostEqual(vehicle[2],round(6000*HEIGHT_SCALE)+100)
        game=ready_game()
        game.player_position=(15000,12000,11000)
        control=ControlSession(game,jeep_template())
        control.placement_map=data
        packets,description=control.execute(dict(action='vehicle',config=101,distance=5))
        self.assertEqual(packets[0][0],0x654b)
        self.assertIn('附近',description)
        spawned=next(iter(control.vehicles.values())).vehicle_position
        self.assertAlmostEqual(round(((spawned[0]-15000)**2+(spawned[1]-12000)**2)**.5),500,delta=50)
        self.assertGreaterEqual(((spawned[0]-10000)**2+(spawned[1]-10000)**2)**.5,1200)
        self.assertEqual(spawned[2],round(6000*HEIGHT_SCALE)+100)

    def test_manual_vehicle_spawn_respects_distance_collision_and_los(self):
        field=ClientHeightfield({(0,0):tile(lambda x,y:6000)},side=1)
        data=ThaiClientMap(field,bytearray(2048*2048*4),[],[])
        # Block the east side (+x) and keep the west side (-x) clear with line of sight.
        class StubVisibility:
            def clear(self, start, end, padding=0):
                return not (start[0] > 15200 or end[0] > 15200)
        game=ready_game()
        game.player_position=(15000,12000,round(6000*HEIGHT_SCALE))
        control=ControlSession(game,jeep_template(),exit_visibility=StubVisibility())
        control.placement_map=data
        packets,description=control.execute(dict(action='vehicle',config=101,distance=6))
        self.assertEqual(packets[0][0],0x654b)
        self.assertIn('距角色约 6 米',description)
        spawned=next(iter(control.vehicles.values())).vehicle_position
        self.assertLessEqual(spawned[0],15200)
        self.assertAlmostEqual(((spawned[0]-15000)**2+(spawned[1]-12000)**2)**.5,600,delta=50)
        # Second spawn near the same player avoids overlapping the first vehicle.
        control.execute(dict(action='vehicle',config=101,distance=6))
        cars=list(control.vehicles.values())
        self.assertEqual(len(cars),2)
        self.assertGreaterEqual(((cars[0].vehicle_position[0]-cars[1].vehicle_position[0])**2
                                 +(cars[0].vehicle_position[1]-cars[1].vehicle_position[1])**2)**.5,480)

    def test_auto_parking_requires_nearby_housing_and_distance_from_other_cars(self):
        data=ThaiClientMap(SimpleNamespace(width=409600),b'',[(109000,200000,1000,7000)],[])
        remote,near=(100500,210000,7100),(106500,200000,7100)
        data.roadside=lambda position: (remote,near)
        origin=(100000,200000,7010)
        self.assertEqual(data.automatic_vehicle_spot(origin,random.Random(1),[],[],15000),near)
        self.assertIsNone(data.automatic_vehicle_spot(origin,random.Random(1),[],[(111000,200000)],15000))

    def test_landmarks_add_ground_loot_without_a_house_or_repeat_spawns(self):
        data=ThaiClientMap(SimpleNamespace(width=409600,height_at=lambda x,y:6493),b'',[],[])
        data.is_road=lambda x,y:False
        for name,((x,y,radius),*_) in LANDMARK_YARDS.items():
            with self.subTest(landmark=name):
                game=ready_game()
                game.player_position=(x*100,y*100,6493)
                control=ControlSession(game,jeep_template())
                population=WorldPopulation(control,data,vehicles=False,extra_items=True)
                population.tick()
                stacks=[game.ground_loot.stacks[entity] for entity in population.auto_item_ids]
                self.assertEqual(len(stacks),12)
                self.assertTrue(all(stack.position[2]==6503 for stack in stacks))
                population.tick()
                self.assertEqual(len(population.auto_item_ids),12)
        game.player_position=(100000,200000,6493)
        self.assertEqual(population.landmark_loot(game.player_position),[])

    def test_landmark_floor_loot_uses_model_height_and_finishes_on_later_ticks(self):
        terrain = ThaiClientMap(SimpleNamespace(width=409600,height_at=lambda x,y:7000),b'',[],[])
        anchors = tuple((100000+600*index,200000,7310) for index in range(5))
        far_anchor = (120000,200000,7310)
        terrain.landmark_floor_spots = (*anchors, far_anchor)
        game = ready_game()
        game.player_position = (100000,200000,7300)
        population = WorldPopulation(ControlSession(game),terrain,vehicles=False,extra_items=True)

        self.assertEqual([message for message,_ in population.tick()],[0x821]*12)
        self.assertEqual([message for message,_ in population.tick()],[0x821]*3)
        self.assertEqual(population.tick(),[])
        self.assertEqual(population.landmark_floor_spawned,set(anchors))
        stacks = [game.ground_loot.stacks[entity] for entity in population.auto_item_ids]
        self.assertEqual(len(stacks),15)
        self.assertTrue(all(stack.position[2]==7310 for stack in stacks))
        self.assertTrue(all(any(stack.position==anchor for stack in stacks) for anchor in anchors))

        ammo = next(stack for stack in stacks if stack.item.kind==3 and stack.position[0]==100050)
        body = struct.pack('>IIQBHB3iB',ammo.entity,0,0,0,0,1,*ammo.position,0)
        self.assertEqual([message for message,_ in game.handle(0x3b63,body)],[0x3e82,0x82b,0x3b64])
        self.assertEqual(population.tick(),[])

    def test_landmark_floor_pile_retries_capacity_and_rearms_after_unload(self):
        terrain = ThaiClientMap(SimpleNamespace(width=409600,height_at=lambda x,y:7000),b'',[],[])
        spot = (100000,200000,7310)
        terrain.landmark_floor_spots = (spot,)
        game = ready_game()
        game.player_position = (100000,200000,7300)
        population = WorldPopulation(ControlSession(game),terrain,vehicles=False,extra_items=True)
        population.AUTO_GROUND_CAP = len(game.ground_loot.stacks)+2
        self.assertEqual(population.landmark_floor_loot(game.player_position),[])
        self.assertFalse(population.landmark_floor_spawned)
        population.AUTO_GROUND_CAP += 1
        self.assertEqual(len(population.landmark_floor_loot(game.player_position)),3)
        first_entities = population.auto_item_ids.copy()

        population.unload_far((160000,200000,7300))
        self.assertFalse(first_entities & game.ground_loot.stacks.keys())
        self.assertFalse(population.landmark_floor_spawned)
        self.assertEqual(len(population.landmark_floor_loot(game.player_position)),3)
        self.assertFalse(first_entities & population.auto_item_ids)


if __name__ == '__main__':
    unittest.main()
