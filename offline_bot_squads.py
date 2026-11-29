"""Local four-person squads and Thai in-match teammate snapshots.

Team allocation and approach angles follow the PUBG 2019 reference's ideas;
movement, targeting and the wire format use this server's own ROE adapters.
"""
import math
import struct


class BotSquads:
    SIZE = 4
    CONTACT_SECONDS = 8.

    def __init__(self, game, bots, *, size=4):
        if size not in (2,4):raise ValueError('Unsupported squad size')
        self.SIZE=size
        self.ally_count=size-1
        if bots.count < self.ally_count or (bots.count - self.ally_count) % self.SIZE:
            raise ValueError('Squads require three allies and complete enemy teams of four')
        self.game, self.bots = game, bots
        self.teams = {game.actor_uid: 1}
        for index in range(bots.count):
            self.teams[bots.FIRST_UID + index] = 1 if index < self.ally_count else 2 + (index - self.ally_count) // self.SIZE
        self.contacts = {}
        self.next_snapshot = 0.
        self.player_name = b'Player\0'
        bots.squads = self

    def same_team(self, first, second):
        return first in self.teams and second in self.teams and self.teams[first] == self.teams[second]

    def members(self, uid):
        team = self.teams[uid]
        return tuple(member for member, number in self.teams.items() if number == team)

    def alive(self, uid):
        if uid == self.game.actor_uid:
            return self.game.vitals.current > 0
        hp = self.bots.vitals.get(uid)
        # Unspawned roster slots are still aboard the aircraft.
        return hp is None or hp.current > 0

    def position(self, uid):
        if uid == self.game.actor_uid:
            return self.game.vehicle_position if self.game.seated else self.game.player_position
        actor = self.bots.actors.get(uid)
        return actor['position'] if actor else self.game.vehicle_position

    def leader(self, uid):
        return next((member for member in self.members(uid) if self.alive(member)), None)

    def follow_destination(self, uid, now):
        leader = self.leader(uid)
        if leader is None or leader == uid:
            return None
        if leader == self.game.actor_uid:
            if (not self.game.actor_ready or self.game.seated
                    or not self.game.has_fresh_self_position(now)):
                return None
        elif leader not in self.bots.actors or self.bots.actors[leader].get('airborne'):
            return None
        anchor = self.position(leader)
        point = self.position(uid)
        if math.dist(point[:2], anchor[:2]) < 1100:
            return None
        slot = self.members(uid).index(uid)
        angle = math.tau * slot / self.SIZE
        return (anchor[0] + 500 * math.cos(angle), anchor[1] + 500 * math.sin(angle), anchor[2])

    def report(self, observer, target, position, now):
        if self.same_team(observer, target) or not self.alive(target):
            return
        self.contacts[self.teams[observer]] = (now, target, tuple(position))

    def contact(self, uid, now):
        contact = self.contacts.get(self.teams[uid])
        if contact and 0 <= now - contact[0] <= self.CONTACT_SECONDS and self.alive(contact[1]):
            return contact
        return None

    def approach(self, uid, target):
        """Give each squad member its own approach side, without live tracking."""
        slot = self.members(uid).index(uid)
        point = self.position(uid)
        angle = math.atan2(point[1] - target[1], point[0] - target[0]) + (slot - 1.5) * .35
        return (target[0] + 1100 * math.cos(angle), target[1] + 1100 * math.sin(angle), target[2])

    def native_snapshot(self):
        # 0x0D70 -> DD5B60: bounded member count, DD5920 rows, team UID.
        members = self.members(self.game.actor_uid)
        body = struct.pack('>I', len(members))
        for uid in members:
            hp = self.game.vitals if uid == self.game.actor_uid else self.bots.vitals.get(uid)
            health = hp.current if hp is not None else 1000
            name = self.player_name if uid == self.game.actor_uid else (self.bots.name_for(uid) + '\0').encode('ascii')
            point = tuple(round(value) for value in self.position(uid))
            actor=self.bots.actors.get(uid)
            own=uid==self.game.actor_uid
            aboard=(self.game.seated if own else actor is None and self.game.seated
                    and self.game.vehicle_config==4 and self.game.aircraft_exit_at is None)
            vehicle=(getattr(self.game,'map_vehicle_config',self.game.vehicle_config) if own
                     else self.game.vehicle_config) if aboard else 0
            airborne=bool(actor and actor.get('airborne')) if not own else (
                not aboard and self.game.deployment_phase in ('descending','freefall','parachute'))
            body += struct.pack('>QI', uid, len(name)) + name
            # DD5920 +A5 is the EuVehicleTable config ID. Zero overwrites
            # the native map's Chopper/Glider/Car state with Normal.
            body += struct.pack('>3iB5If', *point, 0, 1000, health, 0, 0, vehicle, 0.)
            # The callback derives death from HP. The trailing bytes indicate
            # offline/special states; they are not death flags.
            body += bytes(26)+struct.pack('>BB',0,int(airborne))
        return 0x0d70, body + struct.pack('>Q', 1)

    def tick(self, now):
        if not self.game.actor_ready or now < self.next_snapshot:
            return []
        self.next_snapshot = now + .5
        return [self.native_snapshot()]
