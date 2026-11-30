"""Apply validated control commands on the game session's owning thread."""
import json
import struct
import math
import random
import time

from offline_control import WEATHER_NAMES, WEAPON_NAMES, BOT_MODE_NAMES, validate_command
from offline_environment import environment_clock, environment_weather
from offline_gameplay import OfflineGameplay, TYPED_VEHICLE_UID
from offline_bots import BotRoster
from offline_ground_loot import MAX_GROUND_STACKS
from offline_inventory import Item
from offline_weapons import WEAPONS
from offline_vehicles import LAND_VEHICLES, SPAWNABLE_LAND_VEHICLES, UNAVAILABLE_LAND_VEHICLES
from offline_items import EXTRA_ITEMS
import offline_world_state


def vehicle_spawn(template, uid, position, config=101):
    """Clone a locally prepared, original-codec-validated Jeep spawn body."""
    if not 40 <= len(template) <= 65536:
        raise ValueError('吉普车样本长度无效')
    size = struct.unpack_from('>I', template, 8)[0]
    start = 12 + size
    if not 1 <= size <= 128 or len(template) < start + 24 or template[start - 1] != 0:
        raise ValueError('吉普车样本名称边界无效')
    if struct.unpack_from('>I', template, start)[0] != 101:
        raise ValueError('载具样本必须是 config 101 吉普车')
    if config not in SPAWNABLE_LAND_VEHICLES:
        raise ValueError(UNAVAILABLE_LAND_VEHICLES.get(config,'不支持的地面载具'))
    if len(position) != 3 or any(type(v) is not int or abs(v) >= 2_000_000 for v in position):
        raise ValueError('载具坐标越界')
    body = bytearray(template)
    struct.pack_into('>Q', body, 0, uid)
    struct.pack_into('>I', body, start, config)
    struct.pack_into('>I', body, start + 8, LAND_VEHICLES[config].hp)
    struct.pack_into('>3i', body, start + 12, *position)
    return bytes(body)


