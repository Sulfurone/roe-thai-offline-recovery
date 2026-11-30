"""Exploration-time synthetic loot/land vehicles using own-client terrain.

This is a finite local scenario, not the original map's authored spawn data.
Heightfield checks cannot detect buildings, trees or other map props.
"""
import math
import random
import time

from offline_ground_loot import MAX_GROUND_STACKS, PICKUP_DISTANCE
from offline_bot_descent import BotInsertion
from offline_inventory import Item
from offline_weapons import WEAPONS, choose_ground_weapon
from offline_motion import actor_motion
from offline_items import LEVEL_THREE_GEAR, SPAWNABLE_EXTRA_ITEMS as EXTRA_ITEMS
from offline_vehicles import SPAWNABLE_LAND_VEHICLES as LAND_VEHICLES
import struct


OPTIC_TEMPLATES = tuple(template for template, spec in EXTRA_ITEMS.items()
                        if spec.kind == 4 and spec.part_index == 2)
OTHER_ATTACHMENT_TEMPLATES = tuple(template for template, spec in EXTRA_ITEMS.items()
                                   if spec.kind == 4 and spec.part_index != 2)
PILE_EXTRA_TEMPLATES = (*sorted(EXTRA_ITEMS), *OPTIC_TEMPLATES, *OTHER_ATTACHMENT_TEMPLATES)


def choose_extra(rng, templates):
    if LEVEL_THREE_GEAR.isdisjoint(templates):
        return rng.choice(templates)
    weights = [1 if template in LEVEL_THREE_GEAR else 4 for template in templates]
    return rng.choices(templates, weights=weights)[0]


