"""Local bot insertion along the aircraft route, independent of the player."""
from collections import deque
from dataclasses import dataclass
import math
import random

from offline_bots import PEER_TICK_MS, peer_locomotion, peer_motion
from offline_peer_messages import peer_glider_open


# Action 24 is the native trajectory event recorded on aircraft exit.
EXIT_AIRCRAFT = 24
STAND = 1
FREEFALL_SPEED = 3000
GLIDE_SPEED = 900
GLIDER_OPEN_HEIGHT = 11000


@dataclass(frozen=True)
class Descent:
    start: tuple
    landing: tuple
    jump_at: float

    @property
    def freefall_duration(self):
        height = self.start[2] - self.landing[2]
        return max(0, height - GLIDER_OPEN_HEIGHT) / FREEFALL_SPEED

    def sample(self, now):
        elapsed = max(0, now - self.jump_at)
        height = self.start[2] - self.landing[2]
        freefall = self.freefall_duration
        glide = min(height, GLIDER_OPEN_HEIGHT) / GLIDE_SPEED
        freefall_elapsed = min(elapsed, freefall)
        glide_elapsed = min(glide, max(0, elapsed - freefall))
        # The open glider covers more ground per second while losing altitude slower.
        glide_weight = 1.6
        progress = (freefall_elapsed + glide_weight * glide_elapsed) / (freefall + glide_weight * glide)
        drop = min(height, freefall_elapsed * FREEFALL_SPEED + glide_elapsed * GLIDE_SPEED)
        x, y = (round(a + (b - a) * progress) for a, b in zip(self.start[:2], self.landing[:2]))
        phase = 'landed' if elapsed >= freefall + glide else 'gliding' if elapsed >= freefall else 'freefall'
        return (x, y, round(self.start[2] - drop)), phase

    def position_at(self, now):
        position, phase = self.sample(now)
        return position, phase == 'landed'