class ControlSession:
    EXIT_RETRY_WINDOW = 2.0
    EXIT_RETRY_INTERVAL = .15
    VEHICLE_HORN = 0x20

    def __init__(self, gameplay=None, vehicle_template=None,client_boarding=False,exit_visibility=None,*,clock_enabled=False,initial_hour=None):
        self.gameplay = gameplay
        self.vehicle_template = vehicle_template
        self.vehicles = {}
        self.bot_drivers = {}
        self.next_vehicle_uid=TYPED_VEHICLE_UID+0x1000
        self.peer_positions = {}
        self.bot_ai=None
        self.round_result=None
        self.zones=None
        self.supplies=None
        self.active_vehicle = None
        self.active_vehicle_speed = 0.
        self.horn_down = False
        self.client_boarding=client_boarding
        self.last_board_event=None
        self.exit_visibility=exit_visibility
        self.entry_side=None
        self.recent_exit=None
        self.last_exit_event=None
        self.vehicle_impacts=None
        self.weather_id = None
        self.clock_enabled = clock_enabled
        self.hour = initial_hour
        self.clock_synced = False
        self.placement_map = None
        self.placement_random = random.Random()
        if vehicle_template is not None:
            vehicle_spawn(vehicle_template, TYPED_VEHICLE_UID, (0, 0, 0))

    def snapshot(self):
        game = self.gameplay
        now=time.monotonic()
        bots=self.bot_ai.bots if self.bot_ai else None
        peers=list(bots.active_actors() if bots else self.peer_positions.items())
        if game is not None and bots and bots.streamed:
            peers.sort(key=lambda row:math.dist(row[1]['position'][:2],game.player_position[:2]))
        position_ready=bool(game and (not game.require_self_position_for_drop or game.has_fresh_self_position()
                            or game.seated and self.active_vehicle is not None))
        return dict(connected=True, ready=bool(game and game.actor_ready and (not game.vitals_enabled or game.vitals.current>0)),
                    seated=bool(game and game.seated),
                    position=list(game.player_position) if game and game.actor_ready and position_ready else None,
                    weather_id=self.weather_id,
                    clock_enabled=self.clock_enabled, hour=self.hour, clock_synced=self.clock_synced,
                    ground_items=len(game.ground_loot.stacks) if game and game.ground_loot else 0,
                    weapons_enabled=bool(game and game.ground_loot),
                    vehicles_enabled=bool(game and self.vehicle_template),
                    bots_enabled=self.bot_ai is not None,
                    bot_mode=self.bot_ai.mode if self.bot_ai else None,
                    bot_damage=self.bot_ai.bullet_damage if self.bot_ai else None,
                    bot_rival_damage=self.bot_ai.rival_damage if self.bot_ai else None,
                    bot_accuracy=self.bot_ai.accuracy if self.bot_ai else None,
                    bots_total=bots.count if bots else 0,
                    bots_alive=sum(hp.current>0 for hp in bots.vitals.values()) if bots else 0,
                    round_state=self.round_result.state if self.round_result else None,
                    round_placement=self.round_result.placement if self.round_result else None,
                    round_size=self.round_result.size if self.round_result else None,
                    zone_countdown=self.zones.countdown(now) if self.zones else None,
                    supply_drop=self.supplies.status(now) if self.supplies else None,
                    vehicles=[dict(uid=str(uid), name=LAND_VEHICLES[car.vehicle_config].name, position=list(car.vehicle_position),
                                   seated=car.seated) for uid, car in self.vehicles.items()],
                    peers=[dict(name=BotRoster.name_for(uid),position=list(actor['position']),
                                teammate=bots.same_team(uid,game.actor_uid) if bots else False,
                                team=bots.squads.teams[uid] if bots and bots.squads else None,
                                hp=self.bot_ai.bots.vitals[uid].current if self.bot_ai else None,
                                phase='descending' if actor.get('airborne') else
                                self.bot_ai.brains[uid].phase if self.bot_ai and uid in self.bot_ai.brains else 'preparing')
                           for uid,actor in peers[:4]])

    def execute(self, command):
        command = validate_command({k: v for k, v in command.items() if k != 'id'})
        game = self.gameplay
        if command['action']=='bot_settings':
            if self.bot_ai is None:raise ValueError('当前入口未启用人机')
            self.bot_ai.bullet_damage=command['damage']
            if 'rival_damage' in command:
                self.bot_ai.rival_damage=command['rival_damage']
            self.bot_ai.accuracy=command['accuracy']
            return [], (f"对玩家 {self.bot_ai.bullet_damage} 点，人机互打 {self.bot_ai.rival_damage} 点，"
                        f"准度 {self.bot_ai.accuracy}")
        if command['action'] == 'time':
            if not self.clock_enabled:raise ValueError('当前入口未同步游戏时钟')
            hour=command['hour']
            self.hour=hour
            if (game is not None and game.actor_ready
                    and (not game.vitals_enabled or game.vitals.current)
                    and not self.clock_synced):
                packet=environment_clock(hour)
                self.clock_synced=True
                return [packet], f'已将游戏时间设为 {hour:02d}:00'
            if self.clock_synced:
                return [], f'已预约下一局时间 {hour:02d}:00（泰服时钟每局仅同步一次，本局已锁定，下一局生效）'
            return [], f'已将开局时间设为 {hour:02d}:00，进入对局后自动生效'
        if game is None or not game.actor_ready:
            raise ValueError('等待角色进入地图')
        if game.vitals_enabled and not game.vitals.current:
            raise ValueError('角色已死亡，当前回合不能继续操作')
        if command['action']=='bots':
            if self.bot_ai is None:raise ValueError('当前入口未启用机器人')
            mode=command['mode']
            return self.bot_ai.set_mode(self.bot_ai.MODES[mode]),'机器人模式：'+BOT_MODE_NAMES[mode]
        if command['action'] == 'weather':
            self.weather_id = command['weather_id']
            return [environment_weather(self.weather_id, command['transition'])], f"已发送{WEATHER_NAMES[self.weather_id]}，过渡 {command['transition']} 秒"
        if game.seated or game.opening_glider is not None and game.opening_glider.seated:
            raise ValueError('请先离开载具')
        if game.deployment_phase not in ('ground', 'landed'):
            raise ValueError('请在地面刷新物品')
        if game.require_self_position_for_drop and not game.has_fresh_self_position():
            raise ValueError('当前位置尚未同步，暂缓刷新物品和车辆')
        x, y, z = game.player_position
        distance = command['distance'] * 100
        if command['action']=='item':
            world=game.ground_loot
            if world is None or not world.announced:
                raise ValueError('地面物品功能尚未就绪')
            spec=EXTRA_ITEMS[command['template']]
            previous=json.dumps(offline_world_state.snapshot(game.inventory,world,game.magazine,game.selected_slot))
            announced=world.announced
            try:
                stack=world.add(Item(spec.kind,command['template'],game.inventory.next_uid,command['count']),
                                (x+distance,y,z))
                game.inventory.next_uid+=1
                game.save_state()
            except (OSError,ValueError):
                game.inventory,game.ground_loot,game.magazine,game.selected_slot=offline_world_state.restore(json.loads(previous))
                game.ground_loot.announced=announced
                game.reserve=game.inventory.reserve
                raise
            return [stack.spawn()],f'已发送{spec.name} × {command["count"]}'
        if command['action'] == 'weapon':
            if game.ground_loot is None or not game.ground_loot.announced:
                raise ValueError('地面物品功能尚未就绪')
            count, ammo = command['count'], command['ammo']
            if len(game.ground_loot.stacks) + count + bool(ammo) > MAX_GROUND_STACKS:
                raise ValueError('地面物品已达上限，请先拾取已有物品')
            previous = game.state_payload()
            announced = game.ground_loot.announced
            replies = []
            spec = WEAPONS[command['template']]
            try:
                for index in range(count):
                    stack = game.ground_loot.add(Item(spec.kind, command['template'], game.inventory.next_uid, 1),
                                                (x + distance, y + index * 100, z), spec.capacity)
                    game.inventory.next_uid += 1
                    replies.append(stack.spawn())
                if ammo:
                    stack = game.ground_loot.add(Item(3, spec.ammunition, game.inventory.next_uid, ammo),
                                                (x + distance, y - 100, z))
                    game.inventory.next_uid += 1
                    replies.append(stack.spawn())
                game.save_state()
            except (OSError, ValueError):
                game.inventory, game.ground_loot, game.magazine, game.selected_slot = offline_world_state.restore(json.loads(previous))
                game.ground_loot.announced = announced
                game.reserve = game.inventory.reserve
                raise
            return replies, f"已发送 {count} 把 {WEAPON_NAMES[command['template']]} 与 {ammo} 发弹药，距角色 {command['distance']} 米"
        if self.placement_map is not None:
            spot = self.find_vehicle_spot(game.player_position, distance)
            if spot is None:
                spot = self.placement_map.spawn_spot(game.player_position,self.placement_random,'vehicle',
                    [car.vehicle_position[:2] for car in self.vehicles.values()])
            if spot is None:
                raise ValueError('附近没有合适的空地或道路可以刷新车辆')
            replies=self.spawn_vehicle(spot,command['config'])
            actual=round(math.dist(game.player_position[:2],spot[:2])/100)
            return replies,f'已在附近刷新{LAND_VEHICLES[command["config"]].name}，距角色约 {actual} 米；X {spot[0]/100:.1f}，Y {spot[1]/100:.1f}'
        replies = self.spawn_vehicle((x + distance, y, z + 100),command['config'])
        return replies, f"已发送{LAND_VEHICLES[command['config']].name}，距角色 {command['distance']} 米"

    def find_vehicle_spot(self, position, distance):
        terrain = self.placement_map
        visibility = self.exit_visibility
        if terrain is None or not hasattr(terrain, 'height_at'):
            return None
        px, py, pz = position
        width = getattr(terrain, 'width', 409600)
        occupied = [car.vehicle_position[:2] for car in self.vehicles.values()]
        rings = []
        for delta in (0, 150, -150, 350, 600, 900, 1300, 1800, 2500, 3500, 5000):
            radius = max(450, distance + delta)
            if radius not in rings:
                rings.append(radius)
        near_houses = getattr(terrain, 'near_houses', None)
        for max_slope in (160, 260):
            for radius in rings:
                best = None
                for index in range(16):
                    angle = index * math.tau / 16
                    cx = round(px + radius * math.cos(angle))
                    cy = round(py + radius * math.sin(angle))
                    if not (400 <= cx <= width - 400 and 400 <= cy <= width - 400):
                        continue
                    if any(math.hypot(cx - ox, cy - oy) < 480 for ox, oy in occupied):
                        continue
                    heights = [terrain.height_at(cx + dx, cy + dy)
                               for dx, dy in ((0, 0), (200, 0), (-200, 0), (0, 200), (0, -200))]
                    if any(v is None or not math.isfinite(v) or v < 6490 for v in heights):
                        continue
                    slope = max(heights) - min(heights)
                    if slope > max_slope:
                        continue
                    floor = heights[0]
                    if visibility is not None:
                        if not (visibility.clear((cx, cy, floor + 45), (cx, cy, floor + 340), padding=80)
                                and visibility.clear((cx - 130, cy, floor + 90), (cx + 130, cy, floor + 90), padding=55)
                                and visibility.clear((cx, cy - 130, floor + 90), (cx, cy + 130, floor + 90), padding=55)
                                and visibility.clear((cx - 130, cy, floor + 170), (cx + 130, cy, floor + 170), padding=55)
                                and visibility.clear((cx, cy - 130, floor + 170), (cx, cy + 170, floor + 170), padding=55)):
                            continue
                        los = visibility.clear((px, py, pz + 120), (cx, cy, floor + 120), padding=20)
                    else:
                        if near_houses is not None and any(
                                math.hypot(cx - h[0], cy - h[1]) < h[2] + 200 for h in near_houses(cx, cy)):
                            continue
                        los = True
                    score = (0 if los else 1, abs(floor - pz), slope, abs(math.hypot(cx - px, cy - py) - distance))
                    if best is None or score < best[0]:
                        best = (score, (cx, cy, round(floor) + 100))
                if best is not None:
                    return best[1]
        return None

    def spawn_vehicle(self, position,config=101):
        """Shared allocator/routing for manually and automatically placed Jeeps."""
        game = self.gameplay
        if self.vehicle_template is None:
            raise ValueError('此入口未提供吉普车样本')
        if len(self.vehicles) >= 16:
            raise ValueError('本轮最多刷新 16 辆吉普车')
        uid = self.next_vehicle_uid
        if uid>=2**64:
            raise ValueError('载具实体编号已用尽')
        body = vehicle_spawn(self.vehicle_template, uid, position,config)
        car = OfflineGameplay(actor_uid=game.actor_uid, vehicle_uid=uid, initialize_vehicle=True,vehicle_config=config)
        car.player_position, car.actor_ready = game.player_position, True
        car.observe_spawn(0x654b, body)
        self.vehicles[uid] = car
        self.next_vehicle_uid+=1
        return [(0x654b, body)] + car.initialize_vehicle_once()

    def find_exit(self,car,angle=None):
        visibility=self.exit_visibility
        if visibility is None:return None
        x,y,z=car.vehicle_position
        if angle is None:
            angle = self.entry_side if self.entry_side is not None else 0.
        # Check the side used to enter first, then other sides of the parked car.
        for radius in (270,350):
            for offset in (0,1,-1,2,-2,3,-3,4):
                heading=angle+offset*math.pi/4
                px,py=round(x+radius*math.cos(heading)),round(y+radius*math.sin(heading))
                floor=visibility.terrain.height_at(px,py)
                if floor is None or not math.isfinite(floor) or not z-220<=floor<=z+65:continue
                if visibility.clear((px,py,floor+40),(px,py,floor+165),padding=35):
                    return px,py,round(floor)+15
        return None

    def handle(self, message, body):
        """Return None to defer to existing gameplay, or replies for a panel car."""
        game = self.gameplay
        self.last_board_event=None
        self.last_exit_event=None
        if not game:
            return None
        if message==0x6541 and game.vitals_enabled and not game.vitals.current:
            return []
        if message==0x6543 and not game.seated and len(body) in (1,9) and self.recent_exit:
            until,next_reply,uid,replies=self.recent_exit
            now=time.monotonic()
            if now<=until:
                if now<next_reply:
                    return []
                self.recent_exit=(until,now+self.EXIT_RETRY_INTERVAL,uid,replies)
                self.last_exit_event=dict(uid=hex(uid),retry=True)
                return list(replies)
            self.recent_exit=None
        car = None
        if message in (0x6541, 0x6549) and len(body) >= 8:
            car = self.vehicles.get(struct.unpack_from('>Q', body)[0])
        elif message == 0x6572 and len(body) >= 13:
            car = self.vehicles.get(struct.unpack_from('>Q', body, 5)[0])
        elif message in (0x6543, 0x6547):
            car = self.vehicles.get(self.active_vehicle)
        if car is None:
            return None
        if message == 0x6541 and game.seated:
            return []
        if car.vehicle_uid in self.bot_drivers:
            if message == 0x6541 and len(body) in (12, 20):
                seat = struct.unpack_from('>I', body, 8)[0] or 1
                return [car.board_notice(game.actor_uid, seat, error=1)]
            return []
        car.player_position = game.player_position
        was_driving = self.active_vehicle==car.vehicle_uid and car.seated and car.seat==1
        driving=self.bot_ai.driving if self.bot_ai is not None else None
        if (message==0x6547 and driving is not None and car.seated
                and car.valid_length(body,4)):
            destination=struct.unpack_from('>I',body)[0]
            if destination in driving.occupied_seats(car):
                return [(0x6548,struct.pack('>QQIII',car.vehicle_uid,game.actor_uid,
                                          car.seat,destination,1))]
        if message==0x6541 and self.client_boarding and len(body) in (12,20):
            seat=struct.unpack_from('>I',body,8)[0] or 1
            ready=(game.actor_ready and game.deployment_phase in ('ground','landed')
                   and car.vehicle_announced and car.vehicle_initialized
                   and 1<=seat<=LAND_VEHICLES[car.vehicle_config].seats)
            # The original request carries only vehicle UID and seat, no
            # current actor position. In this opt-in single-player policy,
            # accept the local client's selected, loaded generated vehicle.
            # Do not turn a stale walking keyframe into an invented position.
            self.last_board_event=dict(uid=hex(car.vehicle_uid),config=car.vehicle_config,
                accepted=ready,last_keyframe_distance_cm=round(math.dist(game.player_position,car.vehicle_position)))
            replies = car.board(seat) if ready else [car.board_notice(game.actor_uid, seat, error=1)]
        elif message==0x6543 and car.seated and len(body) in (1,9):
            position=self.find_exit(car)
            replies=car.leave(position=position)
            now=time.monotonic()
            self.recent_exit=(now+self.EXIT_RETRY_WINDOW,now+self.EXIT_RETRY_INTERVAL,
                              car.vehicle_uid,tuple(replies))
            self.last_exit_event=dict(uid=hex(car.vehicle_uid),position=car.player_position,
                                      clear_ground=position is not None,retry=False)
        else:
            replies = car.handle(message, body)
        if message==0x6572 and was_driving and replies and car.valid_length(body,14):
            # Captured Thai horn presses toggle bit 0x20 in the native input byte.
            honked=bool(body[13]&self.VEHICLE_HORN)
            if (honked and not self.horn_down and driving is not None
                    and self.bot_ai.mode=='combat' and self.bot_ai.squads is not None
                    and game.vitals.current):
                driving.summon_passengers(car,time.monotonic())
            self.horn_down=honked
        if car.seated:
            if message==0x6541:
                self.recent_exit=None
                self.horn_down=False
                self.active_vehicle_speed=0.
                dx,dy=(a-b for a,b in zip(game.player_position[:2],car.vehicle_position[:2]))
                self.entry_side=math.atan2(dy,dx) if 100<=math.hypot(dx,dy)<=500 else None
            elif message==0x6547 and car.seat!=1:
                self.horn_down=False
            game.pickup_drop_anchor=None
            self.active_vehicle = car.vehicle_uid
            game.seated, game.seat = True, car.seat
            game.map_vehicle_config = car.vehicle_config
            game.vehicle_position = car.vehicle_position
            game.player_position = car.vehicle_position
        elif self.active_vehicle == car.vehicle_uid:
            self.active_vehicle = None
            self.active_vehicle_speed=0.
            self.horn_down=False
            game.seated, game.seat = False, 0
            game.player_position = car.player_position
            game.self_position,game.self_position_at=None,None
            if driving is not None:
                # Rebase and detach remote passengers while the client still
                # owns the car, before its own get-off and ownership release.
                replies[:0]=driving.sync_passengers(time.monotonic())
        if message==0x6549 and was_driving and car.valid_length(body,61):
            position=struct.unpack_from('>3i',body,13)
            velocity=struct.unpack_from('>3f',body,26)
            if position==car.vehicle_position and all(math.isfinite(v) for v in velocity):
                self.active_vehicle_speed=math.hypot(*velocity)
                if self.vehicle_impacts is not None:
                    replies.extend(self.vehicle_impacts.move(car.vehicle_uid,car.vehicle_config,position,
                                                              velocity,time.monotonic()))
        if self.vehicle_impacts is not None:
            if message in (0x6541,0x6543,0x6547) and (not was_driving or not car.seated or car.seat!=1):
                self.vehicle_impacts.reset()
        return replies