class WorldPopulation:
    CELL = 15000  # centimetres
    MIN_CELL_TRAVEL = 3000
    UNLOAD_DISTANCE=45000
    AUTO_GROUND_CAP=384
    EXTRA_PER_GROUP=4
    LANDMARK_CELL=9000
    LANDMARK_PILES=4
    LANDMARK_FLOOR_REACH=7500
    LANDING_LOOT_REACH=4500
    LANDING_LOOT_PILES=3
    ROAD_CAR_LIMIT=4
    ROAD_CAR_SPACING=15000
    REMOTE_CAR_LIMIT=6
    REMOTE_CAR_REACH=6500

    def __init__(self, control, terrain, seed=1, loot=True, vehicles=True, bots=None, clusters=16,
                 vehicle_clusters=3,extra_items=False,bot_start_delay=0):
        if type(clusters) is not int or not 1<=clusters<=16:
            raise ValueError('Population density must be 1..16 weapon/ammo pairs per region')
        if type(vehicle_clusters) is not int or not 1<=vehicle_clusters<=4:
            raise ValueError('Vehicle density must be 1..4 per region')
        self.control, self.terrain = control, terrain
        self.seed, self.loot, self.vehicles = seed, loot, vehicles
        self.visited = set()
        self.last_cell_entry = None
        self.spots = []
        self.auto_vehicles = 0
        self.auto_item_ids=set()
        self.auto_vehicle_ids=set()
        self.remote_vehicle_ids=set()
        self.remote_vehicle_retry={}
        self.remote_vehicle_at=0.
        self.vehicle_cells={}
        self.vehicle_retry=None
        self.landmark_cells={}
        self.landmark_floor_spawned=set()
        self.landing_loot_position=None
        self.landing_loot_retry_at=0.
        self.upstairs_houses=set()
        self.bots = bots
        self.insertion = (BotInsertion(self) if bots is not None and bots.streamed
                          and getattr(control.gameplay, 'aircraft_continue_route', False) else None)
        self.peer_visibility=None
        self.peer_retry_at=0
        self.peer_attempts=0
        self.bot_start_delay = bot_start_delay
        self.bot_ground_sample = None
        self.bot_spawn_at = None
        self.clusters=clusters
        self.vehicle_clusters=vehicle_clusters
        self.extra_items=extra_items
        if bots is not None:
            control.peer_positions=bots.actors
        if hasattr(terrain,'spawn_spot'):
            control.placement_map=terrain

    def surface(self, x, y):
        if not 400 <= x <= 409200 or not 400 <= y <= 409200:
            return None
        heights = [self.terrain.height_at(x + dx, y + dy)
                   for dx, dy in ((0, 0), (-200, 0), (200, 0), (0, -200), (0, 200))]
        # Conservative dry-land floor, consistent with the existing Thai
        # ground scenario. This is not a recovered water-volume query.
        if any(h is None or not math.isfinite(h) or h < 6499.99 for h in heights):
            return None
        if max(heights) - min(heights) > 160:
            return None
        return round(heights[0])

    def choose_spot(self, position, rng, vehicle=False, peer=False, loot_placer=None, accept=None):
        if hasattr(self.terrain, 'spawn_spot'):
            for _ in range(12 if peer and self.peer_visibility else 1):
                spot = (loot_placer(rng,self.spots) if loot_placer is not None else
                        self.terrain.spawn_spot(position,rng,
                            'vehicle' if vehicle else 'peer' if peer else 'loot',self.spots))
                if spot is None:return None
                if accept is not None and not accept(spot):continue
                if peer and self.peer_visibility and self.peer_visibility.walk(spot,spot) is None:continue
                self.spots.append(spot[:2])
                return spot
            return None
        x, y, _ = position
        for _ in range(48):
            angle = rng.uniform(0, math.tau)
            nearby = getattr(self.terrain, 'nearby_only', False)
            distance = (rng.uniform(350, 450) if vehicle else rng.uniform(100, 300)) if nearby else rng.uniform(
                3500 if vehicle else 1800, 8000 if vehicle else 5500)
            px, py = round(x + distance * math.cos(angle)), round(y + distance * math.sin(angle))
            height = self.surface(px, py)
            separation = (260 if vehicle else 150) if nearby else 500
            if height is None or any(math.hypot(px - a, py - b) < separation for a, b in self.spots):
                continue
            if peer and self.peer_visibility and self.peer_visibility.walk((px,py,height+5),(px,py,height+5)) is None:
                continue
            spot=px,py,height+(100 if vehicle else 30)
            if accept is not None and not accept(spot):continue
            self.spots.append((px, py))
            return spot
        return None

    def try_peers(self,position,rng=None):
        if self.bots is None or not self.bots.streamed and len(self.bots.actors)>=self.bots.count:return []
        now=time.monotonic()
        if self.bot_start_delay:
            if self.bot_spawn_at is None:
                if self.control.gameplay.seated:
                    self.bot_ground_sample = None
                    return []
                # Population can place loot up to 15 metres above terrain.
                # Confirm that the player's descent has settled before timing bots.
                sample = self.bot_ground_sample
                if sample is None or abs(position[2]-sample[0]) > 100:
                    self.bot_ground_sample = (position[2],now)
                    return []
                if now-sample[1] < .75:
                    return []
                self.bot_spawn_at = now+self.bot_start_delay
            if now < self.bot_spawn_at:
                return []
        if now<self.peer_retry_at:return []
        if self.insertion is not None:
            return []
        self.peer_retry_at=now+(.2 if self.bots.streamed else 3)
        if rng is None:
            rng=random.Random((self.seed^int(position[0])*73856093^int(position[1])*19349663
                               ^self.peer_attempts*83492791)&(2**64-1))
        self.peer_attempts+=1
        return self.bots.spawn(self,position,rng)

    def observe(self, message, body):
        if message != 0x2a or not hasattr(self.terrain, 'observe') or self.control.gameplay.seated:
            return
        motion = actor_motion(body)
        if motion is None:
            return
        count = struct.unpack_from('>I', body)[0]
        event = body[4 + 19 * (count - 1) + 12] if len(body) != 16 else 0
        self.terrain.observe(motion[0], event)

    def upstairs(self,position):
        """Add bounded upper-floor clusters when background geometry is ready.

        Runs on already visited cells too. Delayed collision work must never
        leave upstairs permanently empty merely because landing spawned first.
        """
        finder=getattr(self.terrain,'indoor_floors',None)
        game=self.control.gameplay
        world=game.ground_loot
        if finder is None or not self.loot or world is None or not world.announced:return []
        replies=[]
        nearby_houses=getattr(self.terrain,'loot_houses',None)
        houses=nearby_houses(position) if nearby_houses is not None else self.terrain.houses
        for house,points in finder.ready_buildings(position,houses):
            if house in self.upstairs_houses or not points:continue
            lowest=min(p[2] for p in points)
            choices=[p for p in points if p[2]>=lowest+200]
            rng=random.Random(self.seed^round(house[0])^round(house[1])*73856093)
            rng.shuffle(choices)
            generated=0
            for spot in choices:
                if generated>=4 or len(world.stacks)>self.AUTO_GROUND_CAP-(3 if self.extra_items else 2):break
                if any(math.dist(spot,s.position)<150 for s in world.stacks.values()):continue
                gun,ammo=self.weapon_pair(game,rng,spot)
                stacks=[gun,ammo]
                if self.extra_items:
                    template=choose_extra(rng, PILE_EXTRA_TEMPLATES)
                    spec=EXTRA_ITEMS[template]
                    extra=world.add(Item(spec.kind,template,game.inventory.next_uid,1),
                                    (spot[0],spot[1]+45,spot[2]))
                    game.inventory.next_uid+=1;stacks.append(extra)
                self.auto_item_ids.update(s.entity for s in stacks)
                replies.extend(s.spawn() for s in stacks)
                generated+=1
            # Do not mark full-capacity worlds: revisit after the working set
            # unloads or pickups make room. Empty geometry does not get retried.
            if generated or not choices:self.upstairs_houses.add(house)
            if generated:break  # Bound each follow-up tick to one building.
        return replies

    def landmark_floor_loot(self, position):
        floor_spots = getattr(self.terrain, 'landmark_floor_spots', ())
        game = self.control.gameplay
        world = game.ground_loot
        if not self.loot or not floor_spots or world is None or not world.announced:
            return []

        # These points use the model's first-floor height, which can differ
        # from the heightfield under the building.
        nearby = sorted((spot for spot in floor_spots
                         if spot not in self.landmark_floor_spawned
                         and abs(spot[2]-position[2]) <= 1200
                         and math.dist(spot[:2],position[:2]) <= self.LANDMARK_FLOOR_REACH),
                        key=lambda spot: math.dist(spot,position))
        pile_size = 3 if self.extra_items else 2
        cap = min(self.AUTO_GROUND_CAP, MAX_GROUND_STACKS)
        stacks = []
        for spot in nearby:
            if len(stacks) >= self.LANDMARK_PILES*pile_size or len(world.stacks)+pile_size > cap:
                break
            if any(math.dist(spot,stack.position) < 150 for stack in world.stacks.values()):
                continue
            rng = random.Random(self.seed ^ spot[0]*83492791 ^ spot[1]*73856093)
            stacks.extend(self.landmark_pile(game,rng,spot))
            self.landmark_floor_spawned.add(spot)
            self.spots.append(spot[:2])
        self.auto_item_ids.update(stack.entity for stack in stacks)
        return [stack.spawn() for stack in stacks]

    def landmark_loot(self, position):
        yards_at = getattr(self.terrain, 'landmark_yards', None)
        game = self.control.gameplay
        world = game.ground_loot
        if not self.loot or world is None or not world.announced or yards_at is None:
            return []
        yards = yards_at(position)
        if not yards:
            return []
        cell = tuple(int(v)//self.LANDMARK_CELL for v in position[:2])
        previous = self.landmark_cells.get(cell)
        if previous is not None and (previous[1] or math.dist(position[:2],previous[0]) < 1800):
            return []
        rng = random.Random(self.seed ^ cell[0]*83492791 ^ cell[1]*73856093)
        visibility = self.control.exit_visibility
        stacks = []
        pile_size = 3 if self.extra_items else 2
        cap = min(self.AUTO_GROUND_CAP, MAX_GROUND_STACKS)
        for _ in range(self.LANDMARK_PILES):
            if len(world.stacks)+pile_size > cap:
                break
            spot = self.terrain.landmark_loot_spot(position,rng,yards,self.spots,visibility)
            if spot is None:
                break
            self.spots.append(spot[:2])
            stacks.extend(self.landmark_pile(game,rng,spot))
        if stacks or len(world.stacks)+pile_size <= cap:
            self.landmark_cells[cell] = (position[:2],bool(stacks))
        self.auto_item_ids.update(stack.entity for stack in stacks)
        return [stack.spawn() for stack in sorted(stacks,key=lambda stack: math.dist(position,stack.position))]

    def landmark_pile(self, game, rng, spot):
        gun, ammo = self.weapon_pair(game,rng,spot)
        if not self.extra_items:
            return gun, ammo
        template = choose_extra(rng, PILE_EXTRA_TEMPLATES)
        spec = EXTRA_ITEMS[template]
        extra = game.ground_loot.add(Item(spec.kind,template,game.inventory.next_uid,1),
                                    (spot[0],spot[1]+45,spot[2]))
        game.inventory.next_uid += 1
        return gun, ammo, extra

    @staticmethod
    def weapon_pair(game, rng, spot):
        template = choose_ground_weapon(rng)
        spec = WEAPONS[template]
        gun = game.ground_loot.add(Item(spec.kind,template,game.inventory.next_uid,1),spot,spec.capacity)
        game.inventory.next_uid += 1
        ammo = game.ground_loot.add(Item(3,spec.ammunition,game.inventory.next_uid,rng.randint(60,120)),
                                   (spot[0]+50,spot[1],spot[2]))
        game.inventory.next_uid += 1
        return gun, ammo

    def landing_loot(self,position,now):
        game=self.control.gameplay
        world=game.ground_loot
        previous=self.landing_loot_position
        if (not self.loot or world is None or not world.announced or now<self.landing_loot_retry_at
                or previous is not None and math.dist(position[:2],previous[:2])<2500
                and abs(position[2]-previous[2])<300):
            return []
        self.landing_loot_retry_at=now+.4
        cell=tuple(value//self.CELL for value in position[:2])
        rng=random.Random(f'{self.seed}:landing-loot:{cell}')
        limit=min(self.AUTO_GROUND_CAP,MAX_GROUND_STACKS)
        pile_size=3 if self.extra_items else 2
        if len(world.stacks)+pile_size>limit:
            return []

        def same_floor(point):
            return (math.dist(position[:2],point[:2])<=self.LANDING_LOOT_REACH
                    and abs(position[2]-point[2])<=300)

        stacks=[]
        spot=self.landing_support_spot(position,rng)
        if spot is not None:
            # Send the reachable pile without starting a building sampler.
            # Ordinary population will fill the surrounding area after touchdown.
            self.spots.append(spot[:2])
            stacks.extend(self.landmark_pile(game,rng,spot))
        else:
            prepare=getattr(self.terrain,'loot_placer',None)
            placer=prepare(position,nearby_first=12,accept=same_floor,sample_floors=False) if prepare else None
            for _ in range(self.LANDING_LOOT_PILES):
                if len(world.stacks)+pile_size>limit:
                    break
                spot=self.choose_spot(position,rng,loot_placer=placer,accept=same_floor)
                if spot is None:
                    break
                stacks.extend(self.landmark_pile(game,rng,spot))
            if not stacks and self.peer_visibility is None:
                walkable=getattr(self.terrain,'peer_walkable',None)
                if walkable is not None:
                    for _ in range(12):
                        heading=rng.uniform(0,math.tau)
                        radius=rng.uniform(350,1400)
                        x=round(position[0]+radius*math.cos(heading))
                        y=round(position[1]+radius*math.sin(heading))
                        floor=walkable(x,y)
                        if (floor is None or abs(floor-position[2])>400
                                or any(math.hypot(x-a,y-b)<150 for a,b in self.spots)):
                            continue
                        self.spots.append((x,y))
                        stacks.extend(self.landmark_pile(game,rng,(x,y,round(floor)+10)))
                        break
        if stacks:
            self.landing_loot_position=position
            self.auto_item_ids.update(stack.entity for stack in stacks)
        return [stack.spawn() for stack in sorted(stacks,key=lambda s:math.dist(position,s.position))]

    def landing_support_spot(self,position,rng):
        visibility=self.peer_visibility
        if visibility is None or not hasattr(visibility,'loot_support'):
            return None
        start=(*position[:2],position[2]+85)
        direction=rng.uniform(0,math.tau)
        offsets=((0,0),(50,0),(0,45)) if self.extra_items else ((0,0),(50,0))
        for index in range(9):
            heading=direction+index*math.tau/8
            radius=0 if index==8 else (180 if index%2 else 280)
            x=round(position[0]+radius*math.cos(heading))
            y=round(position[1]+radius*math.sin(heading))
            if any(math.hypot(x-a,y-b)<150 for a,b in self.spots):
                continue
            floor=visibility.loot_support(x,y,position[2])
            if floor is None or floor<6480:
                continue
            for dx,dy in offsets:
                support=visibility.loot_support(x+dx,y+dy,position[2]) if dx or dy else floor
                if support is None or abs(support-floor)>20:
                    break
                point=(x+dx,y+dy,round(floor)+10)
                if (math.dist(position,point)>PICKUP_DISTANCE
                        or not visibility.clear(start,(*point[:2],point[2]+75),padding=20)
                        or not visibility.clear((*point[:2],point[2]+35),(*point[:2],point[2]+115),padding=25)):
                    break
            else:
                return x,y,round(floor)+10
        return None

    def tick_landing_peers(self,now):
        return self.insertion.tick(now,quiet=True) if self.insertion is not None else []

    def tick(self, *, settling=False):
        game = self.control.gameplay
        insertion_replies = (self.insertion.tick(time.monotonic(),settling=settling)
                             if self.insertion is not None else [])
        replies = []
        if (not game or not game.actor_ready
                or game.seated and self.control.active_vehicle is None):
            return insertion_replies
        if (game.require_self_position_for_drop and not game.has_fresh_self_position()
                and self.control.active_vehicle is None):
            return insertion_replies
        position = game.player_position
        ground = self.terrain.height_at(*position[:2])
        if ground is None or not math.isfinite(ground):
            return insertion_replies
        height = position[2] - ground
        if not -100 <= height <= 1500:
            if (1500 < height <= 12000 and not game.seated and self.vehicles
                    and self.control.vehicle_template is not None
                    and not (self.insertion is not None and self.insertion.staged and game.aircraft_exit_at is not None)
                    and hasattr(self.terrain, 'prefetch_roads')):
                self.terrain.prefetch_roads(position)
            return insertion_replies
        replies.extend(self.unload_far(position))
        loot_replies = self.landmark_floor_loot(position) + self.landmark_loot(position)
        cell = position[0] // self.CELL, position[1] // self.CELL
        if self.last_cell_entry is not None and cell not in self.visited:
            previous_cell,entry = self.last_cell_entry
            if previous_cell in self.visited and math.dist(position[:2],entry)<self.MIN_CELL_TRAVEL:
                # A glider can cross a grid edge just before touchdown.
                # The first group already covers this spot; wait for travel
                # before building another full set of nearby entities.
                cell = previous_cell
        if cell in self.visited or len(self.visited) >= 1024:
            if settling:
                return replies+self.nearest_loot_first(loot_replies,position)+insertion_replies
            loot_replies.extend(self.upstairs(position))
            replies.extend(self.nearest_loot_first(loot_replies,position))
            spawned=self.try_peers(position)
            vehicles=self.try_vehicles(position,random.Random(self.seed^cell[0]*73856093^cell[1]*19349663),cell)
            if self.bots is not None and self.insertion is None and not spawned:
                spawned=self.bots.tick(self)
            return replies+insertion_replies+vehicles+spawned
        self.visited.add(cell)
        self.last_cell_entry = (cell,position[:2])
        rng = random.Random((self.seed ^ cell[0] * 73856093 ^ cell[1] * 19349663) & (2**64 - 1))
        world = game.ground_loot
        if self.loot and world and world.announced:
            prepare_loot = getattr(self.terrain, 'loot_placer', None)
            loot_placer = (prepare_loot(position,sample_floors=not settling)
                           if prepare_loot is not None else None)
            loot_spots=[]
            new_loot=[]
            for _ in range(self.clusters):
                # Keep room for manual F6 spawning; picked items release slots.
                if len(world.stacks) > min(self.AUTO_GROUND_CAP-2, MAX_GROUND_STACKS - 2):
                    break
                spot = self.choose_spot(position, rng, loot_placer=loot_placer)
                if spot is None:
                    continue
                loot_spots.append(spot)
                gun, ammo = self.weapon_pair(game,rng,spot)
                self.auto_item_ids.update((gun.entity,ammo.entity))
                new_loot.extend((gun,ammo))
            if self.extra_items:
                extra_number=0
                # Give each area a red dot and a 2x or 4x scope. Fill the
                # existing gear quotas before spending space on extra parts.
                groups = (
                    ([i for i, spec in EXTRA_ITEMS.items() if spec.slot == 11], self.EXTRA_PER_GROUP),
                    ([i for i, spec in EXTRA_ITEMS.items() if spec.kind == 5], self.EXTRA_PER_GROUP),
                    ((40305,), 1),
                    ((40303, 40304), 1),
                    (OTHER_ATTACHMENT_TEMPLATES, 2),
                    ([i for i, spec in EXTRA_ITEMS.items() if spec.kind == 7], self.EXTRA_PER_GROUP),
                    ([i for i, spec in EXTRA_ITEMS.items() if spec.slot == 10], self.EXTRA_PER_GROUP),
                    ([i for i, spec in EXTRA_ITEMS.items() if spec.slot == 12], self.EXTRA_PER_GROUP),
                    (OPTIC_TEMPLATES, 2),
                    (OTHER_ATTACHMENT_TEMPLATES, 2),
                )
                for choices, count in groups:
                    for _ in range(count):
                        if len(world.stacks)>=self.AUTO_GROUND_CAP:
                            break
                        if not loot_spots:
                            spot=self.choose_spot(position,rng,loot_placer=loot_placer)
                            if spot is None:continue
                            loot_spots.append(spot)
                        # Reuse verified indoor floors. A sparse residential
                        # region can exhaust all entrance candidates on guns,
                        # otherwise silently starving medicine/armor/optics.
                        anchor=loot_spots[extra_number%len(loot_spots)]
                        angle=extra_number*2.399963229728653
                        radius=35+5*((extra_number//len(loot_spots))%3)
                        spot=(anchor[0]+round(radius*math.cos(angle)),
                              anchor[1]+round(radius*math.sin(angle)),anchor[2])
                        extra_number+=1
                        template=choose_extra(rng, choices)
                        spec=EXTRA_ITEMS[template]
                        quantity=rng.randint(2,5) if spec.kind==7 else 1
                        item=world.add(Item(spec.kind,template,game.inventory.next_uid,quantity),spot)
                        game.inventory.next_uid+=1
                        self.auto_item_ids.add(item.entity)
                        new_loot.append(item)
            loot_replies.extend(stack.spawn() for stack in new_loot)
        replies.extend(self.nearest_loot_first(loot_replies,position))
        if settling:
            return replies+insertion_replies
        replies.extend(self.try_vehicles(position,rng,cell))
        # Send landing-cell loot before the peer descent batch.
        replies.extend(insertion_replies)
        if self.bots is not None:
            replies.extend(self.try_peers(position,rng))
        return replies

    def nearest_loot_first(self, packets,position):
        # Interleave landmark and ordinary piles by distance before batching.
        if not packets:
            return packets
        stacks=self.control.gameplay.ground_loot.stacks
        return sorted(packets,key=lambda packet:math.dist(position,stacks[struct.unpack_from('>Q',packet[1],4)[0]].position))

    def try_vehicles(self,position,rng,cell):
        replies=[]
        if self.vehicles and self.control.vehicle_template is not None:
            roadside = getattr(self.terrain, 'automatic_vehicle_spot', None)
            per_cell,limit = (1,self.ROAD_CAR_LIMIT) if roadside else (self.vehicle_clusters,12)
            for _ in range(per_cell-self.vehicle_cells.get(cell,0)):
                if self.auto_vehicles>=limit or len(self.control.vehicles)>=16:
                    break
                if roadside is None:
                    spot = self.choose_spot(position,rng,vehicle=True)
                else:
                    now = time.monotonic()
                    if self.vehicle_retry is not None:
                        origin,retry_at = self.vehicle_retry
                        if now < retry_at and math.dist(position[:2],origin) < 1800:
                            break
                    cars = [car.vehicle_position[:2] for car in self.control.vehicles.values()]
                    spot = roadside(position,rng,self.spots,cars,self.ROAD_CAR_SPACING)
                    if spot is None and not self.terrain.road_jobs:
                        self.vehicle_retry = (position[:2],now+2)
                if spot is not None:
                    replies.extend(self.control.spawn_vehicle(spot,rng.choice(sorted(LAND_VEHICLES)) if self.extra_items else 101))
                    self.auto_vehicle_ids.add(self.control.next_vehicle_uid-1)
                    self.auto_vehicles += 1
                    self.vehicle_cells[cell]=self.vehicle_cells.get(cell,0)+1
        return replies

    def unload_far(self,position):
        """Bound the nearby working set, preserving manual loot and the driver.

        Re-entering an unloaded region can populate it again. UID allocators
        remain monotonic; removing a car must never reuse another car's UID.
        """
        replies=[]
        world=self.control.gameplay.ground_loot
        if world is not None:
            self.auto_item_ids.intersection_update(world.stacks)
            for entity in sorted(self.auto_item_ids):
                stack=world.stacks[entity]
                if math.dist(position[:2],stack.position[:2])>self.UNLOAD_DISTANCE:
                    replies.append((0x82b,struct.pack('>Q',entity)))
                    del world.stacks[entity]
                    self.auto_item_ids.remove(entity)
        self.auto_vehicle_ids.intersection_update(self.control.vehicles)
        for uid in sorted(self.auto_vehicle_ids):
            car=self.control.vehicles[uid]
            if (uid!=self.control.active_vehicle and not car.seated and uid not in self.control.bot_drivers
                    and math.dist(position[:2],car.vehicle_position[:2])>self.UNLOAD_DISTANCE):
                replies.append((0x654c,struct.pack('>Q',uid)))
                del self.control.vehicles[uid]
                self.auto_vehicle_ids.remove(uid)
        self.auto_vehicles=len(self.auto_vehicle_ids)
        self.spots=[p for p in self.spots if math.dist(position[:2],p)<=self.UNLOAD_DISTANCE]
        self.landmark_cells={cell:entry for cell,entry in self.landmark_cells.items()
                             if math.dist(position[:2],entry[0])<=self.UNLOAD_DISTANCE+self.LANDMARK_CELL}
        # Keep a pile marked until its offset ammunition and gear can unload too.
        self.landmark_floor_spawned={spot for spot in self.landmark_floor_spawned
                                     if math.dist(position[:2],spot[:2])<=self.UNLOAD_DISTANCE+50}
        self.visited={cell for cell in self.visited
                      if math.dist(position[:2],((cell[0]+.5)*self.CELL,(cell[1]+.5)*self.CELL))
                      <=self.UNLOAD_DISTANCE+2*self.CELL}
        self.vehicle_cells={cell:count for cell,count in self.vehicle_cells.items() if cell in self.visited}
        return replies

    def try_remote_vehicle(self,position,destination,now):
        roadside=getattr(self.terrain,'roadside',None)
        if (not self.vehicles or not roadside or self.control.vehicle_template is None
                or now<self.remote_vehicle_at or len(self.control.vehicles)>=14):
            return []
        game=self.control.gameplay
        if math.dist(position[:2],game.player_position[:2])<=self.UNLOAD_DISTANCE:
            return []
        self.remote_vehicle_ids.intersection_update(self.control.vehicles)
        if len(self.remote_vehicle_ids)>=self.REMOTE_CAR_LIMIT:
            return []
        cell=tuple(value//self.CELL for value in position[:2])
        if now<self.remote_vehicle_retry.get(cell,0):
            return []
        self.remote_vehicle_at=now+.65
        self.remote_vehicle_retry[cell]=now+4
        cars=[car.vehicle_position[:2] for car in self.control.vehicles.values()]
        if any(math.dist(position[:2],car)<self.REMOTE_CAR_REACH for car in cars):
            return []
        visibility=self.peer_visibility
        remaining=math.dist(position[:2],destination[:2])
        candidates=sorted((spot for spot in roadside(position)
                           if 500<=math.dist(position[:2],spot[:2])<=self.REMOTE_CAR_REACH
                           and math.dist(spot[:2],destination[:2])<=remaining+2000),
                          key=lambda spot:math.dist(position[:2],spot[:2]))
        for spot in candidates[:8]:
            if (abs(spot[2]-position[2])>900 or any(math.dist(spot[:2],car)<4500 for car in cars)
                    or visibility is not None and not visibility.clear(
                        (*spot[:2],spot[2]+30),(*spot[:2],spot[2]+140),padding=100)):
                continue
            config=random.Random(f'{self.seed}:remote-vehicle:{cell}').choice(sorted(LAND_VEHICLES))
            replies=self.control.spawn_vehicle(spot,config)
            self.remote_vehicle_ids.add(self.control.next_vehicle_uid-1)
            return replies
        return []
