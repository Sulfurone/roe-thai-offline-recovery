"""Experimental local bot perception/chase/short-burst state machine.

Visibility uses conservative static spheres and terrain, not full original
physics/navigation. Aim/cadence/damage are local prototype rules, not recovered
original server AI. This is separate from the passive rendering probe.
"""
from collections import deque
from dataclasses import dataclass, field, replace
import math
import random
import struct
import time

from offline_bots import MOTION_FLOAT, MOTION_STAND, MOTION_SWIM, PEER_TICK_MS, peer_clock, peer_locomotion
from offline_combat import CROUCH_MAX_HEIGHT,death_packet,hit_feedback
from offline_peer_messages import ACTOR_DOWNED, ACTOR_RESCUE, actor_status, peer_equipment, peer_facing, peer_fire
from offline_armour import absorb_bullet,local_region
from offline_bot_driving import BotDriving, DRIVE_MIN_DISTANCE
from offline_bot_inventory import BotInventory
from offline_bot_navigation import LocalDetour, ZoneNavigation, foot_surface, is_swimming
from offline_inventory import WEAPON_TEMPLATE
from offline_items import SPAWNABLE_EXTRA_ITEMS
from offline_medicine import MEDICINES
from offline_throwables import throw_effect
from offline_visibility import StaticVisibility
from offline_weapons import GROUND_WEAPON_WEIGHTS, WEAPONS, magazine_capacity

BOT_COMBAT_RESERVE=120
SMOKE_GRENADE = 50002
SMOKE_RADIUS = 600
SMOKE_DURATION = 15.
SMOKE_CONTACT_RANGE = 350
SMOKE_AIM_ERROR_DEGREES = 65
SMOKE_COVER_OFFSET = 380
SMOKE_FLIGHT_SECONDS = .9
SMOKE_THROW_DISTANCE = 1400


@dataclass(frozen=True)
class BotLoadout:
    primary:int
    secondary:int
    supplies:tuple


