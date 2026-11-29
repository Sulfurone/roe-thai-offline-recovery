"""Wall-clock cadence for optional work between ordered client packets.

Input messages are never skipped or reordered. Missed background intervals
are coalesced into one current update, rather than replayed as a backlog.
"""
import math
import struct
import time


class ServiceCadence:
    INTERVALS = dict(position=.05, control=.1, population=.2, world_send=.04, ai=.05, combat=.025,
                     zones=.1, capture_flush=1., statistics=5.)

    def __init__(self):
        self.next = {name: 0. for name in self.INTERVALS}
        self.background_wait_until = None

    def background_ready(self, input_ready, now):
        """Give waiting client packets one interval before optional work."""
        if not input_ready:
            self.background_wait_until = None
            return True
        if self.background_wait_until is None:
            self.background_wait_until = now + self.INTERVALS['world_send']
            return False
        if now < self.background_wait_until:
            return False
        self.background_wait_until = now + self.INTERVALS['world_send']
        return True

    def due(self, name, now=None, *, interval=None):
        if interval is None:
            interval = self.INTERVALS[name]
        now = time.monotonic() if now is None else now
        if now < self.next[name]:
            return False
        self.next[name] = now + interval
        return True


class LandingTraffic:
    """Pace entity updates during the first low approach and touchdown."""
    APPROACH_HEIGHT = 3200
    TOUCHDOWN_HEIGHT = 400
    SETTLE_SECONDS = 5.
    MAX_SECONDS = 18.
    INTERVAL = .12
    WORLD_BATCH = 3
    NEAR_LOOT_BATCH = 5
    NEAR_LOOT_DISTANCE = 800

    def __init__(self):
        self.approached_at = None
        self.touched_at = None
        self.last_descent = None
        self.done = False

    def update(self, game, terrain, now):
        if self.done or not game.aircraft_continue_route or game.aircraft_exit_at is None:
            return False
        if (not game.seated and game.actor_ready and game.has_fresh_self_position(now)
                and self.touched_at is None):
            x,y,z = game.self_position
            floor = terrain.height_at(x,y)
            if floor is not None and math.isfinite(floor):
                height = z - floor
                if height <= self.APPROACH_HEIGHT:
                    if self.approached_at is None:
                        self.approached_at = now
                    sample = self.last_descent
                    if sample is None or abs(z - sample[0]) > 65:
                        self.last_descent = (z,now)
                    if height <= self.TOUCHDOWN_HEIGHT or now - self.last_descent[1] >= .75:
                        self.touched_at = now
        if self.approached_at is None:
            return False
        self.done = (now - self.approached_at >= self.MAX_SECONDS
                     or self.touched_at is not None and now - self.touched_at >= self.SETTLE_SECONDS)
        return not self.done

    def world_batch(self, pending, stacks, point):
        # Reorder only consecutive ground-item introductions. Keep removals,
        # vehicle states and bot lifecycle messages in their original order.
        loot = []
        while pending and pending[0][0] == 0x821:
            _,body = pending[0]
            stack = stacks.get(struct.unpack_from('>Q',body,4)[0])
            if stack is None:
                break
            loot.append((math.dist(point,stack.position),pending.popleft()))
        loot.sort(key=lambda entry:entry[0])
        pending.extendleft(packet for _,packet in reversed(loot))
        near = sum(distance <= self.NEAR_LOOT_DISTANCE for distance,_ in loot)
        limit = max(self.WORLD_BATCH,min(self.NEAR_LOOT_BATCH,near))
        return [pending.popleft() for _ in range(min(limit,len(pending)))]
