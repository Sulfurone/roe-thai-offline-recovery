"""Wall-clock cadence for optional work between ordered client packets.

Input messages are never skipped or reordered. Missed background intervals
are coalesced into one current update, rather than replayed as a backlog.
"""
import math
import struct
import time


class ServiceCadence:
    BACKGROUND_SECONDS = .010
    INTERVALS = dict(position=.05, control=.1, population=.2, landing_loot=.2, world_send=.04, ai=.05, combat=.025,
                     zones=.1, recovery=.05, statistics=5.)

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

    def background_due(self, name, deadline, *, interval=None):
        # Leave deferred work due so it can run after the next input poll.
        return time.perf_counter() < deadline and self.due(name, interval=interval)


class LandingTraffic:
    """Pace entity updates during the first low approach and touchdown."""
    APPROACH_HEIGHT = 3200
    TOUCHDOWN_HEIGHT = 400
    LOOT_HEIGHT = 750
    SETTLE_SECONDS = 6.
    MAX_SECONDS = 18.
    DISTANT_RELEASE_SECONDS = 18.
    INTERVAL = .18
    WORLD_BATCH = 3
    NEAR_LOOT_BATCH = 5
    NEAR_LOOT_DISTANCE = 800

    def __init__(self):
        self.approached_at = None
        self.touched_at = None
        self.last_descent = None
        self.loot_position = None
        self.done = False

    def update(self, game, terrain, now):
        self.loot_position = None
        if self.done or not game.aircraft_continue_route or game.aircraft_exit_at is None:
            return False
        fresh = not game.seated and game.actor_ready and game.has_fresh_self_position(now)
        if fresh and self.touched_at is None:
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
                    if height <= self.LOOT_HEIGHT:
                        self.loot_position = game.self_position
        if fresh and self.touched_at is not None:
            self.loot_position = game.self_position
        if self.approached_at is None:
            return False
        self.done = (now - self.touched_at >= self.SETTLE_SECONDS if self.touched_at is not None
                     else now - self.approached_at >= self.MAX_SECONDS)
        return not self.done

    def world_batch(self, pending, stacks, point):
        # Ground-stack UIDs are independent of peer and vehicle messages.
        # Only promote nearby introductions for items that still exist.
        nearby = []
        for index,(message,body) in enumerate(pending):
            if message != 0x821:
                continue
            stack = stacks.get(struct.unpack_from('>Q',body,4)[0])
            if stack is not None:
                distance = math.dist(point,stack.position)
                if distance <= self.NEAR_LOOT_DISTANCE:
                    nearby.append((distance,index))
        replies = []
        if nearby:
            indices = [index for _,index in sorted(nearby)[:self.NEAR_LOOT_BATCH]]
            replies = [pending[index] for index in indices]
            for index in sorted(indices,reverse=True):
                del pending[index]
        for _ in range(min(self.WORLD_BATCH-len(replies),len(pending))):
            replies.append(pending.popleft())
        return replies

    def defer_distant(self, now, exited_at):
        if self.touched_at is not None:
            return now-self.touched_at<self.DISTANT_RELEASE_SECONDS
        if exited_at is not None and now-exited_at>=90:
            return False
        return not self.done or now-self.approached_at<self.MAX_SECONDS+self.DISTANT_RELEASE_SECONDS
