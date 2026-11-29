"""Own-client Thai QSHM height, road mask and residential entrance placement.

Resources are loaded privately. No terrain, textures or scene tables ship
with this module. Collision sampling supplies covered upper-floor candidates when available.
Entrance-side fallback remains a first-floor approximation; neither is a
recovery of original authored loot nodes or complete building navigation.
"""
import math
from pathlib import Path
import re
import struct
import time
import xml.etree.ElementTree as ET

HEIGHT_SCALE = 120000 / 65535
HOUSE_MODEL = re.compile(r'(?:MJ_[123]FLOOR_\d+(?:_\d+)?[A-Z]?|(?:DK|MJ|FM|RM)_BUILDING_\d+[A-Z]?)_COLLISION.XML', re.I)

# Approximate playable ground around landmarks on the Thai Europa map.
# Coordinates are metres. Large landmarks have several overlapping yards.
LANDMARK_YARDS = {
    'cathedral': ((3510, 2200, 120),),
    'ocean_park': ((1270, 2500, 140), (1329, 2693, 180), (1440, 2740, 120)),
    'shipyard': ((2485, 3405, 125), (2500, 3540, 110)),
    'factory': ((391, 1020, 185), (390, 1130, 110), (2515, 1195, 125)),
    'docks': ((2760, 2950, 150), (2860, 3045, 150), (2920, 3145, 105)),
    'observatory': ((1554, 1083, 92),),
    'maze_ruins': ((1060, 2865, 125), (3060, 1435, 105), (3270, 1430, 100)),
}

# Thai Europa first-floor anchors in centimetres. Sampled against the scene
# transforms and collision shapes around each landmark, including both item
# offsets. Z is 10 cm above the supported floor.
LANDMARK_FLOOR_SPOTS = (
    # CH_cathedral_001_001, entity 36857
    (350739, 218572, 28100), (346619, 220923, 28103), (355445, 219163, 28103),
    (351472, 222250, 28103), (353042, 219897, 28100), (349217, 221169, 28100),
    (348777, 218963, 28100), (352406, 217985, 28100), (353090, 221417, 28100),
    (348286, 220335, 28100), (350345, 221710, 28100), (353582, 218770, 28100),
    # OB_hall_001a/001b, entities 10748 and 10990
    (155396, 108371, 41937), (156396, 105871, 41934), (156396, 110621, 41931),
    (154396, 106371, 41937), (154396, 110121, 41937), (156396, 107371, 41937),
    # OB_observatory_001a/001d around Y 1042 m
    (155188, 105006, 41937), (156688, 103006, 41933), (154438, 102756, 41931),
    (156688, 104756, 41936), (155438, 103256, 41936),
    # OB_observatory_001a/001d around Y 1123 m
    (154701, 112396, 41936), (156701, 111896, 41936), (155951, 113646, 41936),
    (155451, 110896, 41937), (154951, 113396, 41936),
)


