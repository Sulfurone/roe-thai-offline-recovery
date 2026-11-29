"""Short local bot trips with native remote-car state updates."""
from dataclasses import dataclass
import math
import struct

from offline_vehicles import LAND_VEHICLES


DRIVE_MIN_DISTANCE = 4000
DRIVE_MAX_SPEED = 1400


def remote_car_motion(uid, tick, position, velocity, heading):
    # 6575 applies a remote physics sample with velocity, angular velocity,
    # and an XYZW orientation quaternion after the packed position fields.
    rotation = (0., 0., math.sin(heading / 2), math.cos(heading / 2))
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


class BotDriving:
    def __init__(self, population, bots, visibility):
        self.control = population.control
        self.terrain = population.terrain
        self.bots = bots
        self.visibility = visibility
        self.trips = {}
        self.retry_at = {}

    def approach(self, uid, destination, now):
        point = self.bots.actors[uid]['position']
        distance = math.dist(point[:2], destination[:2])
        if distance < DRIVE_MIN_DISTANCE or now < self.retry_at.get(uid, 0):
            return None
        return min((car for car in self.control.vehicles.values()
                    if car.vehicle_config in LAND_VEHICLES and car.vehicle_initialized
                    and not car.seated and car.vehicle_uid not in self.control.bot_drivers
                    and abs(point[2] - car.vehicle_position[2]) <= 220
                    and math.dist(point[:2], car.vehicle_position[:2]) <= 2400
                    and math.dist(car.vehicle_position[:2], destination[:2]) <= distance + 500),
                   key=lambda car: math.dist(point, car.vehicle_position), default=None)

    def board(self, uid, car, destination, now):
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
        self.trips[uid] = Trip(car.vehicle_uid, destination, now, now, end[2] - floor, heading)
        self.control.bot_drivers[car.vehicle_uid] = uid
        actor['vehicle_config'] = car.vehicle_config
        actor.pop('ground_wire_position', None)
        actor['position'] = end
        return [car.owner_sync(uid), car.board_notice(uid, seat=1)]

    def destination_step(self, start, heading, distance, height_offset):
        x, y, z = start
        end_x = x + distance * math.cos(heading)
        end_y = y + distance * math.sin(heading)
        middle = self.terrain.height_at((x + end_x) / 2, (y + end_y) / 2)
        floor = self.terrain.height_at(end_x, end_y)
        if (middle is None or floor is None or not (math.isfinite(middle) and math.isfinite(floor))
                or min(middle, floor) < 6500
                or max(abs(middle + height_offset - z), abs(floor - middle)) > 25 + distance * .25):
            return None
        end = (round(end_x), round(end_y), round(floor + height_offset))
        if not self.visibility.clear((x, y, z + 110), (*end[:2], end[2] + 110), padding=90):
            return None
        return end

    def park(self, uid, car, trip, now, tick):
        del self.trips[uid]
        self.control.bot_drivers.pop(trip.vehicle, None)
        self.retry_at[uid] = now + 20
        actor = self.bots.actors.get(uid)
        if car is None:
            if actor is not None:
                actor.pop('vehicle_config', None)
            return []
        position = self.control.find_exit(car, angle=trip.heading + math.pi / 2)
        if position is None:
            position = car.vehicle_position
        if actor is not None:
            actor.pop('vehicle_config', None)
            actor['position'] = actor['origin'] = position
            actor.pop('ground_wire_position', None)
            actor.pop('motion_end', None)
            actor.pop('walking', None)
        return [remote_car_motion(trip.vehicle, tick, car.vehicle_position, (0., 0., 0.), trip.heading),
                car.leave_notice(uid, seat=1, position=position), car.owner_sync(0)]

    def tick(self, now, tick, enabled):
        replies = []
        for uid, trip in tuple(self.trips.items()):
            car = self.control.vehicles.get(trip.vehicle)
            actor = self.bots.actors.get(uid)
            if (not enabled or car is None or actor is None or not self.bots.visible(uid)
                    or not self.bots.vitals[uid].current or now - trip.started >= 45):
                replies.extend(self.park(uid, car, trip, now, tick))
                continue
            elapsed = now - trip.last_update
            if elapsed < .18:
                continue
            elapsed = min(elapsed, .5)
            trip.last_update = now
            start = car.vehicle_position
            dx, dy = (trip.destination[i] - start[i] for i in range(2))
            remaining = math.hypot(dx, dy)
            if remaining <= 550:
                replies.extend(self.park(uid, car, trip, now, tick))
                continue
            desired = math.atan2(dy, dx)
            turn = max(-.65, min(.65, math.remainder(desired - trip.heading, math.tau)))
            speed = min(DRIVE_MAX_SPEED, trip.speed + 560 * elapsed, max(260, remaining - 450))
            for offset in (0., .45, -.45, .95, -.95):
                heading = trip.heading + turn + offset
                end = self.destination_step(start, heading, speed * elapsed, trip.height_offset)
                if end is not None:
                    break
            if end is None:
                replies.extend(self.park(uid, car, trip, now, tick))
                continue
            velocity = tuple((b - a) / elapsed for a, b in zip(start, end))
            car.vehicle_position = actor['position'] = end
            actor['heading'] = trip.heading = heading
            trip.speed = speed
            replies.append(remote_car_motion(trip.vehicle, tick, end, velocity, heading))
        return replies
