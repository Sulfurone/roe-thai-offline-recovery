"""Local bot insertion along the aircraft route, independent of the player."""
from collections import deque
from dataclasses import dataclass
import math
import random

from offline_bots import PEER_TICK_MS, peer_locomotion, peer_motion
from offline_peer_messages import peer_parachute_open


# 0x25 remote action table: stand, freefall, and parachute respectively.
DESCENT_ACTION = {'landed': 1, 'freefall': 4, 'parachute': 29}


@dataclass(frozen=True)
class Descent:
    start: tuple
    landing: tuple
    jump_at: float

    def sample(self, now):
        elapsed = max(0, now - self.jump_at)
        height = self.start[2] - self.landing[2]
        # Freefall until the deployment altitude, then a slower descent.
        freefall = max(0, height - 11000) / 4800
        duration = freefall + min(height, 11000) / 900
        progress = min(1, elapsed / duration)
        drop = min(height, min(elapsed, freefall) * 4800 + max(0, elapsed - freefall) * 900)
        x, y = (round(a + (b - a) * progress) for a, b in zip(self.start[:2], self.landing[:2]))
        phase = 'landed' if elapsed >= duration else 'parachute' if elapsed >= freefall else 'freefall'
        return (x, y, round(self.start[2] - drop)), phase

    def position_at(self, now):
        position, phase = self.sample(now)
        return position, phase == 'landed'


class BotInsertion:
    CANOPY_CUE_DELAY = .25

    def __init__(self, population):
        self.population = population
        self.game = population.control.gameplay
        self.bots = population.bots
        self.rng = random.Random(f'{population.seed}:bot-drops')
        self.unplanned = deque((index, 0) for index in range(self.bots.count))
        self.routes = {}
        self.anchors = None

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
        groups = max(1, math.ceil(self.bots.count / 3))
        for _ in range(min(4, len(self.unplanned))):
            index, attempt = self.unplanned.popleft()
            fraction = .08 + .8 * (index // 3 + .5) / groups
            choices = sorted(self.anchors, key=lambda anchor: abs(anchor[0] - fraction))
            share, launch = choices[attempt % len(choices)]
            landing = self.population.choose_spot(launch, self.rng, peer=True,
                accept=lambda point: launch[2] - point[2] >= 2000)
            if landing is None:
                self.unplanned.append((index, attempt + 1))
                continue
            jump_at = self.started + min(self.duration, self.duration * share + self.rng.uniform(0, 1.5))
            launch = self.aircraft_at((jump_at - self.started) / self.duration)
            self.routes[self.bots.FIRST_UID + index] = Descent(launch, landing, jump_at)

    def move_peer(self, uid, descent, now, *, announce=False):
        actor = self.bots.actors[uid]
        position, phase = descent.sample(now)
        previous_phase = actor.get('descent_phase')
        start = position if announce else actor['position']
        tick = self.bots.motion_tick(now) if self.bots.motion_tick else max(1, round((now - self.started) * 1000 / PEER_TICK_MS))
        profile_changed = actor.pop('descent_needs_pose', False)
        refresh_pose = announce or phase != previous_phase or profile_changed
        first_tick = tick if announce else max(1, actor.get('descent_tick', tick - 1) + 1)
        replies = []
        if any(abs(a - b) > 32767 for a, b in zip(start, position)):
            replies.append(peer_motion(uid, position, tick))
            start = position
            first_tick = max(tick, first_tick)
            refresh_pose = True
        heading = math.atan2(descent.landing[1] - descent.start[1], descent.landing[0] - descent.start[0])
        next_tick = max(tick, first_tick + 1)
        speed = min(65535, round(math.dist(start, position) * 1000 / ((next_tick - first_tick) * PEER_TICK_MS)))
        action = DESCENT_ACTION[phase] if refresh_pose else 0
        actor['sequence'] += 1
        # Speed zero invokes the native single-waypoint path. Keep the end
        # waypoint when it carries a pose, even on the first stationary sample.
        replies.append(peer_locomotion(uid, start, position, actor['sequence'], max(speed, 1 if action else 0), heading,
                                       first_tick, next_tick, end_action=action, airborne=True))
        if action == DESCENT_ACTION['parachute']:
            actor['canopy_cue_at'] = now + self.CANOPY_CUE_DELAY
        if phase != 'parachute':
            actor.pop('canopy_cue_at', None)
        elif now >= actor.get('canopy_cue_at', math.inf):
            replies.append(peer_parachute_open(uid))
            del actor['canopy_cue_at']
        actor['descent_tick'] = next_tick
        return replies

    def tick(self, now):
        if self.anchors is None:
            if self.game.route_started is None or self.game.route_origin is None:
                return []
            self.start()
        if not self.anchors:
            return []
        self.plan()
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
            if uid in spectators:
                replies.extend(self.move_peer(uid, descent, now))
            actor.update(position=position, airborne=not landed, descent_phase=phase)
            if landed:
                actor['landed_at'] = now
                del self.routes[uid]
        replies.extend(self.bots.update_interest(self.game.player_position, now))
        for uid in sorted(self.bots.active - spectators):
            if uid in self.routes and self.bots.actors[uid]['airborne']:
                replies.extend(self.move_peer(uid, self.routes[uid], now, announce=True))
        replies.extend(self.bots.tick(self.population, now))
        return replies