class BotInsertion:
    GLIDER_CUE_DELAY = .25
    NEARBY_RANGE = 25000
    DISTANT_UPDATE_INTERVAL = 1.
    LANDING_INTEREST_RANGE = 30000
    INTRODUCTION_INTERVAL = .45

    def __init__(self, population):
        self.population = population
        self.game = population.control.gameplay
        self.bots = population.bots
        # Announce every participant during insertion. Retaining their native
        # actors prevents later interest entry from looking like a late spawn.
        self.bots.keep_loaded = True
        self.rng = random.Random(f'{population.seed}:bot-drops')
        self.unplanned = deque((index, 0) for index in range(self.bots.count))
        self.squads = self.bots.squads
        if self.squads:
            self.unplanned = deque((index, 0) for index in range(self.squads.ally_count, self.bots.count))
        self.group_drops = {}
        self.next_allies_plan = 0.
        self.routes = {}
        self.anchors = None
        self.staged = False
        self.defer_distant = False
        self.next_introduction_at = 0.

    def start(self):
        self.origin = self.game.route_origin
        self.endpoint = self.game.aircraft_route_end
        self.started = self.game.route_started
        self.duration = math.dist(self.origin, self.endpoint) / self.game.aircraft_route_speed
        if not self.duration:
            self.anchors = []
            return
        self.anchors = []
        for index in range(2, 23):
            fraction = index / 25
            position = self.aircraft_at(fraction)
            height = self.population.terrain.height_at(*position[:2])
            if height is not None and 6499.99 <= height < position[2] - 2000:
                self.anchors.append((fraction, position))

    def aircraft_at(self, fraction):
        return tuple(round(a + (b - a) * fraction) for a, b in zip(self.origin, self.endpoint))

    def plan(self):
        groups = max(1, (self.bots.count-self.squads.ally_count)//self.squads.SIZE if self.squads else self.bots.count)
        for _ in range(min(4, len(self.unplanned))):
            index, attempt = self.unplanned.popleft()
            group = (index-self.squads.ally_count)//self.squads.SIZE if self.squads else index
            if self.squads and group in self.group_drops:
                launch,anchor,jump_at=self.group_drops[group]
                landing=self.nearby_landing(anchor,index%4)
                if landing is None:
                    self.unplanned.append((index,attempt+1))
                    continue
                self.routes[self.bots.FIRST_UID+index]=Descent(launch,landing,jump_at)
                continue
            fraction = .08 + .8 * (group + .5) / groups
            choices = sorted(self.anchors, key=lambda anchor: abs(anchor[0] - fraction))
            share, launch = choices[attempt % len(choices)]
            approach = launch
            if attempt < 4:
                heading = self.rng.uniform(0, math.tau)
                distance = self.rng.uniform(25000, 38000)
                approach = (round(launch[0] + distance * math.cos(heading)),
                            round(launch[1] + distance * math.sin(heading)), launch[2])
            landing = self.population.choose_spot(approach, self.rng, peer=True,
                accept=lambda point: launch[2] - point[2] >= 2000)
            if landing is None:
                self.unplanned.append((index, attempt + 1))
                continue
            jump_at = self.started + min(self.duration, self.duration * share + self.rng.uniform(0, 1.5))
            launch = self.aircraft_at((jump_at - self.started) / self.duration)
            self.routes[self.bots.FIRST_UID + index] = Descent(launch, landing, jump_at)
            if self.squads:self.group_drops[group]=(launch,landing,jump_at)

    def nearby_landing(self, anchor, slot):
        walkable = getattr(self.population.terrain, 'peer_walkable', self.population.terrain.height_at)
        for attempt in range(64):
            angle=math.tau*(slot/4+attempt/16)
            distance=500+250*(attempt//8)
            x,y=round(anchor[0]+distance*math.cos(angle)),round(anchor[1]+distance*math.sin(angle))
            height=walkable(x,y)
            if height is None or not math.isfinite(height) or height<6499.99:continue
            point=(x,y,round(height)+5)
            if abs(point[2]-anchor[2])>1000:continue
            sight=self.population.peer_visibility
            if sight is None or sight.walk(point,point) is not None:return point
        # Larger compounds may cover the entire close formation. Use the
        # normal collision-screened outdoor placement search in that case.
        return self.population.choose_spot(anchor,self.rng,peer=True,
            accept=lambda point: abs(point[2]-anchor[2])<=1000)

    def plan_allies(self, now):
        exited=self.game.aircraft_exit_at
        if not self.squads or exited is None or now<self.next_allies_plan:return
        self.next_allies_plan=now+.5
        # Exit follows the human's manual jump or the aircraft end timer.
        anchor=self.game.player_position
        height=self.population.terrain.height_at(*anchor[:2])
        if height is None or height<6499.99:return
        ground=(*anchor[:2],round(height)+5)
        launch=self.aircraft_at(min(1,max(0,(exited-self.started)/self.duration)))
        projected=ground
        lead=min(16000,max(0,(anchor[2]-height-3000)*.3))
        if lead and self.origin[:2]!=self.endpoint[:2]:
            dx,dy=(anchor[i]-launch[i] for i in range(2))
            if math.hypot(dx,dy)<4000:
                dx,dy=(self.endpoint[i]-self.origin[i] for i in range(2))
            length=math.hypot(dx,dy)
            x,y=round(anchor[0]+lead*dx/length),round(anchor[1]+lead*dy/length)
            floor=self.population.terrain.height_at(x,y)
            if floor is not None and 6499.99<=floor<launch[2]-2000:
                projected=(x,y,round(floor)+5)
        for slot in range(self.squads.ally_count):
            uid=self.bots.FIRST_UID+slot
            actor=self.bots.actors.get(uid)
            if actor is not None and not actor.get('airborne'):continue
            old=self.routes.get(uid)
            # Keep the validated landing once the glider is low. Rebuilding
            # its full descent every half-second can move a nearly landed
            # teammate through a hill or building as the player moves.
            if old and old.sample(now)[0][2]-old.landing[2]<3000:
                continue
            landing=self.nearby_landing(projected,slot+1)
            if landing is None and projected!=ground:
                landing=self.nearby_landing(ground,slot+1)
            if landing is None:continue
            self.routes[uid]=Descent(old.start if old else launch,landing,exited+slot*.15)

    def move_peer(self, uid, descent, now, *, announce=False):
        actor = self.bots.actors[uid]
        position, phase = descent.sample(now)
        previous_phase = actor.get('descent_phase')
        start = position if announce else actor.get('descent_wire_position',actor['position'])
        tick = self.bots.motion_tick(now) if self.bots.motion_tick else max(1, round((now - self.started) * 1000 / PEER_TICK_MS))
        profile_changed = actor.pop('descent_needs_pose', False)
        reset_pose = announce or profile_changed
        first_tick = tick if announce else max(1, actor.get('descent_tick', tick - 1) + 1)
        replies = []
        if any(abs(a - b) > 32767 for a, b in zip(start, position)):
            replies.append(peer_motion(uid, position, tick))
            start = position
            first_tick = max(tick, first_tick)
            reset_pose = True
        heading = math.atan2(descent.landing[1] - descent.start[1], descent.landing[0] - descent.start[0])
        next_tick = max(tick, first_tick + 1)
        speed = min(65535, round(math.dist(start, position) * 1000 / ((next_tick - first_tick) * PEER_TICK_MS)))
        action = STAND if phase == 'landed' else EXIT_AIRCRAFT if reset_pose else 0
        actor['sequence'] += 1
        # Speed zero invokes the native single-waypoint path. Keep the end
        # waypoint when it carries a pose, even on the first stationary sample.
        replies.append(peer_locomotion(uid, start, position, actor['sequence'], max(speed, 1 if action else 0), heading,
                                       first_tick, next_tick, end_action=action, airborne=True))
        if phase == 'gliding' and (reset_pose or phase != previous_phase):
            actor['glider_cue_at'] = now + self.GLIDER_CUE_DELAY
        if phase != 'gliding':
            actor.pop('glider_cue_at', None)
        elif now >= actor.get('glider_cue_at', math.inf):
            replies.append(peer_glider_open(uid))
            del actor['glider_cue_at']
        actor['descent_tick'] = next_tick
        actor['descent_wire_position'] = position
        actor['descent_sent_at'] = now
        return replies

    def tick(self, now, *, quiet=False, settling=False):
        if self.anchors is None:
            if self.game.route_started is None or self.game.route_origin is None:
                return []
            self.start()
        if not self.anchors:
            return []
        self.plan()
        self.plan_allies(now)
        replies = []
        spectators = self.bots.active.copy()
        for uid, descent in list(self.routes.items()):
            if now < descent.jump_at:
                continue
            position, phase = descent.sample(now)
            landed = phase == 'landed'
            actor = self.bots.actors.get(uid)
            if actor is None:
                actor = dict(origin=descent.landing, sequence=1, created=now, retry=0)
                self.bots.actors[uid] = actor
            ally = self.squads and self.squads.same_team(uid,self.game.actor_uid)
            nearby = ally or math.dist(self.game.player_position[:2],position[:2])<=self.NEARBY_RANGE
            if quiet or settling:
                interval = .5 if ally else 1. if nearby else 2.
            else:
                interval = 0. if nearby else self.DISTANT_UPDATE_INTERVAL
            if uid in spectators and (phase!=actor.get('descent_phase')
                    or actor.get('descent_needs_pose') or now>=actor.get('glider_cue_at',math.inf)
                    or now-actor.get('descent_sent_at',-math.inf)>=interval):
                replies.extend(self.move_peer(uid, descent, now))
            actor.update(position=position, airborne=not landed, descent_phase=phase)
            if landed:
                actor['origin'] = position
                actor['landed_at'] = now
                actor.pop('descent_wire_position',None)
                actor.pop('descent_sent_at',None)
                del self.routes[uid]
        if quiet:
            return replies
        if not self.staged:
            replies.extend(self.bots.update_interest(self.game.player_position,now))
        elif now>=self.next_introduction_at:
            radius=(self.bots.ENTER_RANGE if settling else
                    self.LANDING_INTEREST_RANGE if self.defer_distant else None)
            position=self.game.self_position or self.game.player_position
            introduction=self.bots.update_interest(position,now,radius=radius,max_new=1)
            if self.bots.active - spectators:
                self.next_introduction_at=now+self.INTRODUCTION_INTERVAL
            replies.extend(introduction)
        for uid in sorted(self.bots.active - spectators):
            if uid in self.routes and self.bots.actors[uid]['airborne']:
                replies.extend(self.move_peer(uid, self.routes[uid], now, announce=True))
        if not settling:
            replies.extend(self.bots.tick(self.population,now,retry_limit=1 if self.staged else None))
        return replies
