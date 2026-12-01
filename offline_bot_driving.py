"""Short local bot trips with native remote-car state updates."""
from dataclasses import dataclass
import math
import struct
import time

from offline_bots import MOTION_STAND, peer_locomotion, peer_motion
from offline_vehicles import LAND_VEHICLES
from offline_visibility import StaticVisibility


DRIVE_MIN_DISTANCE = 4000
DRIVE_MAX_SPEED = 1400
CAR_HALF_WIDTH = 165
CAR_CLEARANCE = 75
CAR_LOOKAHEAD = 850
CAR_CRAWL_LOOKAHEAD = 325
CAR_BLOCKED_WAIT = 1.5
CAR_STALLED_WAIT = 7.
PICKUP_SECONDS = 20.
BOARD_MAX_SPEED = 250  # cm/s


def car_rotation(heading):
    # The Thai land-vehicle models face local +Y. Navigation headings use +X
    # as zero, so rotate the vehicle's forward axis onto the movement vector.
    half_yaw = (heading - math.pi / 2) / 2
    return (0.,0.,math.sin(half_yaw),math.cos(half_yaw))


def remote_car_motion(uid, tick, position, velocity, heading):
    rotation=car_rotation(heading)
    body = struct.pack('>QIB3iB6f3B4f', uid, tick, 0, *position, 0,
                       *velocity, 0., 0., 0., 0, 0, 0, *rotation)
    return 0x6575, body


@dataclass
class Trip:
    vehicle: int
    destination: tuple
    started: float
    last_update: float
    height_offset: float
    heading: float
    speed: float = 0.
    blocked_at: float | None = None
    progress_at: float = 0.
    distance_to_goal: float = math.inf
    detour_side: int = 1
    zone_run: bool = False

    def retarget(self, destination, now):
        if destination[:2] != self.destination[:2]:
            self.progress_at = now
            self.distance_to_goal = math.inf
        self.destination = destination