def bot_loadouts(bots,seed):
    rng=random.Random(f'{seed}:bot-loadouts')
    long_guns=tuple(template for template in GROUND_WEAPON_WEIGHTS if WEAPONS[template].kind==1)
    automatic=tuple(template for template in long_guns if template//100 in (102,103))
    if bots.streamed:
        # Include SMG-led kits to keep enough distinct pairs for a full
        # roster after removing the two airdrop-only guns.
        pairs=[(gun,other) for gun in automatic for other in long_guns
               if other not in automatic or gun<other]
    else:
        pairs=[(WEAPON_TEMPLATE,other) for other in long_guns if other!=WEAPON_TEMPLATE]
    weights=[GROUND_WEAPON_WEIGHTS[first]*GROUND_WEAPON_WEIGHTS[second] for first,second in pairs]
    extras=SPAWNABLE_EXTRA_ITEMS
    gear=[tuple(template for template,spec in extras.items() if spec.slot==slot) for slot in (10,11,12)]
    medicine=tuple(template for template,spec in extras.items() if spec.kind==7)
    throwables=tuple(template for template,spec in extras.items() if spec.kind==5)
    loadouts={}
    for index in range(bots.count):
        selection=rng.choices(range(len(pairs)),weights=weights)[0]
        primary,secondary=pairs.pop(selection)
        weights.pop(selection)
        if bots.streamed and primary//100==secondary//100 and rng.randrange(2):
            primary,secondary=secondary,primary
        first,second=WEAPONS[primary],WEAPONS[secondary]
        supplies={first.ammunition:rng.randint(24,48)}
        supplies[second.ammunition]=supplies.get(second.ammunition,0)+second.capacity*rng.randint(2,4)
        supplies.update((template,rng.randint(1,2)) for template in throwables)
        for template in rng.sample(medicine,2):
            supplies[template]=rng.randint(3,8) if template==70001 else rng.randint(1,2)
        # Keep the level-one to level-two ratio and reduce level-three odds.
        supplies.update((rng.choices(group,weights=(20,12,1))[0],1) for group in gear)
        loadouts[bots.FIRST_UID+index]=BotLoadout(primary,secondary,tuple(supplies.items()))
    return loadouts


@dataclass
class Brain:
    uid:int
    created:float
    weapon_uid:int
    magazine:int=30
    reserve:int=BOT_COMBAT_RESERVE
    phase:str='preparing'
    deadline:float=0
    target:tuple|None=None
    contact_at:float=0
    equipped:bool=False
    last_known:tuple|None=None
    firing:tuple|None=None
    stop_at:float=0
    reload_at:float=0
    sense_at:float=0
    visible:bool=False
    opponent:int|None=None
    rival_at:float=0
    offscreen_update:float|None=None
    patrol_waypoint:int=0
    search_step:int=-1
    search_heading:float=0
    contact_phase:str='search'
    heard_at:float=-math.inf
    activation:int=0
    peer_retry:int=0
    facing_at:float=0
    weapon:int=WEAPON_TEMPLATE
    kit:BotInventory|None=None
    observed_hp:int=1000
    hurt_at:float=-math.inf
    heal_at:float=0
    medicine:int=0
    cover:tuple|None=None
    cover_at:float=0
    loot_entity:int|None=None
    loot_at:float=0
    loot_until:float=0
    loot_avoid:dict=field(default_factory=dict)
    route:list=field(default_factory=list)
    route_goal:tuple|None=None
    route_retry_at:float=0.
    route_progress:float=0.
    route_progress_at:float=0.
    route_used_at:float=-math.inf
    blocked_zone_edges:set=field(default_factory=set)
    zone_progress_distance:float=math.inf
    zone_progress_at:float=0.


@dataclass
class RescueSmoke:
    knocked_at: float
    lands_at: float
    expires_at: float
    position: tuple
    owner: int
    serial: int
    detonated: bool = False


class BotAI:
    ACTIVE_SLICE_SECONDS=.012
    REMOTE_ZONE_SLICE_SECONDS=.007
    REMOTE_ZONE_BATCH=16
    VEHICLE_SLICE_SECONDS=.006
    DISTANT_MOTION_BATCH=4
    ROUTE_GOAL_DRIFT=1400
    ROUTE_STALL_SECONDS=.75
    ROUTE_SEARCH_SECONDS=.004
    DETAIL_RANGE=17000
    DETAIL_LIMIT=8
    MOTION_LEAD_TICKS=6
    WARMUP=5.
    EQUIP_DELAY=1.
    AIM_SECONDS=.55
    FIRE_INTERVAL=.65
    MAX_SIMULTANEOUS_SHOOTERS=2
    RELOAD_SECONDS=3.
    DETECT_DISTANCE=14000
    FIRE_DISTANCE=11000
    PLAYER_SEARCH_RANGE=40000
    PLAYER_SEARCH_CELL=3200
    PLAYER_SEARCH_REFRESH=3.
    OFFSCREEN_SEARCH_LIMIT=4
    IMMEDIATE_RIVAL_DISTANCE=3500
    WALK_SPEED=220
    RUN_SPEED=720  # Original standing sprint speed from the client's movement reports.
    SWIM_SPEED=260
    RUN_DISTANCE=600
    ARRIVAL_DISTANCE=100
    PATROL_RADIUS=1200
    PATROL_WAYPOINTS=8
    DAMAGE=120
    ACCURACY=50
    RIVAL_DAMAGE = 90
    RIVAL_GRACE = 20.
    RIVAL_DISTANCE = 8000
    RIVAL_INTERVAL = 3.
    ALLY_FIRE_INTERVAL = 1.25
    SHOT_SECONDS=.12
    MEMORY_SECONDS=12.
    SEARCH_RADIUS=425
    SEARCH_ANGLES=(0, math.pi/2, -math.pi/2, math.pi)
    HEAR_DISTANCE=6500
    HEAR_SECONDS=2.
    AIM_ERROR_DEGREES=1.2
    MODES=('target','patrol','combat')

    def __init__(self,game,bots,population,visibility,mode='combat'):
        if mode not in self.MODES:raise ValueError('Unknown bot mode')
        self.game,self.bots,self.population,self.visibility=game,bots,population,visibility
        self.squads=bots.squads
        if self.squads:self.squads.visibility=visibility
        self.squad_move_at=0.
        self.squad_move_cursor=0
        self.mode=mode
        self.bullet_damage=self.DAMAGE
        self.rival_damage=self.RIVAL_DAMAGE
        self.accuracy=self.ACCURACY
        seed=getattr(population,'seed',1)
        self.rng=random.Random(seed)
        self.loadouts=bot_loadouts(bots,seed)
        self.brains={}
        self.previous_tick=None
        self.motion_epoch=None
        self.next_clock=0
        self.last_retries=0
        self.events=[]
        self.shots=deque(maxlen=128)
        self.offscreen_at = 0.
        self.offscreen_cursor = 0
        self.offscreen_search_cursor = 0
        self.offscreen_searchers = {}
        self.player_search_area = None
        self.player_search_at = 0.
        self.active_cursor = 0
        self.actor_updates = {}
        self.zone_update_at = 0.
        self.zone_driver_cursor = 0
        self.distant_motion_cursor = 0
        self.zone_navigation = (ZoneNavigation(population.terrain) if bots.keep_loaded
                                and getattr(population.terrain,'width',0) else None)
        self.detailed = None
        self.navigation_jobs = {}
        self.rescue_smokes = {}
        self.smoke_clouds = []
        self.smoke_serial = 0x80000000
        self.bullet_cover = None
        self.driving = BotDriving(population, bots, visibility) if getattr(population, 'control', None) else None
        bots.external_motion=True
        bots.motion_tick=self.motion_tick
        population.peer_visibility=visibility

    def motion_tick(self,now):
        if self.motion_epoch is None:self.motion_epoch=now
        return 1+max(0,math.floor((now-self.motion_epoch)*1000/PEER_TICK_MS+1e-8))

    def sync_motion_clock(self,now):
        if now<self.next_clock:return None
        self.next_clock=now+5
        return peer_clock(self.motion_tick(now))

    def in_water(self,point):
        return is_swimming(getattr(self.visibility,'terrain',None),point)

    def stop_walking(self,uid,*,crouch=False,publish=False):
        actor=self.bots.actors.get(uid)
        if actor is None or not publish and self.detailed is not None and uid not in self.detailed:return []
        walking=actor.pop('walking',False)
        afloat=self.bots.vitals[uid].current and self.in_water(actor['position'])
        if afloat:crouch=False
        float_transition=afloat and actor.get('swim_motion_action')!=MOTION_FLOAT
        if walking or actor.get('crouched',False)!=crouch or float_transition:
            actor['crouched']=crouch
            actor['sequence']=(actor['sequence']+1)&0xffffffff
            point=actor['position']
            tick=self.motion_tick(self.previous_tick)
            if self.bots.keep_loaded:
                tick=max(tick+1,actor.get('motion_end',tick))
            action=0 if self.bots.vitals[uid].downed else MOTION_FLOAT if afloat else 2 if crouch else MOTION_STAND
            if afloat:actor['swim_motion_action']=MOTION_FLOAT
            return [peer_locomotion(uid,point,point,actor['sequence'],0,actor.get('heading',0),
                                    tick,tick+1,action=action)]
        return []

    def stop(self,brain):
        return self.stop_walking(brain.uid)+self.stop_firing(brain)

    def stop_firing(self,brain):
        if brain.firing is None:return []
        origin,aim=brain.firing
        brain.firing=None
        return [peer_fire(brain.uid,origin,aim,True)]

    def set_mode(self,mode):
        if mode not in self.MODES:raise ValueError('Unknown bot mode')
        if mode==self.mode:return []
        self.mode=mode
        self.shots.clear()
        self.offscreen_searchers.clear()
        replies=[]
        for brain in self.brains.values():
            if self.bots.visible(brain.uid):replies.extend(self.stop(brain))
            brain.phase='waiting';brain.target=brain.last_known=None
            brain.search_step=-1
            brain.visible=False;brain.sense_at=0
            brain.opponent=None
            brain.heal_at=0
            brain.cover=None
            brain.loot_entity=None
            self.clear_route(brain)
        return replies

    def patrol(self,uid,dt):
        actor=self.bots.actors[uid];brain=self.brains[uid]
        origin=actor['origin']
        start=actor['position']
        radius=self.PATROL_RADIUS
        if self.bots.streamed:radius+=200*(uid%5)

        def waypoint():
            angle=math.tau*brain.patrol_waypoint/self.PATROL_WAYPOINTS
            return (origin[0]+radius*math.cos(angle),origin[1]+radius*math.sin(angle),origin[2])

        destination=waypoint()
        if math.dist(start[:2],destination[:2])<self.ARRIVAL_DISTANCE:
            brain.patrol_waypoint=(brain.patrol_waypoint+1)%self.PATROL_WAYPOINTS
            self.clear_route(brain)
            destination=waypoint()
        running=(brain.patrol_waypoint+uid)%2==0 and math.dist(start[:2],destination[:2])>=self.RUN_DISTANCE
        replies=self.walk_towards(uid,destination,dt,speed=self.RUN_SPEED if running else self.WALK_SPEED)
        brain.phase='patrol_run' if running and actor['position']!=start else 'patrol'
        if actor['position']==start and self.route_failed(brain):
            # Try the next patrol point when a complete detour search fails.
            brain.patrol_waypoint=(brain.patrol_waypoint+1)%self.PATROL_WAYPOINTS
            self.clear_route(brain)
        return replies

    def idle(self, uid, dt, zone):
        if zone is None:
            return self.patrol(uid,dt)
        self.brains[uid].phase='zone_hold'
        return self.stop_walking(uid)

    def aim_at(self,origin,target):
        # Sample once per reaction interval, never follow an unseen live target.
        dx,dy=target[0]-origin[0],target[1]-origin[1]
        error=self.AIM_ERROR_DEGREES*2**((self.ACCURACY-self.accuracy)/25)
        yaw=math.radians(self.rng.uniform(-error,error))
        return (origin[0]+dx*math.cos(yaw)-dy*math.sin(yaw),
                origin[1]+dx*math.sin(yaw)+dy*math.cos(yaw),target[2])

    def smoke_aim(self,origin,aim):
        if not any(math.dist(origin,center)<=SMOKE_RADIUS for center,_ in self.smoke_clouds):
            return aim
        dx,dy=aim[0]-origin[0],aim[1]-origin[1]
        yaw=math.radians(self.rng.uniform(-SMOKE_AIM_ERROR_DEGREES,SMOKE_AIM_ERROR_DEGREES))
        pitch=math.radians(self.rng.uniform(-35,35))
        return (origin[0]+dx*math.cos(yaw)-dy*math.sin(yaw),
                origin[1]+dx*math.sin(yaw)+dy*math.cos(yaw),aim[2]+math.hypot(dx,dy)*math.tan(pitch))

    def equipment(self,uid):
        brain=self.brains.get(uid)
        weapon=brain.kit.weapon(brain) if brain and brain.kit else None
        return (peer_equipment(uid,brain.weapon_uid,template=brain.weapon,magazine=brain.magazine,
                               clothing=self.bots.outfits.get(uid,()),parts=weapon.parts if weapon else ())
                if brain else None)

    def face_target(self,brain,target,now):
        actor=self.bots.actors[brain.uid]
        x,y,z=actor['position']
        dx,dy,dz=target[0]-x,target[1]-y,target[2]-z-150
        heading=math.atan2(dy,dx)
        length=math.hypot(dx,dy,dz)
        replies=self.stop_walking(brain.uid)
        actor['heading']=heading
        brain.facing_at=now+.1
        return replies+[peer_facing(brain.uid,heading,dz/length if length else 0)]

    def walk_towards(self,uid,destination,seconds,*,speed=None,arrival=None,now=None):
        actor=self.bots.actors[uid]
        brain=self.brains[uid]
        point=actor['position']
        now=self.previous_tick if now is None else now
        arrival=self.ARRIVAL_DISTANCE if arrival is None else arrival
        if math.dist(point[:2],destination[:2])<arrival:
            self.clear_route(brain)
            return self.stop_walking(uid)
        if (brain.route_goal is None or not self.route_in_use(brain,now)
                or math.dist(destination[:2],brain.route_goal[:2])>self.ROUTE_GOAL_DRIFT):
            self.clear_route(brain)
            brain.route_goal=destination
            brain.route_progress_at=now
        brain.route_used_at=now
        if uid in self.navigation_jobs:
            return self.stop_walking(uid)
        while brain.route and math.dist(point[:2],brain.route[0][:2])<=5:
            brain.route.pop(0)
            if not brain.route:
                brain.route_progress_at=now
        goal=brain.route[0] if brain.route else destination
        dx,dy=goal[0]-point[0],goal[1]-point[1]
        distance=math.hypot(dx,dy)
        angle=math.atan2(dy,dx)
        speed=self.WALK_SPEED if speed is None else speed
        swimming=self.in_water(point)
        if swimming:speed=self.SWIM_SPEED
        step=min(distance,speed*seconds)
        if step<.1:return []
        door_replies=[] if swimming else self.open_door(uid,goal)
        travel=getattr(self.visibility,'travel',self.visibility.walk)
        side=actor.get('detour',1 if not self.bots.streamed or uid%2 else -1)
        attempts=(0,) if brain.route else (0,side*math.pi/4,-side*math.pi/4,side*math.pi/2,-side*math.pi/2)
        for adjustment in attempts:
            end=(point[0]+step*math.cos(angle+adjustment),point[1]+step*math.sin(angle+adjustment),point[2])
            accepted=travel(point,end)
            if accepted is None or accepted==point:continue
            move_speed=speed
            if not swimming and speed>self.SWIM_SPEED and self.in_water(accepted):
                move_speed=self.SWIM_SPEED
                short_step=min(distance,move_speed*seconds)
                end=(point[0]+short_step*math.cos(angle+adjustment),
                     point[1]+short_step*math.sin(angle+adjustment),point[2])
                accepted=travel(point,end)
                if accepted is None or accepted==point:continue
            replies=self.stop_firing(brain)+door_replies+(self.stop_walking(uid) if actor.get('crouched') else [])
            actor['position']=accepted
            if adjustment:actor['detour']=1 if adjustment>0 else -1
            if not brain.route:
                progress=distance-math.dist(accepted[:2],destination[:2])
                brain.route_progress=max(-80.,brain.route_progress+progress)
                if brain.route_progress>=80:
                    brain.route_progress=0.
                    brain.route_progress_at=now
            self.plan_route(brain,accepted,destination,now)
            if not self.is_detailed(uid):
                return replies
            return replies+[self.ground_motion(uid,actor,point,accepted,move_speed)]
        if brain.route:
            brain.route.clear()
            brain.route_progress_at=now-self.ROUTE_STALL_SECONDS
        self.plan_route(brain,point,destination,now)
        return door_replies+self.stop_walking(uid)

    def ground_motion(self,uid,actor,start,end,speed,*,lead=None):
        tick=self.motion_tick(self.previous_tick)
        first=actor.get('motion_end',tick) if actor.get('walking') else tick
        if lead is None:
            lead=self.MOTION_LEAD_TICKS if self.bots.keep_loaded else 1
        earliest_end=first+1
        if self.bots.keep_loaded:
            start=actor.get('ground_wire_position',start)
            if first<tick-1 or not actor.get('walking'):
                duration=max(1,round(math.dist(start,end)*1000/(speed*PEER_TICK_MS)))
                first=max(tick+1,tick+lead-duration)
                earliest_end=first+duration
        last=max(earliest_end,tick+lead)
        heading=math.atan2(end[1]-start[1],end[0]-start[0])
        actor['sequence']=(actor['sequence']+1)&0xffffffff
        actor.update(walking=True,motion_end=last,heading=heading,ground_wire_position=end)
        pose=MOTION_SWIM if self.in_water(end) else MOTION_STAND
        transition=pose if pose!=actor.get('swim_motion_action',MOTION_STAND) else 0
        if transition:actor['swim_motion_action']=pose
        return peer_locomotion(uid,start,end,actor['sequence'],speed,heading,first,last,
                               running=speed==self.RUN_SPEED and pose==MOTION_STAND,end_action=transition)

    def is_detailed(self,uid):
        return self.bots.visible(uid) and (self.detailed is None or uid in self.detailed)

    def clear_route(self,brain):
        self.navigation_jobs.pop(brain.uid,None)
        brain.route.clear()
        brain.route_goal=None
        brain.route_progress=0.
        brain.route_retry_at=0.

    def route_failed(self,brain):
        return self.previous_tick<brain.route_retry_at

    def route_in_use(self,brain,now):
        # The distant squad scheduler rotates eight bots every half second.
        idle_limit=1.5 if self.is_detailed(brain.uid) else 5.
        return now-brain.route_used_at<=idle_limit

    def plan_route(self,brain,point,destination,now):
        if (brain.route or now-brain.route_progress_at<self.ROUTE_STALL_SECONDS
                or now<brain.route_retry_at):
            return
        self.navigation_jobs[brain.uid]=LocalDetour(point,destination)

    def advance_navigation(self,now):
        if not self.navigation_jobs:return
        deadline=time.perf_counter()+self.ROUTE_SEARCH_SECONDS
        for _ in range(min(3,len(self.navigation_jobs))):
            if time.perf_counter()>=deadline:return
            uid=next(iter(self.navigation_jobs))
            search=self.navigation_jobs.pop(uid)
            actor=self.bots.actors.get(uid)
            brain=self.brains[uid]
            if (actor is None or actor['position']!=search.start or not self.bots.vitals[uid].current
                    or actor.get('vehicle_config') or not self.route_in_use(brain,now)):
                continue
            route=search.advance(self.visibility,deadline)
            if route is None:
                self.navigation_jobs[uid]=search
                continue
            brain.route=route
            brain.route_progress=0.
            brain.route_progress_at=now
            if not route:
                brain.route_retry_at=now+1
            elif len(route)>1:
                self.events.append(dict(action='bot_detour',uid=uid,position=search.start,waypoints=len(route)))
            if self.zone_navigation is not None and brain.phase=='zone_run':
                original=math.dist(search.start[:2],search.destination[:2])
                endpoint=route[-1] if route else search.start
                if original>1400 and math.dist(endpoint[:2],search.destination[:2])>original-700:
                    edge=(self.zone_navigation.node(*search.start[:2]),
                          self.zone_navigation.node(*search.destination[:2]))
                    brain.blocked_zone_edges.add(edge)

    def open_door(self,uid,destination):
        geometry=getattr(self.visibility,'doors',None)
        if geometry is None:return []
        point=self.bots.actors[uid]['position']
        distance=math.dist(point[:2],destination[:2])
        if distance<1:return []
        end=tuple(point[i]+(destination[i]-point[i])*min(distance,250)/distance for i in (0,1))
        start=(*point[:2],point[2]+90)
        end=(*end,point[2]+90)
        state=self.game.doors
        for door,model,instance in geometry.candidates(start,end,35):
            if (state.states.get(door.entity,door.initial)!=0
                    or door.entity in state.destroyed
                    or math.dist(point[:2],door.instance.position[:2])>300
                    or abs(point[2]-door.instance.position[2])>220):continue
            a,b=instance.local_ray(start,end)
            if not model.blocks(a,b,35/instance.scale,'solid'):continue
            # A wall between the actor and the handle still blocks interaction.
            handle=(*door.instance.position[:2],point[2]+90)
            if not self.visibility.clear(start,handle):
                # Check the approach ray up to the near side of the door.
                length=math.dist(start,handle)
                near=tuple(start[i]+(handle[i]-start[i])*max(0,length-100)/max(1,length) for i in range(3))
                if not self.visibility.clear(start,near):continue
            value=1 if uid%2 else 2
            replies=state.handle(struct.pack('>II',door.entity,value))
            if replies:
                self.events.append(dict(action='bot_open_door',uid=uid,entity=door.entity))
            return replies
        return []

    def search(self,uid,brain,dt):
        actor=self.bots.actors[uid]
        start=actor['position']
        anchor=brain.last_known
        if brain.search_step<0:
            distance=math.dist(start[:2],anchor[:2])
            if distance>=self.ARRIVAL_DISTANCE:
                speed=self.RUN_SPEED if distance>=self.RUN_DISTANCE else self.WALK_SPEED
                replies=self.walk_towards(uid,anchor,dt,speed=speed)
                if actor['position']==start and self.route_failed(brain):
                    brain.search_step=0
                    brain.search_heading=math.atan2(anchor[1]-start[1],anchor[0]-start[0])
                    self.clear_route(brain)
                return replies
            brain.search_step=0
            brain.search_heading=actor.get('heading',0)

        # Sweep distinct points around the remembered location, then return
        # to patrol. The current position of a hidden player is never used.
        side=1 if uid%2 else -1
        while brain.search_step<len(self.SEARCH_ANGLES):
            heading=brain.search_heading+side*self.SEARCH_ANGLES[brain.search_step]
            point=(anchor[0]+self.SEARCH_RADIUS*math.cos(heading),
                   anchor[1]+self.SEARCH_RADIUS*math.sin(heading),anchor[2])
            if math.dist(start[:2],point[:2])<self.ARRIVAL_DISTANCE:
                brain.search_step+=1
                self.clear_route(brain)
                continue
            replies=self.walk_towards(uid,point,dt)
            if actor['position']==start and self.route_failed(brain):
                brain.search_step+=1
                self.clear_route(brain)
            return replies
        brain.last_known=None
        return self.patrol(uid,dt)

    def hear_shot(self,origin,now=None,*,shooter=None):
        if self.mode=='combat':
            now=time.monotonic() if now is None else now
            self.shots.append((now,self.game.actor_uid if shooter is None else shooter,tuple(origin)))

    def investigate_shot(self,brain,point,now):
        if brain.last_known is not None:
            return
        candidate = None
        for fired_at,shooter,origin in reversed(self.shots):
            if fired_at<=brain.heard_at or not 0<=now-fired_at<=self.HEAR_SECONDS:
                continue
            if (shooter==brain.uid or self.bots.same_team(brain.uid,shooter)
                    or math.dist(point,origin)>self.HEAR_DISTANCE):
                continue
            if candidate is None or shooter==self.game.actor_uid:
                candidate=(fired_at,origin)
            if shooter==self.game.actor_uid:
                break
        if candidate is not None:
            brain.heard_at=brain.contact_at=candidate[0]
            brain.last_known=candidate[1]
            brain.contact_phase='investigate'
            brain.search_step=-1

    def player_in_sight(self,uid,point):
        g=self.game
        return (not self.bots.same_team(uid,g.actor_uid)
                and math.dist(point,g.player_position)<=self.DETECT_DISTANCE
                and self.sight_clear((*point[:2],point[2]+150),
                                     (*g.player_position[:2],g.player_position[2]+90),
                                     close_smoke=True))

    def sample_player_search(self, now, zone, active):
        game=self.game
        control=getattr(self.population,'control',None)
        in_land_vehicle=game.seated and control is not None and control.active_vehicle in control.vehicles
        if (self.mode!='combat' or zone is None or game.deployment_phase not in ('ground','landed')
                or not game.actor_ready or not game.vitals.current or not (active or in_land_vehicle)):
            self.player_search_area=None
        elif self.player_search_area is None or now>=self.player_search_at:
            cell=self.PLAYER_SEARCH_CELL
            self.player_search_area=tuple(round(value/cell)*cell for value in game.player_position[:2])
            self.player_search_at=now+self.PLAYER_SEARCH_REFRESH
        return self.player_search_area

    def player_search_destination(self, uid, point, now, zone, area):
        if (area is None or self.bots.same_team(uid,self.game.actor_uid)
                or self.outside_circle(point,zone)
                or math.dist(point[:2],self.game.player_position[:2])>self.PLAYER_SEARCH_RANGE):
            return None
        # Search different sides of a coarse area. The actual aim ray is
        # only created by a separate, unobstructed observation.
        angle=math.tau*((uid+int(now//16))%8)/8
        offset=1400+350*(uid%4)
        dx=area[0]+offset*math.cos(angle)-zone.x
        dy=area[1]+offset*math.sin(angle)-zone.y
        distance=math.hypot(dx,dy)
        radius=zone.radius-min(700,zone.radius*.15)
        scale=radius/distance if distance>radius else 1
        return zone.x+dx*scale,zone.y+dy*scale,point[2]

    def search_player_area(self, brain, destination, dt):
        actor=self.bots.actors[brain.uid]
        if brain.phase!='hunt_player':
            self.events.append(dict(action='bot_hunt_player',uid=brain.uid,area=destination[:2]))
        if actor.pop('zone_running',False):
            self.clear_route(brain)
        brain.phase='hunt_player'
        brain.opponent=brain.target=brain.last_known=None
        brain.visible=False
        brain.loot_entity=None
        actor.setdefault('ground_wire_position',actor['position'])
        return self.stop_firing(brain)+self.walk_towards(brain.uid,destination,dt,
                                                        speed=self.RUN_SPEED,arrival=450)

    def enemy_in_sight(self,uid,point,now,active,rivals,*,preferred=None):
        if active and self.player_in_sight(uid,point):
            return self.game.actor_uid
        return self.find_rival(uid,point,(*point[:2],point[2]+150),now,preferred=preferred) if rivals else None

    def observe(self,brain,point,now,active,rivals):
        g=self.game
        if now>=brain.sense_at:
            brain.sense_at=now+.2
            opponent=self.enemy_in_sight(brain.uid,point,now,active,rivals,
                                         preferred=brain.opponent if brain.visible else None)
            if opponent!=brain.opponent and (brain.phase!='hunt_player' or opponent==g.actor_uid):
                brain.phase='search'
                brain.target=None
            brain.opponent=opponent
            brain.visible=opponent is not None
            if brain.visible:
                feet=g.player_position if opponent==g.actor_uid else self.bots.actors[opponent]['position']
                brain.search_step=-1
                brain.contact_phase='search'
                brain.contact_at=now
                brain.last_known=(*feet[:2],feet[2]+90)
                if self.squads:self.squads.report(brain.uid,opponent,brain.last_known,now)
        if brain.opponent==g.actor_uid and active:
            feet=g.player_position
        elif brain.opponent is not None and rivals and self.rival_ready(brain.opponent,now,observer=brain.uid):
            feet=self.bots.actors[brain.opponent]['position']
        else:
            feet=None
        distance=math.dist(point,feet) if feet is not None else math.inf
        return feet,distance,brain.visible and distance<=self.DETECT_DISTANCE

    def damage_player(self,uid,impact,weapon=WEAPON_TEMPLATE):
        if self.bots.same_team(uid,self.game.actor_uid):return []
        g=self.game
        if not g.vitals.alive:return []
        region=local_region(impact,g.player_position)
        previous=dict(g.inventory.items) if g.inventory is not None else None
        armour=absorb_bullet(g.inventory,self.bullet_damage,region)
        if armour.slot is not None:
            try:g.save_state()
            except (OSError,ValueError):
                g.inventory.items=previous
                raise
        was_downed=g.vitals.downed
        applied=g.vitals.damage(armour.damage)
        if not applied:return []
        replies=([g.inventory.delta([(1,armour.slot)])] if armour.slot is not None else [])
        replies.extend([g.vitals.packet(g.actor_uid),hit_feedback(uid,g.actor_uid,
            tuple(round(v-p) for v,p in zip(impact,g.player_position)),2,applied,not g.vitals.alive)]
        )
        if not g.vitals.current:
            g.medicine.pending=None
        if g.vitals.downed and not was_downed and self.squads:
            self.squads.report(g.actor_uid,uid,self.squads.position(uid),g.vitals.last_damage_at)
            replies.append(actor_status(g.actor_uid,ACTOR_DOWNED))
            replies.extend(self.squads.knock_notice(g.actor_uid,uid,weapon))
        if not g.vitals.alive:
            replies.append(death_packet(g.actor_uid))
        self.events.append(dict(action='player_hit',shooter_uid=uid,damage=applied,
                                local_region=region,armour_absorbed=armour.absorbed,
                                armour_uid=armour.uid,armour_remaining=armour.after,
                                current=g.vitals.current,original_damage_formula=False))
        return replies

    def actor_impact(self, origin, aim, point, *, target_uid=None):
        # Intersect the shot ray with a coarse vertical body.
        body_top=CROUCH_MAX_HEIGHT if target_uid is not None and self.bots.is_crouching(target_uid) else 180
        delta=tuple(b-a for a,b in zip(origin,aim))
        length=math.sqrt(sum(v*v for v in delta))
        if length<1:return None
        delta=tuple(v*self.FIRE_DISTANCE/length for v in delta)
        xy=delta[0]**2+delta[1]**2
        t=max(0,min(1,sum((point[i]-origin[i])*delta[i] for i in (0,1))/xy)) if xy else 0
        impact=tuple(a+t*d for a,d in zip(origin,delta))
        if (math.dist(impact[:2],point[:2])>55 or not point[2]-20<=impact[2]<=point[2]+body_top
                or not self.smoke_clear(origin,impact,close_smoke=True)
                or not self.bullet_clear(origin,impact)):return None
        return impact

    def player_impact(self, origin, aim):
        return self.actor_impact(origin, aim, self.game.player_position)

    def brain_for(self, uid, now):
        brain = self.brains.get(uid)
        if brain is None:
            template = self.loadouts[uid].primary
            brain = Brain(uid, now, 0x2000000000100 + uid - self.bots.FIRST_UID,
                          magazine=WEAPONS[template].capacity, weapon=template)
            brain.observed_hp=self.bots.vitals[uid].current
            if self.game.inventory is not None:
                brain.kit=BotInventory(self.game,self.loadouts[uid])
                brain.weapon_uid=brain.kit.inventory.items[1,1].uid
            self.brains[uid] = brain
        current=self.bots.vitals[uid].current
        if current<brain.observed_hp:
            brain.hurt_at=now
            brain.heal_at=0
            brain.cover=None
        brain.observed_hp=current
        return brain

    def recover(self,brain,visible,feet,now,dt):
        hp=self.bots.vitals[brain.uid]
        if brain.kit is None or hp.current<=0:return None
        inventory=brain.kit.inventory
        if brain.heal_at and visible:
            brain.heal_at=0
        if brain.heal_at:
            if now<brain.heal_at:
                return self.stop(brain)+self.stop_walking(brain.uid,crouch=True)
            template=brain.medicine
            key=next((key for key,item in inventory.items.items()
                      if item.kind==7 and item.template==template),None)
            brain.heal_at=0
            if key is not None and hp.current<hp.maximum:
                item=inventory.items[key]
                spec=MEDICINES[template]
                amount=hp.heal(hp.maximum if spec.full_heal else spec.healing)
                if item.count==1:del inventory.items[key]
                else:inventory.items[key]=replace(item,count=item.count-1)
                brain.observed_hp=hp.current
                brain.cover=None
                self.events.append(dict(action='bot_healed',uid=brain.uid,template=template,
                                        healed=amount,current=hp.current))
                return [hp.packet(brain.uid)]+self.stop_walking(brain.uid)
        if hp.current>=700 or not math.isfinite(brain.hurt_at):return None
        medicines=[item.template for item in inventory.items.values() if item.kind==7 and item.template in MEDICINES]
        if not medicines:return None
        point=self.bots.actors[brain.uid]['position']
        if visible:
            threat=(*feet[:2],feet[2]+150)
            if brain.cover is not None:
                if (math.dist(point,brain.cover)>self.ARRIVAL_DISTANCE
                        and not self.visibility.sight_clear(threat,(*brain.cover[:2],brain.cover[2]+90))):
                    brain.phase='seek_cover'
                    return self.stop(brain)+self.walk_towards(brain.uid,brain.cover,dt,speed=self.RUN_SPEED)
                brain.cover=None
            if now<brain.cover_at:return None
            brain.cover_at=now+1
            angle=math.atan2(point[1]-feet[1],point[0]-feet[0])
            for offset in (0,math.pi/2,-math.pi/2,math.pi):
                candidate=(point[0]+500*math.cos(angle+offset),point[1]+500*math.sin(angle+offset),point[2])
                cover=self.visibility.walk(point,candidate)
                if cover is not None and not self.visibility.sight_clear(threat,(*cover[:2],cover[2]+90)):
                    brain.cover=cover
                    brain.phase='seek_cover'
                    return self.stop(brain)+self.walk_towards(brain.uid,cover,dt,speed=self.RUN_SPEED)
            return None
        if now-brain.hurt_at<5:return None
        # Prefer a short cast when it can heal the missing health in one use.
        missing=hp.maximum-hp.current
        template=min(medicines,key=lambda value:(MEDICINES[value].healing<missing,MEDICINES[value].seconds))
        brain.medicine=template
        brain.heal_at=now+MEDICINES[template].seconds
        brain.phase='heal'
        brain.target=None
        self.events.append(dict(action='bot_heal_started',uid=brain.uid,template=template,deadline=brain.heal_at))
        return self.stop(brain)+self.stop_walking(brain.uid,crouch=True)

    def loot_nearby(self,brain,now,dt,*,zone=None):
        world=self.game.ground_loot
        if brain.kit is None or world is None or not world.announced:return None
        point=self.bots.actors[brain.uid]['position']
        stack=world.stacks.get(brain.loot_entity)
        if zone is not None and stack is not None and not self.inside_safe_zone(stack.position,zone):
            stack=None
        if stack is not None and now>=brain.loot_until:
            brain.loot_avoid[stack.entity]=now+20
        if (stack is None or now>=brain.loot_until
                or brain.kit.pickup_target(brain,stack.item) is None):
            brain.loot_entity=None
            if now<brain.loot_at:return None
            brain.loot_at=now+1
            brain.loot_avoid={entity:deadline for entity,deadline in brain.loot_avoid.items()
                              if deadline>now and entity in world.stacks}
            nearby=sorted((math.dist(point,stack.position),entity) for entity,stack in world.stacks.items()
                          if entity not in brain.loot_avoid and abs(point[2]-stack.position[2])<180
                          and math.dist(point[:2],stack.position[:2])<1800
                          and (zone is None or self.inside_safe_zone(stack.position,zone)))
            stack=next((world.stacks[entity] for _,entity in nearby[:24]
                        if brain.kit.pickup_target(brain,world.stacks[entity].item) is not None),None)
            if stack is None:return None
            brain.loot_entity=stack.entity
            brain.loot_until=now+10
        brain.phase='loot'
        if math.dist(point,stack.position)>170:
            return self.walk_towards(brain.uid,stack.position,dt,arrival=130)
        origin=(*point[:2],point[2]+90)
        target=(*stack.position[:2],max(point[2],stack.position[2])+30)
        if not self.visibility.clear(origin,target):
            brain.loot_avoid[stack.entity]=now+10
            brain.loot_entity=None
            return None
        replies=brain.kit.pickup(self.game,brain,stack,point)
        brain.loot_entity=None
        if replies:
            if hasattr(self.population,'auto_item_ids'):
                self.population.auto_item_ids.discard(stack.entity)
            replies.append(self.equipment(brain.uid))
            self.events.append(dict(action='bot_looted',uid=brain.uid,entity=stack.entity,template=stack.item.template))
        return replies

    def rival_ready(self, uid, now, *, observer=None):
        actor = self.bots.actors.get(uid)
        shooter=uid if observer is None else observer
        grace=self.WARMUP if self.bots.same_team(shooter,self.game.actor_uid) else self.RIVAL_GRACE
        return (actor is not None and not actor.get('airborne') and self.bots.vitals[uid].current
                and now >= actor.get('landed_at', actor.get('created', now)) + grace)

    def find_rival(self, uid, point, origin, now, *, preferred=None):
        ally = self.bots.same_team(uid, self.game.actor_uid)
        if not ally:
            preferred = None
        nearby = []
        for other, actor in self.bots.actors.items():
            if other == uid or self.bots.same_team(uid,other) or not self.rival_ready(other,now,observer=uid):
                continue
            feet = actor['position']
            distance = math.dist(point, feet)
            if 100 <= distance <= self.RIVAL_DISTANCE:
                nearby.append((other != preferred, distance, other, (*feet[:2], feet[2] + 90)))
        for _, _, other, target in sorted(nearby)[:8 if ally else 3]:
            if self.sight_clear(origin,target,close_smoke=True):
                return other
        return None

    def add_smoke_cloud(self,position,now):
        self.smoke_clouds.append(((*position[:2],position[2]+125),now+SMOKE_DURATION))

    def record_player_smoke(self,completion,now=None):
        if completion is None or completion['template']!=SMOKE_GRENADE:
            return
        origin,position=completion['origin'],completion['position']
        reference=completion['reference']
        if math.dist(origin,position)>30000 or (reference is not None and math.dist(origin,reference)>500):
            return
        self.add_smoke_cloud(position,time.monotonic() if now is None else now)

    def smoke_clear(self,origin,target,*,close_smoke=False):
        for center,_ in self.smoke_clouds:
            if StaticVisibility.distance_to_segment(center, origin, target) <= SMOKE_RADIUS:
                # Only point-blank opponents in the same cloud can be acquired.
                if (not close_smoke or math.dist(origin,target)>SMOKE_CONTACT_RANGE
                        or max(math.dist(origin,center),math.dist(target,center))>SMOKE_RADIUS):
                    return False
        return True

    def sight_clear(self, origin, target, *, close_smoke=False):
        if not self.smoke_clear(origin,target,close_smoke=close_smoke):
            return False
        check = getattr(self.visibility, 'sight_clear', self.visibility.clear)
        return (self.bullet_cover is None or self.bullet_cover.clear(origin,target)) and check(origin,target)

    def bullet_clear(self, origin, target):
        return (self.bullet_cover is None or self.bullet_cover.clear(origin,target)) and self.visibility.clear(origin,target)

    def damage_rival(self, shooter, victim, weapon):
        if self.bots.same_team(shooter,victim):return []
        hp = self.bots.vitals[victim]
        before = hp.current
        replies = self.bots.damage(victim, self.rival_damage, killer=shooter, weapon=weapon)
        if self.squads:
            point=self.bots.actors[victim]['position']
            self.squads.report(shooter,victim,(*point[:2],point[2]+90),
                               self.previous_tick if self.previous_tick is not None else time.monotonic())
        self.events.append(dict(action='bot_peer_hit', shooter_uid=shooter, target_uid=victim,
                                damage=before - hp.current, current=hp.current))
        return replies

    def offscreen_fights(self, now, zone, active, search_area):
        if now < self.offscreen_at:
            return []
        self.offscreen_at = now + .17
        hidden = [uid for uid,actor in self.bots.actors.items() if not self.is_detailed(uid)
                  and not actor.get('vehicle_config') and self.bots.vitals[uid].current
                  and not actor.get('airborne')]
        candidates=[]
        if search_area is not None:
            for uid in hidden:
                point=self.bots.actors[uid]['position']
                destination=self.player_search_destination(uid,point,now,zone,search_area)
                if destination is not None:
                    candidates.append((math.dist(point[:2],search_area),uid,destination))
        self.offscreen_searchers={uid:destination for _,uid,destination
                                  in sorted(candidates)[:self.OFFSCREEN_SEARCH_LIMIT]}
        if not hidden:
            return []
        start = self.offscreen_cursor % len(hidden)
        self.offscreen_cursor += 2
        replies = []
        selected=(hidden[start:] + hidden[:start])[:2]
        if self.offscreen_searchers:
            hunters=tuple(self.offscreen_searchers)
            hunter=hunters[self.offscreen_search_cursor%len(hunters)]
            self.offscreen_search_cursor+=1
            if hunter not in selected:
                selected.append(hunter)
        allies=[uid for uid in hidden if self.bots.same_team(uid,self.game.actor_uid)]
        selected=list(dict.fromkeys(allies+selected))
        for uid in selected:
            actor=self.bots.actors[uid]
            brain=self.brain_for(uid,now)
            if self.squads and uid in self.squads.rescues:
                continue
            destination=self.offscreen_searchers.get(uid)
            limit=.8 if destination is not None else .5
            elapsed=.17 if brain.offscreen_update is None else min(limit,now-brain.offscreen_update)
            brain.offscreen_update=now
            point=actor['position']
            origin=(*point[:2],point[2]+150)
            follows_player=self.squads and self.squads.follows_player(uid)
            if not follows_player and self.outside_circle(point,zone):
                brain.opponent=None
                brain.visible=False
                brain.last_known=None
                brain.sense_at=0
                continue
            if (active and self.bots.visible(uid) and now-brain.created>=self.WARMUP
                    and self.player_in_sight(uid,point)):
                brain.opponent=self.game.actor_uid
                brain.visible=True
                brain.sense_at=0
                brain.phase='chase'
                brain.last_known=(*self.game.player_position[:2],self.game.player_position[2]+90)
                actor.pop('zone_running',None)
                actor.setdefault('ground_wire_position',point)
                replies.extend(self.walk_towards(uid,brain.last_known,elapsed,speed=self.RUN_SPEED,
                                                 arrival=1800))
                continue
            victim=(self.find_rival(uid,point,origin,now,preferred=brain.opponent if brain.visible else None)
                    if self.rival_ready(uid,now) and not self.in_water(point) else None)
            brain.opponent=victim
            brain.visible=victim is not None
            brain.sense_at=0  # Recheck immediately when entering local detail.
            if (self.detailed is not None and self.bots.visible(uid)
                    and self.rescue_target(uid,threatened=brain.visible) is not None):
                continue
            if (destination is not None and now-brain.created>=self.WARMUP and brain.magazine and not brain.heal_at
                    and (victim is None or math.dist(point,self.bots.actors[victim]['position'])
                         >self.IMMEDIATE_RIVAL_DISTANCE)):
                replies.extend(self.search_player_area(brain,destination,elapsed))
                continue
            if victim is None:
                if brain.contact_phase!='investigate' or now-brain.contact_at>self.MEMORY_SECONDS:
                    brain.last_known=None
                if self.detailed is not None and now-brain.created>=self.WARMUP:
                    self.investigate_shot(brain,point,now)
                    if brain.last_known is not None:
                        brain.phase='investigate'
                        actor.pop('zone_running',None)
                        actor.setdefault('ground_wire_position',point)
                        replies.extend(self.search(uid,brain,elapsed))
                        continue
                if self.zone_destination(actor,now) is None:
                    self.recover(brain,False,None,now,0)
                continue
            actor.pop('zone_running',None)
            brain.last_known=None
            brain.heal_at=0
            if brain.reload_at and now >= brain.reload_at:
                capacity=magazine_capacity(brain.kit.weapon(brain)) if brain.kit else WEAPONS[brain.weapon].capacity
                amount = min(capacity - brain.magazine, brain.reserve)
                brain.magazine += amount
                brain.reserve -= amount
                brain.reload_at = 0
            if not brain.magazine:
                if brain.reserve and not brain.reload_at:
                    brain.reload_at = now + self.RELOAD_SECONDS
                continue
            if now < max(brain.deadline, brain.rival_at):
                continue
            feet = self.bots.actors[victim]['position']
            aim = self.smoke_aim(origin,self.aim_at(origin,(*feet[:2],feet[2]+90)))
            brain.magazine -= 1
            brain.rival_at = now + (self.ALLY_FIRE_INTERVAL if uid in allies else self.RIVAL_INTERVAL)
            self.hear_shot(origin,now,shooter=uid)
            if self.actor_impact(origin, aim, feet,target_uid=victim) is not None:
                replies.extend(self.damage_rival(uid, victim, brain.weapon))
        return replies

    def follow_squad(self, brain, now, dt, *, engaging=False):
        follows_player=self.squads and self.squads.follows_player(brain.uid)
        # Suspend movement orders while a visible opponent is in firing range.
        if follows_player and engaging:
            return None
        if follows_player and self.driving is not None:
            car=self.driving.pickup_vehicle(brain.uid,now)
            if car is not None:
                brain.phase='follow_squad'
                board=self.driving.board_passenger(brain.uid,car)
                if board:
                    return self.stop_firing(brain)+board
                return self.walk_towards(brain.uid,car.vehicle_position,dt,speed=self.RUN_SPEED,arrival=300)
        if follows_player:
            destination=self.squads.waypoint_destination(now)
            if destination is not None:
                brain.phase='follow_waypoint'
                brain.loot_entity=None
                if math.dist(self.squads.position(brain.uid)[:2],destination[:2])<=self.squads.WAYPOINT_ARRIVAL:
                    return self.stop(brain)
                return self.walk_towards(brain.uid,destination,dt,speed=self.RUN_SPEED,
                                         arrival=self.squads.WAYPOINT_ARRIVAL)
        destination=self.squads.follow_destination(brain.uid,now) if self.squads else None
        if destination is None:return None
        if self.bots.zones is not None and not follows_player:
            zone=self.bots.zones.migration_target(now)
            if zone is not None and not self.inside_safe_zone(destination,zone):
                brain.phase='zone_hold'
                return self.stop_walking(brain.uid)
        brain.phase='follow_squad'
        brain.loot_entity=None
        if not follows_player and self.is_detailed(brain.uid):
            driving = self.drive_towards(brain, destination, now, dt)
            if driving is not None:
                return driving
        return self.walk_towards(brain.uid,destination,dt,speed=self.RUN_SPEED)

    def drive_towards(self, brain, destination, now, dt, *, remote=False, zone_run=False):
        if self.driving is None or self.mode != 'combat':
            return None
        uid = brain.uid
        if self.in_water(self.bots.actors[uid]['position']):return None
        reach=self.population.REMOTE_CAR_REACH if remote else 2400
        car = self.driving.approach(uid,destination,now,reach=reach)
        if car is None:
            return None
        if math.dist(self.bots.actors[uid]['position'], car.vehicle_position) > 430:
            brain.phase = 'approach_vehicle'
            return self.walk_towards(uid, car.vehicle_position, dt, speed=self.RUN_SPEED, arrival=290)
        replies = self.driving.board(uid, car, destination, now, zone_run=zone_run)
        if not replies:
            return None
        brain.phase = 'drive_vehicle'
        brain.opponent = None
        self.events.append(dict(action='bot_started_driving', uid=uid, vehicle_uid=car.vehicle_uid))
        return self.stop(brain) + replies

    def offscreen_squads(self, now):
        if self.squads is None or now<self.squad_move_at:return []
        self.squad_move_at=now+.5
        hidden=[uid for uid,actor in self.bots.actors.items() if not self.is_detailed(uid)
                and self.bots.vitals[uid].current and not actor.get('airborne')
                and not actor.get('vehicle_config')]
        if not hidden:return []
        start=self.squad_move_cursor%len(hidden)
        self.squad_move_cursor+=8
        replies=[]
        selected=(hidden[start:]+hidden[:start])[:8]
        # Keep human companions responsive even with many remote squads.
        selected=list(dict.fromkeys([uid for uid in hidden if self.bots.same_team(uid,self.game.actor_uid)]+selected))
        for uid in selected:
            brain=self.brain_for(uid,now)
            actor=self.bots.actors[uid]
            actor.setdefault('ground_wire_position',actor['position'])
            previous=actor.get('squad_moved_at',now-.5)
            actor['squad_moved_at']=now
            elapsed=min(3.,max(0,now-previous))
            packets=(self.rescue_teammate(brain,now,elapsed,threatened=brain.visible)
                     if self.detailed is not None and self.bots.visible(uid) else None)
            if (packets is None and (self.squads.follows_player(uid)
                    or self.zone_destination(actor,now) is None
                    and not self.offscreen_engaged(uid) and not brain.heal_at and not brain.reload_at)):
                engaging=(brain.visible and brain.opponent is not None
                          and self.rival_ready(brain.opponent,now,observer=uid))
                packets=self.follow_squad(brain,now,elapsed,engaging=engaging)
            if packets:
                # Remote movement remains server-side outside client interest;
                # door state changes must still reach the player.
                replies.extend(packet for packet in packets if packet[0] not in (0x25,0x30))
        return replies

    def smoke_cover(self, rescuer, target, now):
        origin = self.squads.position(rescuer)
        point = self.squads.position(target)
        downer = self.bots.actors.get(target, {}).get('downer')
        if downer and downer[0] in self.squads.teams:
            threat = self.squads.position(downer[0])
        else:
            contact = self.squads.contact(rescuer, now)
            threat = contact[2] if contact else point
        dx,dy = threat[0]-point[0], threat[1]-point[1]
        if math.hypot(dx,dy)<50:
            dx,dy = point[0]-origin[0], point[1]-origin[1]
        heading = math.atan2(dy,dx)
        release = (*origin[:2], origin[2]+135)
        for turn in (0, math.pi/4, -math.pi/4, math.pi/2, -math.pi/2):
            x = round(point[0]+SMOKE_COVER_OFFSET*math.cos(heading+turn))
            y = round(point[1]+SMOKE_COVER_OFFSET*math.sin(heading+turn))
            floor = self.population.terrain.height_at(x,y)
            if floor is None or not math.isfinite(floor) or abs(floor-point[2])>180:
                continue
            if math.hypot(x-origin[0], y-origin[1])<150:
                continue
            if self.visibility.clear(release,(x,y,floor+100)):
                return x,y,round(floor)+5
        return None

    def rescue_target(self,uid,*,threatened=False):
        if self.squads is None or self.mode!='combat':return None
        target=self.squads.rescue_target(uid)
        if (target is not None and threatened and uid not in self.squads.rescues
                and math.dist(self.squads.position(uid),self.squads.position(target))>SMOKE_THROW_DISTANCE):
            return None
        return target

    def rescue_teammate(self, brain, now, dt, *, threatened=False):
        target=self.rescue_target(brain.uid,threatened=threatened)
        if target is None:return None
        actor=self.bots.actors[brain.uid]
        if actor.pop('zone_running',False):
            self.clear_route(brain)
        brain.heal_at=0
        brain.visible=False
        brain.opponent=None
        brain.target=None
        replies=self.stop_firing(brain)
        smoke = self.rescue_smokes.get(target)
        knocked_at = self.squads.health(target).downed_at
        origin = actor['position']
        landing = self.squads.position(target)
        if (brain.kit is not None and brain.uid not in self.squads.rescues
                and (smoke is None or smoke.knocked_at != knocked_at)
                and math.dist(origin, landing) <= SMOKE_THROW_DISTANCE):
            items = brain.kit.inventory.items
            key = next((key for key, item in items.items() if item.template == SMOKE_GRENADE and item.count), None)
            position = self.smoke_cover(brain.uid,target,now) if key is not None else None
            if position is not None:
                item = items[key]
                if item.count == 1:
                    del items[key]
                else:
                    items[key] = replace(item, count=item.count - 1)
                smoke = RescueSmoke(knocked_at, now + SMOKE_FLIGHT_SECONDS, now + SMOKE_FLIGHT_SECONDS + SMOKE_DURATION,
                                    position, brain.uid, self.smoke_serial)
                self.smoke_serial = (self.smoke_serial + 1) & 0xffffffff
                self.rescue_smokes[target] = smoke
                release = (*origin[:2], origin[2] + 135)
                rise = position[2]-release[2] + .5 * 981 * SMOKE_FLIGHT_SECONDS**2
                direction = (position[0]-release[0], position[1]-release[1], round(rise))
                speed = round(math.hypot(*direction) / SMOKE_FLIGHT_SECONDS)
                replies.extend(self.face_target(brain, position, now))
                replies.append((0x1006, struct.pack('>IIQ3iB3iBI', SMOKE_GRENADE, smoke.serial, brain.uid,
                                                    *map(round, release), 0, *map(round, direction), 0, speed)))
                self.events.append(dict(action='bot_rescue_smoke',uid=brain.uid,target_uid=target,position=position))
                brain.phase='rescue_squad'
                return replies
        if smoke is not None and smoke.knocked_at == knocked_at and not smoke.detonated:
            brain.phase = 'rescue_squad'
            replies.extend(self.walk_towards(brain.uid, landing, dt, speed=self.RUN_SPEED, arrival=180))
            return replies
        was_rescuing=brain.uid in self.squads.rescues
        if self.squads.start_rescue(brain.uid,target,now):
            if not was_rescuing:
                replies.extend(self.face_target(brain, landing, now))
                replies.append(actor_status(brain.uid,ACTOR_RESCUE))
            brain.phase='reviving'
        else:
            brain.phase='rescue_squad'
            replies.extend(self.walk_towards(brain.uid,self.squads.position(target),dt,
                                           speed=self.RUN_SPEED,arrival=180))
        return replies

    def zone_destination(self, actor, now):
        if self.bots.zones is None:return None
        zone=self.bots.zones.migration_target(now)
        return self.zone_goal(actor['position'],zone)

    @staticmethod
    def outside_circle(point, zone):
        return zone is not None and math.dist(point[:2],(zone.x,zone.y))>max(5,zone.radius)

    @staticmethod
    def inside_safe_zone(point, zone):
        # Keep some room for local movement without moving the whole roster to
        # the center. Scale the margin down as the circle shrinks.
        radius=zone.radius-min(4500,zone.radius*.30)
        return math.hypot(point[0]-zone.x,point[1]-zone.y)<=radius

    def zone_goal(self, point, zone):
        if zone is None:return None
        center=(zone.x,zone.y)
        distance=math.dist(point[:2],center)
        if not zone.radius and distance<=5:
            return None
        if self.inside_safe_zone(point,zone):
            if distance<=150 or not self.in_water(point):
                return None
            terrain=self.visibility.terrain
            center_surface=foot_surface(terrain,terrain.height_at(*center))
            if center_surface is None or center_surface[1]:
                return None
        return (*center,point[2])

    def zone_waypoint(self, point, target, blocked=()):
        return self.zone_navigation.waypoint(point,target,blocked) if self.zone_navigation else target

    def zone_run_waypoint(self, brain, point, target, now):
        waypoint = self.zone_waypoint(point,target,brain.blocked_zone_edges)
        if self.zone_navigation is None:
            return waypoint
        distance = math.dist(point[:2],target[:2])
        if distance+400<=brain.zone_progress_distance:
            brain.zone_progress_distance=distance
            brain.zone_progress_at=now
        elif (now-brain.zone_progress_at>=7 and waypoint!=target
              and not brain.route and brain.uid not in self.navigation_jobs):
            node=self.zone_navigation.node(*point[:2])
            edge=(node,self.zone_navigation.node(*waypoint[:2]))
            blocked=brain.blocked_zone_edges
            blocked.add(edge)
            alternate=self.zone_waypoint(point,target,blocked)
            if alternate!=target:
                waypoint=alternate
                self.clear_route(brain)
                self.events.append(dict(action='bot_zone_reroute',uid=brain.uid,position=point,
                                        waypoint=waypoint[:2]))
            else:
                blocked.discard(edge)
            brain.zone_progress_distance=distance
            brain.zone_progress_at=now
        return waypoint

    def offscreen_engaged(self,uid):
        brain=self.brains.get(uid)
        return brain is not None and (
            brain.phase=='hunt_player' and uid in self.offscreen_searchers
            or brain.visible and brain.opponent is not None
            or brain.contact_phase=='investigate' and brain.last_known is not None)

    def begin_zone_run(self,brain,actor,target):
        if actor.get('zone_center')==target[:2] and brain.phase=='zone_run':
            return []
        self.clear_route(brain)
        brain.blocked_zone_edges.clear()
        brain.zone_progress_distance=math.inf
        actor['zone_center']=target[:2]
        brain.phase='zone_run'
        self.events.append(dict(action='bot_zone_run',uid=brain.uid,position=actor['position'],
                                center=target[:2]))
        return self.stop_firing(brain)

    def offscreen_zone(self, now):
        if self.bots.zones is None or not self.bots.streamed or now<self.zone_update_at:return []
        sliced=self.bots.keep_loaded and self.bots.count>self.bots.ACTIVE_LIMIT
        interval=.25 if self.bots.keep_loaded else .5
        self.zone_update_at=now+(.05 if sliced else interval)
        replies=[]
        remote=[]
        zone=self.bots.zones.migration_target(now)
        for uid,actor in self.bots.actors.items():
            if (self.is_detailed(uid) or actor.get('airborne') or actor.get('vehicle_config')
                    or not self.bots.vitals[uid].current
                    or self.mode=='combat' and self.squads and self.squads.follows_player(uid)):
                continue
            outside=self.outside_circle(actor['position'],zone)
            if not outside and self.offscreen_engaged(uid):
                continue
            brain=self.brains.get(uid)
            if ((not outside or self.bots.same_team(uid,self.game.actor_uid))
                    and self.mode=='combat' and self.squads and brain is not None
                    and brain.phase in ('rescue_squad','reviving') and self.squads.rescue_target(uid) is not None):
                continue
            target=self.zone_goal(actor['position'],zone)
            if target is None:
                if actor.pop('zone_running',False):
                    actor['origin']=actor['position']
                    if brain is not None:self.clear_route(brain)
                actor.pop('remote_zone_at',None)
                continue
            remote.append((uid,actor,target))
        if not remote:return replies
        start=self.zone_driver_cursor%len(remote)
        deadline=time.perf_counter()+self.REMOTE_ZONE_SLICE_SECONDS
        updates=vehicle_checks=0
        for uid,actor,target in remote[start:]+remote[:start]:
            if sliced and updates and (updates>=self.REMOTE_ZONE_BATCH or time.perf_counter()>=deadline):
                break
            self.zone_driver_cursor+=1
            previous=actor.get('remote_zone_at')
            if sliced and previous is not None and now-previous<interval:
                continue
            actor['remote_zone_at']=now
            elapsed=min(.75,now-previous) if sliced and previous is not None else interval
            updates+=1
            brain=self.brains.get(uid)
            swimming=self.in_water(actor['position'])
            if (not swimming and self.mode=='combat' and self.bots.keep_loaded and self.driving is not None
                    and self.bots.visible(uid) and math.dist(actor['position'][:2],target[:2])>=DRIVE_MIN_DISTANCE
                    and (vehicle_checks<3 or not sliced and brain is not None and brain.phase=='approach_vehicle')):
                vehicle_checks+=1
                brain=self.brain_for(uid,now)
                packets=self.drive_towards(brain,target,now,elapsed,remote=True,zone_run=True)
                if packets is not None:
                    replies.extend(packets)
                    continue
                if brain.phase=='approach_vehicle':
                    brain.phase='zone_run'
                if now>=self.driving.retry_at.get(uid,0):
                    replies.extend(self.population.try_remote_vehicle(actor['position'],target,now))
            brain=self.brain_for(uid,now)
            replies.extend(self.begin_zone_run(brain,actor,target))
            target=self.zone_run_waypoint(brain,actor['position'],target,now)
            actor['zone_running']=True
            actor.setdefault('ground_wire_position',actor['position'])
            replies.extend(self.walk_towards(uid,target,elapsed,speed=self.RUN_SPEED,arrival=5,now=now))
        return replies

    def sync_distant_motion(self, actors, now):
        replies=[]
        if not actors:
            return replies
        start_index=self.distant_motion_cursor%len(actors)
        for uid,actor in actors[start_index:]+actors[:start_index]:
            if len(replies)>=self.DISTANT_MOTION_BATCH:
                break
            self.distant_motion_cursor+=1
            if (uid in self.detailed or actor.get('airborne') or actor.get('vehicle_config')
                    or not self.bots.vitals[uid].current):
                continue
            point=actor['position']
            start=actor.get('ground_wire_position',point)
            if now<actor.setdefault('distant_motion_at',now+(uid%5)*.05):
                continue
            if point==start:
                if actor.get('walking') and not actor.get('zone_running'):
                    replies.extend(self.stop_walking(uid,publish=True))
                continue
            distance=math.dist(point[:2],self.game.player_position[:2])
            interval=.25 if distance<=self.DETAIL_RANGE else .8 if distance<=35000 else 1.6
            actor['distant_motion_at']=now+interval
            lead=max(10,round((interval+.05)*1000/PEER_TICK_MS))
            speed=self.SWIM_SPEED if self.in_water(point) else self.RUN_SPEED
            replies.append(self.ground_motion(uid,actor,start,point,speed,lead=lead))
        return replies

    def tick(self,now=None,*,quiet=False,settling=False):
        now=time.monotonic() if now is None else now
        self.events=[]
        dt=min(.5,max(0,now-self.previous_tick)) if self.previous_tick is not None else 0
        self.previous_tick=now
        if not settling:self.advance_navigation(now)
        g=self.game
        replies=self.driving.sync_passengers(now,self.mode=='combat') if self.driving else []
        if self.squads:
            replies.extend(self.squads.tick(now))
        self.smoke_clouds=[cloud for cloud in self.smoke_clouds if now<cloud[1]]
        for target, smoke in tuple(self.rescue_smokes.items()):
            if now >= smoke.expires_at:
                del self.rescue_smokes[target]
            elif not smoke.detonated and now >= smoke.lands_at:
                smoke.detonated = True
                self.add_smoke_cloud(smoke.position,smoke.lands_at)
                replies.append(throw_effect(SMOKE_GRENADE, smoke.serial, smoke.position, smoke.owner))
        retry=self.last_retries!=self.bots.retries
        self.last_retries=self.bots.retries
        fresh=(g.actor_ready and not g.seated and g.vitals.current>0 and g.has_fresh_self_position(now))
        # Terrain is not the player's current floor. Upper stories, rooftops
        # and jumping can be several metres above it and remain valid targets.
        # Airborne distance and occlusion are handled by the actual aim ray;
        # seated aircraft/vehicles, dead/unready and stale targets stay paused.
        insertion = getattr(self.population, 'insertion', None)
        player_ready_at = getattr(self.population, 'bot_spawn_at', None)
        active = fresh and (insertion is None or not self.population.bot_start_delay
                            or player_ready_at is not None and now >= player_ready_at)
        rivals = self.mode == 'combat' and self.bots.count > 1
        actors=tuple(self.bots.active_actors())
        zone=self.bots.zones.migration_target(now) if self.bots.zones is not None else None
        search_area=None if settling else self.sample_player_search(now,zone,active)
        if self.bots.keep_loaded:
            surface_actors=[]
            for uid,actor in actors:
                if actor.get('airborne') or not self.bots.vitals[uid].alive:
                    continue
                distance=math.dist(actor['position'][:2],g.player_position[:2])
                if distance<=self.DETAIL_RANGE:
                    ally=self.bots.same_team(uid,g.actor_uid)
                    retained=self.detailed is not None and uid in self.detailed
                    surface_actors.append((not ally,distance-(1200 if retained else 0),uid,actor))
            nearby=sorted(surface_actors)[:self.DETAIL_LIMIT]
            self.detailed={uid for _,_,uid,_ in nearby}
        if not settling and self.zone_navigation is not None and zone is not None and self.mode!='target':
            self.zone_navigation.prepare((zone.x,zone.y))
            self.zone_navigation.advance()
        if self.driving is not None and self.driving.trips:
            for uid,trip in self.driving.trips.items():
                actor=self.bots.actors.get(uid)
                if actor is None:continue
                if self.outside_circle(actor['position'],zone) and not (
                        self.squads and self.squads.follows_player(uid)):
                    trip.zone_run=True
                if not trip.zone_run:continue
                target=self.zone_goal(actor['position'],zone)
                if target is not None:trip.retarget(target,now)
            def should_dismount(uid,point):
                if self.outside_circle(point,zone) and not (self.squads and self.squads.follows_player(uid)):
                    return None
                if self.squads is not None and self.squads.rescue_target(uid) is not None:
                    return 'rescue'
                if self.enemy_in_sight(uid,point,now,active and self.is_detailed(uid),
                                       rivals and self.rival_ready(uid,now)) is not None:
                    return 'combat'
                if self.driving.trips[uid].zone_run and self.zone_goal(point,zone) is None:
                    return 'safe_zone'
                return None

            budget=self.VEHICLE_SLICE_SECONDS if self.bots.count>self.bots.ACTIVE_LIMIT else None
            replies.extend(self.driving.tick(now,self.motion_tick(now),self.mode=='combat',should_dismount,
                                             budget=budget))
            self.events.extend(self.driving.events)
        if not settling and self.mode=='combat':
            replies.extend(self.offscreen_fights(now,zone,active,search_area))
            replies.extend(self.offscreen_squads(now))
        if not settling and self.mode!='target':replies.extend(self.offscreen_zone(now))
        if self.detailed is not None:
            if not quiet:replies.extend(self.sync_distant_motion(actors,now))
            actors=tuple((uid,actor) for uid,actor in actors if uid in self.detailed)
        if not actors:return replies
        sliced=self.bots.count>self.bots.ACTIVE_LIMIT
        if sliced:
            start=self.active_cursor%len(actors)
            actors=actors[start:]+actors[:start]
        deadline=time.perf_counter()+self.ACTIVE_SLICE_SECONDS
        for index,(uid,actor) in enumerate(actors):
            if sliced and index and time.perf_counter()>=deadline:break
            self.active_cursor+=1
            if actor.get('airborne') or actor.get('vehicle_config'):
                continue
            if sliced:
                previous=self.actor_updates.get(uid)
                self.actor_updates[uid]=now
                dt=0 if previous is None else min(.3 if self.detailed is not None else .5,max(0,now-previous))
            can_fight_rivals = rivals and self.rival_ready(uid, now)
            brain=self.brain_for(uid, now)
            activation=actor.get('activation',0)
            if activation!=brain.activation:
                brain.activation=activation
                brain.created=now
                brain.equipped=brain.visible=False
                brain.firing=brain.target=brain.last_known=None
                brain.search_step=-1
                brain.heard_at=now
                brain.phase='preparing'
                brain.sense_at=0
                brain.opponent=None
                self.clear_route(brain)
                brain.offscreen_update=None
                brain.loot_entity=None
                brain.heal_at=0
            if not self.bots.vitals[uid].current:
                brain.heal_at=0
                replies.extend(self.stop(brain))
                brain.phase='downed' if self.bots.vitals[uid].downed else 'dead'
                continue
            point=actor['position']
            follows_player=self.mode=='combat' and self.squads and self.squads.follows_player(uid)
            zone_destination=self.zone_goal(point,zone) if self.mode!='target' and not follows_player else None
            must_run=zone_destination is not None and self.outside_circle(point,zone)
            ready=(self.mode=='combat' and now-brain.created>=self.WARMUP
                   and not must_run and not self.in_water(point))
            feet,distance,visible=(self.observe(brain,point,now,active,can_fight_rivals)
                                   if ready and (active or can_fight_rivals) else (None,math.inf,False))
            if ready and not visible:
                if now-brain.contact_at>self.MEMORY_SECONDS or (zone_destination is not None
                                                               and brain.contact_phase!='investigate'):
                    brain.last_known=None
                self.investigate_shot(brain,point,now)
            investigating=ready and brain.contact_phase=='investigate' and brain.last_known is not None
            rescue=(self.rescue_teammate(brain,now,dt,threatened=visible and distance<=self.DETECT_DISTANCE)
                    if not must_run or self.bots.same_team(uid,g.actor_uid)
                    or self.squads and uid in self.squads.rescues else None)
            if rescue is not None:
                replies.extend(rescue)
                continue
            if brain.firing is not None and (now>=brain.stop_at or not (active or can_fight_rivals)
                                             or self.mode!='combat'):
                replies.extend(self.stop(brain))
            refresh=actor.get('retry',0)!=brain.peer_retry if self.bots.streamed else retry
            if now-brain.created>=self.EQUIP_DELAY and (not brain.equipped or refresh):
                replies.append(self.equipment(uid))
                brain.equipped=True
                brain.peer_retry=actor.get('retry',0)
                self.events.append(dict(action='equipped',uid=uid,magazine=brain.magazine,reserve=brain.reserve))
            # Reload progress is independent of whether the target is currently
            # observed; pausing perception must not reset the transfer timer.
            if brain.reload_at and now>=brain.reload_at:
                capacity=magazine_capacity(brain.kit.weapon(brain)) if brain.kit else WEAPONS[brain.weapon].capacity
                amount=min(capacity-brain.magazine,brain.reserve)
                brain.magazine+=amount;brain.reserve-=amount;brain.reload_at=0
                replies.append(self.equipment(uid))
                self.events.append(dict(action='reloaded',uid=uid,magazine=brain.magazine,reserve=brain.reserve))
                brain.phase='search'
                replies.extend(self.stop_walking(uid))
            if follows_player:
                following=self.follow_squad(brain,now,dt,engaging=visible and distance<=self.RIVAL_DISTANCE)
                if following is not None:
                    actor.pop('zone_running',None)
                    replies.extend(following)
                    continue
            if (search_area is not None and now-brain.created>=self.WARMUP and brain.magazine
                    and not brain.heal_at and not investigating
                    and not (visible and (brain.opponent==g.actor_uid or distance<=self.IMMEDIATE_RIVAL_DISTANCE))):
                destination=self.player_search_destination(uid,point,now,zone,search_area)
                if destination is not None:
                    replies.extend(self.search_player_area(brain,destination,dt))
                    continue
            if zone_destination is not None and not (visible or investigating):
                brain.heal_at=0
                brain.cover=None
                replies.extend(self.begin_zone_run(brain,actor,zone_destination))
                brain.target=brain.last_known=brain.opponent=None
                brain.sense_at=0
                actor['zone_running']=True
                driving = self.drive_towards(brain, zone_destination, now, dt, zone_run=True)
                replies.extend(driving if driving is not None else
                               self.walk_towards(uid,self.zone_run_waypoint(brain,point,zone_destination,now),dt,
                                                 speed=self.RUN_SPEED,arrival=5))
                continue
            if actor.pop('zone_running',False):
                actor['origin']=point
                self.clear_route(brain)
                if not (visible or investigating):
                    replies.extend(self.stop_walking(uid))
            if not (active or can_fight_rivals or investigating) or now-brain.created<self.WARMUP:
                replies.extend(self.stop_walking(uid))
                brain.phase='waiting'
                brain.target=None
                brain.visible=False;brain.sense_at=0
                brain.opponent=None
                if self.mode=='combat' and now-brain.created>=self.WARMUP:
                    recovery=self.recover(brain,False,None,now,dt)
                    if recovery is not None:replies.extend(recovery)
                    else:
                        following=self.follow_squad(brain,now,dt)
                        if following is not None:replies.extend(following)
                continue
            if self.mode!='combat':
                brain.phase=self.mode
                if self.mode=='patrol':replies.extend(self.patrol(uid,dt))
                continue
            if brain.reload_at:
                brain.phase='reload'
                continue
            if not brain.magazine:
                if not brain.reserve and brain.kit is not None:
                    inventory=brain.kit.inventory
                    ammunition=WEAPONS[brain.weapon].ammunition
                    brain.reserve=inventory.reserve_for(ammunition)
                    inventory.consume(brain.reserve,ammunition)
                if not brain.reserve and brain.kit is not None and brain.kit.select(brain,0):
                    replies.append(self.equipment(uid))
                    continue
                if brain.reserve:
                    brain.phase='reload'
                    brain.reload_at=now+self.RELOAD_SECONDS
                    if self.bots.streamed:replies.extend(self.stop_walking(uid,crouch=True))
                else:
                    brain.phase='empty'
                    looted=self.loot_nearby(brain,now,dt,zone=zone)
                    replies.extend(self.idle(uid,dt,zone) if looted is None else looted)
                continue
            origin=(point[0],point[1],point[2]+150)
            recovery=self.recover(brain,visible,feet,now,dt)
            if recovery is not None:
                replies.extend(recovery)
                continue
            if not visible:
                brain.target=None
                if follows_player:
                    brain.last_known=None
                    brain.phase='follow_squad'
                    replies.extend(self.stop_walking(uid))
                    continue
                if now-brain.contact_at>self.MEMORY_SECONDS:
                    brain.last_known=None
                contact=self.squads.contact(uid,now) if self.squads else None
                if contact and contact[0]>brain.contact_at:
                    brain.contact_at=contact[0]
                    brain.last_known=self.squads.approach(uid,contact[2])
                    brain.contact_phase='squad_search'
                    brain.search_step=-1
                if brain.last_known is not None:
                    brain.phase=brain.contact_phase
                    replies.extend(self.search(uid,brain,dt))
                else:
                    following=self.follow_squad(brain,now,dt)
                    if following is not None:replies.extend(following)
                    else:
                        looted=self.loot_nearby(brain,now,dt,zone=zone)
                        replies.extend(self.idle(uid,dt,zone) if looted is None else looted)
                continue
            if brain.kit is not None and not brain.reload_at and brain.firing is None and brain.kit.select(brain,distance):
                replies.append(self.equipment(uid))
                self.events.append(dict(action='bot_switched_weapon',uid=uid,weapon=brain.weapon))
            is_player = brain.opponent == g.actor_uid
            fire_distance = self.FIRE_DISTANCE if is_player else self.RIVAL_DISTANCE
            if distance>fire_distance:
                if follows_player:
                    replies.extend(self.stop_walking(uid))
                    continue
                brain.phase='chase'
                brain.target=None
                replies.extend(self.walk_towards(uid,brain.last_known,dt,speed=self.RUN_SPEED))
                continue
            if (not follows_player and self.bots.streamed and brain.phase=='cooldown' and now<brain.deadline
                    and brain.firing is None and distance>900):
                angle=math.atan2(feet[1]-point[1],feet[0]-point[0])
                angle+=math.pi/2 if uid%2 else -math.pi/2
                side=(point[0]+250*math.cos(angle),point[1]+250*math.sin(angle),point[2])
                replies.extend(self.walk_towards(uid,side,dt))
                continue
            if not brain.equipped:
                replies.extend(self.stop_walking(uid))
                continue
            if not is_player and now<brain.rival_at-self.AIM_SECONDS:
                replies.extend(self.stop_walking(uid))
                continue
            if brain.phase not in ('aim','cooldown'):
                brain.phase='aim'
                brain.deadline=now+self.AIM_SECONDS+(.08*(uid%5) if self.bots.streamed else 0)
                brain.target=self.aim_at(origin,brain.last_known)
                replies.extend(self.face_target(brain,brain.target,now))
                continue
            if now<brain.deadline:
                if brain.target is not None and (brain.phase=='aim' and now>=brain.facing_at or actor.get('walking')):
                    replies.extend(self.face_target(brain,brain.target,now))
                continue
            if brain.phase=='cooldown':
                brain.phase='aim'
                brain.deadline=now+self.AIM_SECONDS
                brain.target=self.aim_at(origin,brain.last_known)
                replies.extend(self.face_target(brain,brain.target,now))
                continue
            if not is_player and now<brain.rival_at:
                continue
            aim=brain.target
            target=(*feet[:2],feet[2]+90)
            if (aim is None or math.dist(origin,aim)<1 or distance>fire_distance
                    or not self.smoke_clear(origin,target,close_smoke=True)
                    or not self.bullet_clear(origin,aim)):
                brain.phase='search'
                continue
            if self.bots.streamed and sum(other.firing is not None and now<other.stop_at
                                          for other in self.brains.values())>=self.MAX_SIMULTANEOUS_SHOOTERS:
                brain.deadline=now+.12
                continue
            aim=self.smoke_aim(origin,aim)
            brain.magazine-=1
            replies.extend(self.face_target(brain,aim,now))
            replies.append(peer_fire(uid,origin,aim))
            self.hear_shot(origin,now,shooter=uid)
            brain.firing=(origin,aim);brain.stop_at=now+self.SHOT_SECONDS
            brain.phase='cooldown'
            brain.deadline=now+self.FIRE_INTERVAL+(.3 if self.bots.streamed else 0)
            if not is_player:
                interval=(self.ALLY_FIRE_INTERVAL if self.bots.same_team(uid,g.actor_uid)
                          else self.RIVAL_INTERVAL)
                brain.rival_at = now + interval
            # Aim is locked during reaction time: lateral movement can dodge
            # this approximation, rather than granting unavoidable hits.
            impact = (self.player_impact(origin,aim) if is_player else
                      self.actor_impact(origin,aim,feet,target_uid=brain.opponent))
            hit=impact is not None
            self.events.append(dict(action='bot_fire',uid=uid,magazine=brain.magazine,hit=hit))
            if hit:
                replies.extend(self.damage_player(uid,impact,brain.weapon) if is_player else
                               self.damage_rival(uid, brain.opponent, brain.weapon))
        return replies