class ClientHeightfield:
    def __init__(self, tiles, side=8):
        self.tiles, self.side = tiles, side
        self.width = side * 51200

    @classmethod
    def from_folder(cls, folder):
        tiles = {}
        for x in range(8):
            for y in range(8):
                path = Path(folder)/f'TERRAINHEIGHTTILE_{x}_{y}.QSHM'
                raw = path.read_bytes()
                if len(raw) != 132110 or struct.unpack_from('<III', raw) != (0xff000001, 257, 257):
                    raise ValueError('Unknown Thai QSHM tile format')
                tiles[x, y] = raw
        return cls(tiles)

    def height_at(self, x, y):
        if not all(math.isfinite(v) and 0 <= v <= self.width for v in (x, y)):
            return None
        column, row = x/200, y/200
        tx, ty = min(int(column)//256, self.side-1), min(int(row)//256, self.side-1)
        u, v = column-tx*256, row-ty*256
        c, r = min(int(u), 255), min(int(v), 255)
        u, v = u-c, v-r
        raw = self.tiles[tx, ty]
        def sample(dr, dc):
            return struct.unpack_from('<H', raw, 12+2*((r+dr)*257+c+dc))[0]
        return ((1-u)*(1-v)*sample(0,0)+u*(1-v)*sample(0,1)+
                (1-u)*v*sample(1,0)+u*v*sample(1,1))*HEIGHT_SCALE


def read_scene(path, suffix):
    path = Path(path)
    if not 0 < path.stat().st_size <= 64*1024*1024:
        raise ValueError('Scene catalogue exceeds verified bounds')
    text = path.read_text(encoding='utf-8-sig').replace(' [XlsProp]=', ' _xls=')
    root = ET.fromstring(text)
    if not root.get('ObjName', '').lower().endswith('eu_killzone_2048.clienttable.'+suffix.lower()):
        raise ValueError('Scene catalogue is not the Thai target map')
    return root


class ThaiClientMap:
    # Landings recorded on this map include playable quays around 6487–6493 cm.
    zone_landing_min_height = 6480
    bot_water_height = 6500  # Coastal water plane used by local bot routing, in centimetres.
    landmark_floor_spots = LANDMARK_FLOOR_SPOTS

    def __init__(self, heightfield, road, houses, doors):
        self.heightfield, self.road = heightfield, road
        self.houses, self.doors = houses, doors
        self.width = heightfield.width
        self.road_cache = {}
        self.road_jobs = {}
        self.road_failures = {}
        self.road_executor = None
        self.indoor_floors = None
        self.house_grid = {}
        for house in houses:
            self.house_grid.setdefault((int(house[0])//10000,int(house[1])//10000),[]).append(house)

    def near_houses(self, x, y):
        gx,gy = int(x)//10000,int(y)//10000
        return [house for dx in (-1,0,1) for dy in (-1,0,1)
                for house in self.house_grid.get((gx+dx,gy+dy),())]

    def loot_houses(self, position):
        x,y = map(int,position[:2])
        return [house for gx in range((x-35000)//10000,(x+35000)//10000+1)
                for gy in range((y-35000)//10000,(y+35000)//10000+1)
                for house in self.house_grid.get((gx,gy),())]

    @classmethod
    def from_folder(cls, folder):
        folder = Path(folder)
        heightfield = ClientHeightfield.from_folder(folder)
        road = (folder/'ROADMASK.DDS').read_bytes()
        if (len(road) != 128+2048*2048*4 or road[:4] != b'DDS ' or
                struct.unpack_from('<II', road, 12) != (2048,2048) or
                struct.unpack_from('<4I', road, 92) != (0xff0000,0xff00,0xff,0xff000000)):
            raise ValueError('Need verified 2048 BGRA Thai road mask')
        static = read_scene(folder/'RIGIDSTATICINPXSCENE.XML', 'RigidStaticInPxScene')
        houses = []
        for row in static.iter('mItems'):
            if not row.get('mID') or not HOUSE_MODEL.fullmatch(row.get('mModelName','')):
                continue
            values = tuple(float(row.get(k)) for k in ('mBoundingX','mBoundingY','mBoundingRadius','mPosZ'))
            if all(math.isfinite(v) for v in values) and 400 <= values[2] <= 5000:
                houses.append(values)
        instance = cls(heightfield,road[128:],houses,[])
        scene = read_scene(folder/'ENTITYSTATUSINPXSCENE.XML', 'EntityStatusInPxScene')
        doors = []
        for row in scene.iter('mTable'):
            switch = row.find('mSwitcherStatus')
            if switch is None or switch.get('mType') != 'EStatus_REVERSIBLE' or switch.get('mSwitcherType') != 'ESwitcher_DOOR':
                continue
            x,y,z = (float(row.get(k)) for k in ('mPosX','mPosY','mPosZ'))
            nearby = [house for house in instance.near_houses(x,y) if math.hypot(x-house[0],y-house[1]) <= house[2]+100
                      and abs(z-house[3]) <= 400]
            if not nearby:
                continue
            house = min(nearby, key=lambda h: math.hypot(x-h[0],y-h[1]))
            dx,dy = house[0]-x, house[1]-y
            length = math.hypot(dx,dy)
            if length < 100 or not 6500 <= z <= 60000:
                continue
            doors.append((x,y,z,dx/length,dy/length,max(120,min(450,length*1.2))))
        if not houses or not doors:
            raise ValueError('No residential first-floor entrance candidates')
        instance.doors = doors
        return instance

    def height_at(self, x, y):
        return self.heightfield.height_at(x,y)

    def is_road(self, x, y):
        if not 0 <= x < 409600 or not 0 <= y < 409600:
            return False
        return self.road[(int(y)//200*2048+int(x)//200)*4+3] >= 128

    def clear_ground(self, x, y, minimum=6500):
        heights = [self.height_at(x+dx,y+dy) for dx,dy in ((0,0),(200,0),(-200,0),(0,200),(0,-200))]
        if any(v is None or not math.isfinite(v) or v < minimum for v in heights):
            return None
        return heights[0] if max(heights)-min(heights) <= 160 else None

    def landmark_yards(self, position):
        x,y = position[0]/100,position[1]/100
        return tuple(yard for yards in LANDMARK_YARDS.values() for yard in yards
                     if math.hypot(x-yard[0],y-yard[1]) <= yard[2]+45)

    def landmark_loot_spot(self, position, rng, yards, occupied, visibility):
        x,y = position[:2]
        for search in range(32):
            low,high = (450,5500) if search < 20 else (5500,9000)
            angle,distance = rng.uniform(0,math.tau),rng.uniform(low,high)
            px,py = round(x+distance*math.cos(angle)),round(y+distance*math.sin(angle))
            if not any(math.hypot(px/100-a,py/100-b)<=radius for a,b,radius in yards):
                continue
            if self.is_road(px,py) or any(math.hypot(px-a,py-b)<650 for a,b in occupied):
                continue
            if any(math.hypot(px-h[0],py-h[1])<h[2]+150 for h in self.near_houses(px,py)):
                continue
            # The dry, flat quays in this map are at 6493 cm.
            height = self.clear_ground(px,py,minimum=6490)
            if height is None:
                continue
            if visibility is not None and not visibility.clear((px,py,height+90),(px,py,height+185),75):
                continue
            return px,py,round(height)+10
        return None

    def by_housing(self, x, y):
        distance = min((math.hypot(x-h[0],y-h[1])-h[2] for h in self.near_houses(x,y)),default=math.inf)
        return 200 <= distance <= 8500

    def automatic_vehicle_spot(self, position, rng, occupied, cars, separation):
        origin = position[:2]
        candidates = sorted(self.roadside(position),key=lambda p: math.dist(origin,p[:2]))
        viable = []
        for spot in candidates:
            distance = math.dist(origin,spot[:2])
            if distance > 25000:
                break
            if (distance >= 2000 and all(math.dist(spot[:2],car)>=separation for car in cars)
                    and all(math.dist(spot[:2],point)>=600 for point in occupied)
                    and self.by_housing(*spot[:2])):
                viable.append(spot)
                if len(viable) == 24:
                    break
        return rng.choice(viable) if viable else None

    def roadside(self, position):
        key = int(position[0])//20000, int(position[1])//20000
        if key in self.road_cache:
            return self.road_cache[key]
        if self.road_executor is not None:
            # Retire finished work even when the player has left its region.
            # Only this thread publishes caches; workers read immutable map data.
            for pending, job in list(self.road_jobs.items()):
                if job.done():
                    try:self._cache_road(pending,job.result())
                    except Exception as error:
                        self.road_failures[pending]=type(error).__name__
                        if len(self.road_failures)>32:self.road_failures.pop(next(iter(self.road_failures)))
                    del self.road_jobs[pending]
            if key in self.road_cache:return self.road_cache[key]
            if key not in self.road_jobs and key not in self.road_failures and len(self.road_jobs)<4:
                self.road_jobs[key]=self.road_executor.submit(self._roadside_candidates,key)
            return []
        return self._cache_road(key,self._roadside_candidates(key))

    def enable_background_roads(self):
        if self.road_executor is None:
            from concurrent.futures import ThreadPoolExecutor
            self.road_executor=ThreadPoolExecutor(max_workers=1,thread_name_prefix='road-placement')

    def prefetch_roads(self, position):
        if self.road_executor is not None:
            self.roadside(position)

    def close(self):
        if self.road_executor is not None:self.road_executor.shutdown(wait=False,cancel_futures=True)

    def _cache_road(self,key,result):
        if len(self.road_cache)>=32:self.road_cache.pop(next(iter(self.road_cache)))
        self.road_cache[key]=result
        return result

    def _roadside_candidates(self,key):
        cx,cy = key[0]*20000+10000,key[1]*20000+10000
        candidates = set()
        for row in range(max(4,(cy-45000)//200),min(2044,(cy+45000)//200),2):
            if self.road_executor is not None and row%16==0:time.sleep(0)
            for col in range(max(4,(cx-45000)//200),min(2044,(cx+45000)//200),2):
                x,y = col*200+100,row*200+100
                if not self.is_road(x,y):
                    continue
                for dx,dy in ((1,0),(-1,0),(0,1),(0,-1)):
                    for step in range(1,9):
                        if not self.is_road(x+dx*step*200,y+dy*step*200):
                            px,py = x+dx*(step+1)*200,y+dy*(step+1)*200
                            if self.is_road(px,py):
                                break
                            height = self.clear_ground(px,py,minimum=6490)
                            if height is not None and not any(math.hypot(px-h[0],py-h[1]) < h[2]+200 for h in self.near_houses(px,py)):
                                candidates.add((px,py,round(height)+100))
                            break
        return sorted(candidates)

    def loot_placer(self, position, *, nearby_first=4, accept=None, sample_floors=True):
        x,y,_ = position
        distance = lambda p: math.hypot(p[0]-x,p[1]-y)
        floors = []
        if self.indoor_floors is not None:
            houses = self.loot_houses(position)
            floors = (self.indoor_floors.nearby(position,houses) if sample_floors
                      else self.indoor_floors.nearby(position,houses,sample=False))
        doors = [door for door in sorted(self.doors,key=distance)[:32] if distance(door)<=35000]
        nearby = sorted([(point,False) for point in floors]+[(door,True) for door in doors],
                        key=lambda choice: distance(choice[0]))
        placed = 0

        def place(rng, occupied):
            nonlocal placed
            choices = nearby
            if placed >= nearby_first:
                floor_choices = [(point,False) for point in floors]
                door_choices = [(door,True) for door in doors]
                rng.shuffle(floor_choices)
                rng.shuffle(door_choices)
                choices = floor_choices+door_choices
            for point,entrance in choices:
                if entrance:
                    px,py,z,dx,dy=point[:5]
                    inward = rng.uniform(90,point[5] if len(point)>5 else 220)
                    side = rng.uniform(-60,60)
                    spot = (round(px+dx*inward-dy*side),round(py+dy*inward+dx*side),round(z)+10)
                else:
                    spot = point
                separation = 120 if entrance else 150
                if ((accept is None or accept(spot))
                        and all(math.hypot(spot[0]-a,spot[1]-b)>=separation for a,b in occupied)):
                    placed += 1
                    return spot
            return None
        return place

    def spawn_spot(self, position, rng, kind, occupied):
        x,y,_ = position
        if kind == 'loot':
            return self.loot_placer(position,nearby_first=0)(rng,occupied)
        if kind == 'peer':
            # The verified ground-entry point sits beside low coastal terrain:
            # its original 8..25 m search has no dry candidates. Widen only
            # after nearer searches fail, retaining the same ground checks.
            for low,high in ((800,2500),(2500,6000),(6000,9000),(9000,12000)):
                for _ in range(64):
                    angle,distance = rng.uniform(0,math.tau),rng.uniform(low,high)
                    px,py = round(x+distance*math.cos(angle)),round(y+distance*math.sin(angle))
                    height = self.peer_walkable(px,py)
                    if height is not None and all(math.hypot(px-a,py-b) >= 300 for a,b in occupied):
                        return px,py,round(height)+5
            return None
        candidates = [p for p in self.roadside(position) if
                      (600 if kind == 'peer' else 2000) <= math.hypot(p[0]-x,p[1]-y) <= 35000
                      and all(math.hypot(p[0]-a,p[1]-b) >= 600 for a,b in occupied)]
        candidates.sort(key=lambda p:math.hypot(p[0]-x,p[1]-y))
        if not candidates:
            return None
        spot = rng.choice(candidates[:12 if kind == 'peer' else 48])
        return (spot[0],spot[1],spot[2]-95) if kind == 'peer' else spot

    def peer_walkable(self, x, y):
        if any(math.hypot(x-h[0],y-h[1]) < h[2]+100 for h in self.near_houses(x,y)):
            return None
        return self.clear_ground(x,y)