class BotDriving:
    def __init__(self, population, bots, visibility):
        self.control = population.control
        self.terrain = population.terrain
        self.bots = bots
        self.visibility = visibility
        self.trips = {}
        self.trip_cursor = 0
        self.retry_at = {}
        self.events = []
        self.passengers = {}
        self.pickup = None

    def summon_passengers(self, car, now):
        self.pickup = car.vehicle_uid, now + PICKUP_SECONDS

    def player_aboard(self, car):
        return car is not None and self.control.active_vehicle==car.vehicle_uid and car.seated

    def occupied_seats(self, car):
        return {seat for vehicle,seat in self.passengers.values() if vehicle==car.vehicle_uid}

    def passenger_seat(self, car):
        occupied=self.occupied_seats(car)
        return next((seat for seat in range(2,LAND_VEHICLES[car.vehicle_config].seats+1)
                     if seat!=car.seat and seat not in occupied), None)

    def pickup_vehicle(self, uid, now):
        if self.pickup is None or self.pickup[1]<now or uid in self.passengers:
            return None
        car=self.control.vehicles.get(self.pickup[0])
        return car if self.player_aboard(car) and self.passenger_seat(car) is not None else None

    def board_passenger(self, uid, car):
        actor=self.bots.actors[uid]
        point=actor['position']
        seat=self.passenger_seat(car)
        if (seat is None or not self.bots.visible(uid)
                or self.control.active_vehicle_speed>BOARD_MAX_SPEED
                or math.dist(point,car.vehicle_position)>LAND_VEHICLES[car.vehicle_config].geton_distance
                or not self.visibility.clear((*point[:2],point[2]+90),
                                             (*car.vehicle_position[:2],car.vehicle_position[2]+90))):
            return []
        self.passengers[uid]=(car.vehicle_uid,seat)
        actor['vehicle_config']=car.vehicle_config
        actor['position']=car.vehicle_position
        for field in ('ground_wire_position','motion_end','walking'):
            actor.pop(field,None)
        return [car.board_notice(uid,seat)]

    def sync_passengers(self, now, enabled=True):
        if self.pickup is not None:
            vehicle,until=self.pickup
            if not enabled or now>until or not self.player_aboard(self.control.vehicles.get(vehicle)):
                self.pickup=None
        replies=[]
        for uid,(vehicle,seat) in tuple(self.passengers.items()):
            car=self.control.vehicles.get(vehicle)
            actor=self.bots.actors.get(uid)
            if enabled and actor is not None and self.bots.vitals[uid].current and self.player_aboard(car):
                actor['position']=car.vehicle_position
                continue
            del self.passengers[uid]
            if actor is None:
                continue
            position=actor['position']
            if car is not None:
                angle=(self.control.entry_side or 0) + (seat-1)*math.pi/2
                position=self.control.find_exit(car,angle=angle) or car.vehicle_position
            replies.extend(self.leave_peer(uid,car,seat,position,self.bots.motion_tick(now)))
        return replies

    def leave_peer(self, uid, car, seat, position, tick):
        actor=self.bots.actors.get(uid)
        if actor is None:
            return [car.leave_notice(uid,seat,position)] if car is not None else []
        for field in ('vehicle_config','walking','motion_end','crouched','swim_motion_action','distant_motion_at'):
            actor.pop(field,None)
        actor['position']=actor['origin']=actor['ground_wire_position']=position
        if car is None:
            return []
        # Clear the pre-board path before detaching, then put the remote actor
        # back in standing locomotion even if it has no immediate move order.
        replies=[peer_motion(uid,position,tick,reset=True),car.leave_notice(uid,seat,position)]
        if self.bots.vitals[uid].current:
            actor['sequence']=(actor['sequence']+1)&0xffffffff
            replies.append(peer_locomotion(uid,position,position,actor['sequence'],0,
                                           actor.get('heading',0),tick,tick+1,action=MOTION_STAND))
        return replies

    def approach(self, uid, destination, now, *, reach=2400):
        point = self.bots.actors[uid]['position']
        distance = math.dist(point[:2], destination[:2])
        if distance < DRIVE_MIN_DISTANCE or now < self.retry_at.get(uid, 0):
            return None
        return min((car for car in self.control.vehicles.values()
                    if car.vehicle_config in LAND_VEHICLES and car.vehicle_initialized
                    and not car.seated and car.vehicle_uid not in self.control.bot_drivers
                    and abs(point[2] - car.vehicle_position[2]) <= (900 if reach>2400 else 220)
                    and math.dist(point[:2], car.vehicle_position[:2]) <= reach
                    and math.dist(car.vehicle_position[:2], destination[:2]) <= distance + reach/3),
                   key=lambda car: math.dist(point, car.vehicle_position), default=None)

    def board(self, uid, car, destination, now, *, zone_run=False):
        actor = self.bots.actors[uid]
        start = actor['position']
        end = car.vehicle_position
        floor = self.terrain.height_at(*end[:2])
        if (floor is None or not math.isfinite(floor) or car.seated
                or car.vehicle_uid in self.control.bot_drivers
                or math.dist(start, end) > LAND_VEHICLES[car.vehicle_config].geton_distance
                or not self.visibility.clear((*start[:2], start[2] + 100), (*end[:2], end[2] + 100))):
            return []
        heading = math.atan2(destination[1] - end[1], destination[0] - end[0])
        remaining = math.dist(end[:2],destination[:2])
        trip = Trip(car.vehicle_uid,destination,now,now,end[2]-floor,heading,
                    progress_at=now,distance_to_goal=remaining,zone_run=zone_run)
        first_step = self.route_step(trip,end,heading,remaining,350,.25)
        if first_step is None:
            self.retry_at[uid] = now+3
            return []
        trip.heading = first_step[1]
        self.trips[uid] = trip
        self.control.bot_drivers[car.vehicle_uid] = uid
        actor['vehicle_config'] = car.vehicle_config
        actor.pop('ground_wire_position', None)
        actor['position'] = end
        return [car.owner_sync(uid), car.board_notice(uid, seat=1)]

    def destination_step(self, car_uid, start, heading, distance, lookahead, height_offset):
        forward = (math.cos(heading), math.sin(heading))
        side = (-forward[1], forward[0])
        count = max(1, math.ceil(lookahead / 125))
        margin = CAR_HALF_WIDTH - CAR_CLEARANCE
        terrain_at = self.terrain.height_at
        previous = start[2] - height_offset
        end = None
        samples = sorted({distance, *(lookahead * i / count for i in range(1, count + 1))})
        last = 0
        for length in samples:
            x, y = (a + b * length for a, b in zip(start, forward))
            heights = [terrain_at(x + side[0] * offset, y + side[1] * offset)
                       for offset in (-CAR_HALF_WIDTH, 0, CAR_HALF_WIDTH)]
            if any(height is None or not math.isfinite(height) or height < 6500 for height in heights):
                return None
            center = heights[1]
            if abs(center - previous) > 15 + (length - last) * .35 or max(heights) - min(heights) > 100:
                return None
            ahead = (x, y, center + height_offset)
            if length == distance:
                end = tuple(map(round, ahead))
            previous, last = center, length
        for offset in (-margin, margin):
            dx, dy = (value * offset for value in side)
            ray_start = (start[0] + dx, start[1] + dy, start[2] + 100)
            ray_end = (ahead[0] + dx, ahead[1] + dy, ahead[2] + 100)
            if not self.visibility.clear(ray_start, ray_end, padding=CAR_CLEARANCE):
                return None
        for other in self.control.vehicles.values():
            if other.vehicle_uid == car_uid or not other.vehicle_initialized:
                continue
            if StaticVisibility.distance_to_segment(other.vehicle_position, start, ahead) < 400:
                return None
        return end

    def park(self, uid, car, trip, now, tick, reason):
        del self.trips[uid]
        self.control.bot_drivers.pop(trip.vehicle, None)
        self.retry_at[uid] = now + 20
        self.events.append(dict(action='bot_parked',uid=uid,vehicle_uid=trip.vehicle,reason=reason,
                                driving_seconds=round(now-trip.started,2),
                                remaining_cm=round(math.dist(car.vehicle_position[:2],trip.destination[:2]))
                                if car is not None else None))
        actor = self.bots.actors.get(uid)
        if car is None:
            if actor is not None:
                actor.pop('vehicle_config', None)
            return []
        position = self.control.find_exit(car, angle=trip.heading + math.pi / 2) or car.vehicle_position
        return [remote_car_motion(trip.vehicle, tick, car.vehicle_position, (0., 0., 0.), trip.heading),
                *self.leave_peer(uid,car,1,position,tick),car.owner_sync(0)]

    def route_step(self, trip, start, desired, remaining, speed, elapsed):
        turn = math.remainder(desired-trip.heading,math.tau)
        aim = trip.heading + max(-.65,min(.65,turn))
        side = trip.detour_side
        for angle, pace, preview, offsets in (
                (aim,speed,CAR_LOOKAHEAD,(0., .38*side, -.38*side, .68*side, -.68*side)),
                (trip.heading,min(speed,350),CAR_CRAWL_LOOKAHEAD,
                 (0., .45*side, -.45*side, .9*side, -.9*side, 1.35*side, -1.35*side))):
            distance = pace*elapsed
            lookahead = max(distance,min(preview,remaining-450))
            for offset in offsets:
                heading = angle+offset
                end = self.destination_step(trip.vehicle,start,heading,distance,lookahead,trip.height_offset)
                if end is not None:
                    if offset:
                        trip.detour_side = 1 if offset>0 else -1
                    return end,heading,pace
        return None

    def tick(self, now, tick, enabled, should_dismount, *, budget=None):
        replies = []
        self.events = []
        trips=tuple(self.trips.items())
        if not trips:
            return replies
        start=self.trip_cursor%len(trips)
        deadline=None if budget is None else time.perf_counter()+budget
        for index,(uid,trip) in enumerate(trips[start:]+trips[:start]):
            if index and deadline is not None and time.perf_counter()>=deadline:
                break
            self.trip_cursor+=1
            car = self.control.vehicles.get(trip.vehicle)
            actor = self.bots.actors.get(uid)
            if (not enabled or car is None or actor is None or not self.bots.visible(uid)
                    or not self.bots.vitals[uid].current):
                replies.extend(self.park(uid, car, trip, now, tick,'inactive'))
                continue
            elapsed = now - trip.last_update
            if elapsed < .18:
                continue
            elapsed = min(elapsed, .5)
            trip.last_update = now
            start = car.vehicle_position
            dx, dy = (trip.destination[i] - start[i] for i in range(2))
            remaining = math.hypot(dx, dy)
            reason = 'arrived' if remaining<=550 else should_dismount(uid,start)
            if reason:
                replies.extend(self.park(uid, car, trip, now, tick,reason))
                continue
            if remaining <= trip.distance_to_goal-250:
                trip.distance_to_goal = remaining
                trip.progress_at = now
            elif now-trip.progress_at >= CAR_STALLED_WAIT:
                replies.extend(self.park(uid, car, trip, now, tick,'no_progress'))
                continue
            speed = min(DRIVE_MAX_SPEED, trip.speed + 560 * elapsed, max(260, remaining - 450))
            step = self.route_step(trip,start,math.atan2(dy,dx),remaining,speed,elapsed)
            if step is None:
                if trip.blocked_at is None:
                    trip.blocked_at = now
                    trip.speed = 0
                    replies.append(remote_car_motion(trip.vehicle,tick,start,(0.,0.,0.),trip.heading))
                elif now-trip.blocked_at>=CAR_BLOCKED_WAIT:
                    replies.extend(self.park(uid, car, trip, now, tick,'blocked'))
                continue
            end,heading,speed = step
            trip.blocked_at = None
            velocity = tuple((b - a) / elapsed for a, b in zip(start, end))
            car.vehicle_position = actor['position'] = end
            car.vehicle_rotation = car_rotation(heading)
            actor['heading'] = trip.heading = heading
            trip.speed = speed
            replies.append(remote_car_motion(trip.vehicle, tick, end, velocity, heading))
        return replies
