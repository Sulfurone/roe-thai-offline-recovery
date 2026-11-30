"""Local four-person squads and Thai in-match teammate snapshots.

Team allocation and approach angles follow the PUBG 2019 reference's ideas;
movement, targeting and the wire format use this server's own ROE adapters.
"""
import math
import struct

from offline_gameplay import QUICK_PING_REQUEST
from offline_peer_messages import ACTOR_ALIVE, ACTOR_END_RESCUE, actor_status
from offline_vehicles import LAND_VEHICLES


MAP_MARK_REQUEST = 0x0d71
MAP_MARK_BODY = struct.Struct('>3iBI')


class BotSquads:
    SIZE = 4
    CONTACT_SECONDS = 8.
    RESCUE_SECONDS = 8
    WAYPOINT_ARRIVAL = 250
    WAYPOINT_SECONDS = 60.

    def __init__(self, game, bots, *, size=4, auto_fill=True):
        if size not in (2,4):raise ValueError('Unsupported squad size')
        self.SIZE=size
        self.ally_count=size-1 if auto_fill else 0
        if bots.count < self.ally_count or (bots.count - self.ally_count) % self.SIZE:
            raise ValueError('Roster must contain complete opposing squads')
        self.game, self.bots = game, bots
        self.teams = {game.actor_uid: 1}
        for index in range(bots.count):
            self.teams[bots.FIRST_UID + index] = 1 if index < self.ally_count else 2 + (index - self.ally_count) // self.SIZE
        self.contacts = {}
        self.next_snapshot = 0.
        self.rescues = {}
        self.external_recovery = False
        self.recovery_events = []
        self.bleed_next = {}
        self.visibility = None
        self.player_name = b'Player\0'
        self.player_map_mark = (0, 0)
        self.player_waypoint = None
        self.player_waypoint_until = 0.
        bots.squads = self
        from offline_vitals import Vitals
        for uid in self.teams:
            if uid != game.actor_uid:bots.vitals.setdefault(uid,Vitals())
            self.health(uid).knock_allowed = lambda uid=uid: self.can_knock(uid)

    def health(self, uid):
        return self.game.vitals if uid == self.game.actor_uid else self.bots.vitals[uid]

    def standing(self, uid):
        return self.health(uid).current > 0

    def can_knock(self, uid):
        return any(other != uid and self.standing(other) for other in self.members(uid))

    def knock_notice(self, uid, killer, weapon, headshot=False):
        from offline_match_status import room_kill_broadcast, survivor_count
        def name(member):
            if member == self.game.actor_uid:return self.player_name.rstrip(b'\0')
            return self.bots.name_for(member).encode('ascii') if member in self.teams else b''
        return [room_kill_broadcast(killer or 0,name(killer),uid,name(uid),weapon or 0,
                                   survivor_count(self.game,self.bots),headshot=headshot,
                                   vehicle_impact=weapon in LAND_VEHICLES,knocked=True)]

    def same_team(self, first, second):
        return first in self.teams and second in self.teams and self.teams[first] == self.teams[second]

    def members(self, uid):
        team = self.teams[uid]
        return tuple(member for member, number in self.teams.items() if number == team)

    def alive(self, uid):
        if uid == self.game.actor_uid:
            return self.game.vitals.alive
        hp = self.bots.vitals.get(uid)
        # Unspawned roster slots are still aboard the aircraft.
        return hp is None or hp.alive

    def position(self, uid):
        if uid == self.game.actor_uid:
            return self.game.vehicle_position if self.game.seated else self.game.player_position
        actor = self.bots.actors.get(uid)
        return actor['position'] if actor else self.game.vehicle_position

    def leader(self, uid):
        return next((member for member in self.members(uid) if self.standing(member)), None)

    def rescue_target(self, uid):
        if not self.standing(uid):return None
        if uid in self.rescues:
            return self.rescues[uid][0]
        assigned = {job[0] for job in self.rescues.values()}
        candidates = [member for member in self.members(uid)
                      if self.health(member).downed and member not in assigned]
        return min(candidates,key=lambda member: math.dist(self.position(uid),self.position(member)),default=None)

    def can_rescue(self, rescuer, target, now):
        if (rescuer == target or not self.same_team(rescuer,target) or not self.standing(rescuer)
                or not self.health(target).downed):return False
        if rescuer == self.game.actor_uid and (self.game.seated or not self.game.has_fresh_self_position(now)):
            return False
        actor=self.bots.actors.get(rescuer)
        if actor and actor.get('airborne'):return False
        start=self.game.self_position if rescuer==self.game.actor_uid else self.position(rescuer)
        end=(self.game.self_position if target==self.game.actor_uid and self.game.has_fresh_self_position(now)
             else self.position(target))
        if math.dist(start,end)>250:return False
        if self.visibility and not self.visibility.clear((*start[:2],start[2]+90),(*end[:2],end[2]+40)):
            return False
        return True

    def start_rescue(self, rescuer, target, now):
        if not self.can_rescue(rescuer,target,now):return False
        if any(job[0]==target for uid,job in self.rescues.items() if uid!=rescuer):return False
        if rescuer not in self.rescues:
            self.rescues[rescuer]=(target,now,self.health(rescuer).last_damage_at,self.health(target).last_damage_at)
        return self.rescues[rescuer][0]==target

    def handle(self, message, body, now):
        if message == QUICK_PING_REQUEST:
            point = self.game.quick_ping_point(body)
            if point is None:
                return []
            self.player_waypoint = point
            self.player_waypoint_until = now + self.WAYPOINT_SECONDS
            return [self.game.quick_ping_notice(point)]
        if message == MAP_MARK_REQUEST:
            if self.game.actor_ready and len(body) == MAP_MARK_BODY.size:
                x, y, z, flags, marker_type = MAP_MARK_BODY.unpack(body)
                if (z, flags, marker_type) == (0, 0, 0) and (
                        (x, y) == (-1, -1) or (0 <= x <= 409600 and 0 <= y <= 409600)):
                    self.player_map_mark = (x, y)
            return []
        # Original E9F7A0 -> 1279480 sends the target UID on D64.
        # E9F800 -> 12794B0 cancels that target on D66.
        if message not in (0xd64,0xd66):return None
        if len(body) not in (8,16):return []
        target=struct.unpack_from('>Q',body)[0]
        own=self.game.actor_uid
        if message==0xd66:
            job=self.rescues.get(own)
            if not target or job is None or job[0]!=target:
                # The client can send UID zero after clearing its target.
                # A reply to that follow-up can restart the cancel sequence.
                return []
            if now-job[1]>=self.RESCUE_SECONDS:
                return self.recovery_tick(now)
            del self.rescues[own]
            return self.rescue_finished(own,target)
        previous=self.rescues.get(own)
        accepted=self.start_rescue(own,target,now)
        # D65 -> 1285690 -> EVENT_SET_REVIVING_TOTAL_TIME.
        if not accepted:
            return [(0xd65,struct.pack('>II',self.RESCUE_SECONDS,1))]
        if previous is not None:
            return []
        return [(0xd65,struct.pack('>II',self.RESCUE_SECONDS,0))]

    def rescue_finished(self,rescuer,target):
        # D67 carries the target. The rescuer also needs the native
        # NotUseItem transition to leave the active rescue state.
        own=rescuer==self.game.actor_uid
        replies=[]
        if own or self.bots.visible(rescuer) and self.standing(rescuer):
            replies.append(actor_status(rescuer,ACTOR_END_RESCUE))
        if own:
            replies.append((0xd67,struct.pack('>Q',target)))
        return replies

    def recovery_tick(self, now):
        from offline_combat import death_packet
        from offline_bots import peer_locomotion
        replies=[]
        self.recovery_events=[]
        for uid in self.teams:
            hp=self.health(uid)
            if not hp.downed:
                self.bleed_next.pop(uid,None)
                continue
            next_tick=self.bleed_next.setdefault(uid,hp.downed_at+1)
            wipe=not any(self.standing(member) for member in self.members(uid))
            if not wipe and now<next_tick:continue
            self.bleed_next[uid]=now+1
            amount=hp.down_hp if wipe else min(hp.down_hp,20)
            if amount<hp.down_hp:
                hp.down_hp-=amount
                replies.append(hp.packet(uid))
            elif uid==self.game.actor_uid:
                hp.damage(amount)
                replies.extend((hp.packet(uid),death_packet(uid)))
            else:
                replies.extend(self.bots.damage(uid,amount))
        for rescuer,job in list(self.rescues.items()):
            target,started,hurt_rescuer,hurt_target=job
            damaged=(self.health(rescuer).last_damage_at!=hurt_rescuer
                     or self.health(target).last_damage_at!=hurt_target)
            valid=not damaged and self.can_rescue(rescuer,target,now)
            if valid and now-started<self.RESCUE_SECONDS:continue
            del self.rescues[rescuer]
            if valid and self.health(target).revive():
                replies.append(self.health(target).packet(target))
                replies.append(actor_status(target,ACTOR_ALIVE))
                actor=self.bots.actors.get(target)
                if actor:
                    actor.pop('downer',None)
                    actor['sequence']+=1
                    tick=self.bots.motion_tick(now) if self.bots.motion_tick else actor['sequence']
                    replies.append(peer_locomotion(target,actor['position'],actor['position'],
                        actor['sequence'],0,0,tick,tick+1,action=1))
                reason='revived'
            else:
                reason='damage' if damaged else 'out_of_range_or_unavailable'
            self.recovery_events.append(dict(rescuer=rescuer,target=target,result=reason))
            replies.extend(self.rescue_finished(rescuer,target))
        return replies

    def follows_player(self, uid):
        game = self.game
        return (uid != game.actor_uid and self.same_team(uid,game.actor_uid)
                and game.actor_ready and self.standing(game.actor_uid)
                and game.deployment_phase in ('ground','landed')
                and (not game.seated or getattr(game,'map_vehicle_config',0) in LAND_VEHICLES))

    def waypoint_destination(self, now):
        return self.player_waypoint if now < self.player_waypoint_until else None

    def follow_destination(self, uid, now):
        leader = self.game.actor_uid if self.follows_player(uid) else self.leader(uid)
        if leader is None or leader == uid:
            return None
        if leader == self.game.actor_uid:
            if not self.follows_player(uid):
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
                     else self.game.vehicle_config) if aboard else (actor or {}).get('vehicle_config', 0)
            airborne=bool(actor and actor.get('airborne')) if not own else (
                not aboard and self.game.deployment_phase in ('descending','freefall','parachute'))
            body += struct.pack('>QI', uid, len(name)) + name
            # DD5920 +A5 is the EuVehicleTable config ID. Zero overwrites
            # the native map's Chopper/Glider/Car state with Normal.
            body += struct.pack('>3iB5If', *point, 0, 1000, health, 1000, hp.down_hp, vehicle, 0.)
            # DD5920 +AD/+B1 are the map pin. The D70 callback updates
            # the native map from these fields, including the player's row.
            body += struct.pack('>2i', *self.player_map_mark) if own else bytes(8)
            # The callback derives death from HP. The trailing bytes indicate
            # offline/special states; they are not death flags.
            body += bytes(18)+struct.pack('>BB',0,int(airborne))
        return 0x0d70, body + struct.pack('>Q', 1)

    def tick(self, now):
        replies=[] if self.external_recovery else self.recovery_tick(now)
        if not self.game.actor_ready or now < self.next_snapshot:
            return replies
        # 1.2 did not send D70 during the opening flight. Once the native
        # team manager caches our own row, the M map uses that row instead
        # of the live SimpleAeroUnit (F8D6DC/F8DA55 vs F8DA6B). Even a row
        # with config 4 cannot preserve all of that aircraft context.
        # Defer the first snapshot, including the ready-to-board interval;
        # checking only `seated` would already have populated that cache.
        if self.game.vehicle_config == 4 and self.game.aircraft_exit_at is None:
            return replies
        self.next_snapshot = now + .5
        return replies+[self.native_snapshot()]
