"""Thai peer roster and bounded client interest management.

Patrol messages use the original trajectory DTO. Terrain checks provide
only ground height and slope; they do not navigate buildings or map props.
"""
from collections import deque
import math
import random
import struct
import time

from offline_gameplay import TYPED_ACTOR_UID
from offline_lobby import CLOTHES
from offline_peer_messages import ACTOR_DOWNED, actor_status
from offline_vitals import Vitals
POSITION_MARKER = struct.pack('>3i',123456,234567,34567)
PEER_TICK_MS = 50
# The trajectory action values are distinct from the 0x2B actor status values.
MOTION_STAND = 1
MOTION_SWIM = 6
MOTION_FLOAT = 7


def peer_clock(tick):
    # The Thai transport applies the first and third DWORDs to its world clock.
    return 0x1f57,struct.pack('>4I',tick,tick*PEER_TICK_MS,PEER_TICK_MS,0)


def peer_motion(uid, point, sequence, *, reset=False):
    # Thai 0x27 mode 3 queues subtype 0 for interpolation. Subtype 0x0E
    # clears the queue immediately and sets the motion controller's position.
    return 0x27, struct.pack('>Q3iBBBffIB', uid, *point, 0, 3, 0x0e if reset else 0,
                             0., 0., sequence, 0)


def peer_locomotion(uid, start, end, sequence, speed, heading, first_tick, last_tick, *, running=False, action=0,
                    end_action=0, airborne=False):
    # Positions use the same ticks as 0x1F57. The zero-speed single-node
    # path commits stance actions immediately through the native controller.
    intent = (0x21 if running else 1) if speed and not airborne else 0
    displacement = (b-a for a,b in zip(start,end))
    body = struct.pack('>QH3iBBIB', uid, round(speed), *start, action, 0, first_tick, 1)
    body += struct.pack('>3hBBI', *displacement, end_action, 0, last_tick)
    # Vehicle steering can cross either end of the wire's [-pi, pi] range.
    heading = math.remainder(heading, math.tau)
    azimuth = round((heading / math.pi + 1) * 65535 / 2)
    body += struct.pack('>bHHI', intent, azimuth, 32768, sequence)
    return 0x25, body


class BotRoster:
    MAX_COUNT = 63
    ACTIVE_LIMIT = 8
    ENTER_RANGE = 16000
    LEAVE_RANGE = 21000
    CORPSE_SECONDS = 20
    FIRST_UID = TYPED_ACTOR_UID + 0x1000

    def __init__(self, profile, count=1):
        if type(count) is not int or not 1 <= count <= self.MAX_COUNT:
            raise ValueError('Local roster supports 1..63 peers')
        if not 24 <= len(profile) <= 8192 or struct.unpack_from('>II', profile) != (3,1):
            raise ValueError('Regenerate original-codec-validated Thai appearance + runtime profile (mode 3)')
        name_size = struct.unpack_from('>I', profile, 16)[0]
        if not 2 <= name_size <= 128 or len(profile) < 20 + name_size or profile[19 + name_size] != 0:
            raise ValueError('Invalid peer name field')
        if profile.count(POSITION_MARKER) != 1:
            raise ValueError('Regenerate the peer profile with its validated spawn-position marker')
        self.position_offset = profile.index(POSITION_MARKER)
        self.name_size = name_size
        self.profile, self.count = bytes(profile), count
        self.streamed = count > 4
        self.actors = {}
        self.vitals = {self.FIRST_UID+i:Vitals() for i in range(count)} if self.streamed else {}
        self.active = set()
        self.keep_loaded = False
        self.placement_anchors = None
        self.next_tick = 0
        self.started = None
        self.retries = 0
        self.external_motion=False
        self.motion_tick=None
        self.death_parcel = None
        self.death_notice = None
        self.zones = None
        self.encounter_at = None
        self.encounter_position = None
        self.squads = None
        outfit_random = random.Random()
        self.outfits = {}
        for index in range(count):
            base = 0x2000000010000 + index * 32
            self.outfits[self.FIRST_UID + index] = tuple(
                (slot, outfit_random.choice(templates), base + slot) for slot, templates in CLOTHES.items())

    def visible(self,uid):
        return uid in (self.active if self.streamed else self.actors)

    def same_team(self, first, second):
        return self.squads is not None and self.squads.same_team(first, second)

    def is_crouching(self, uid):
        # The native rescue status plays its own crouched animation without
        # changing the locomotion flag that ordinary crouching uses.
        return (self.actors[uid].get('crouched',False)
                or self.squads is not None and uid in self.squads.rescues)

    def active_actors(self):
        if self.streamed:
            return ((uid,self.actors[uid]) for uid in sorted(self.active))
        return self.actors.items()

    @classmethod
    def name_for(cls,uid):
        return f'AI-{uid-cls.FIRST_UID+1}'

    def profile_for(self, uid):
        profile = bytearray(self.profile)
        struct.pack_into('>Q', profile, 8, uid)
        struct.pack_into('>3i',profile,self.position_offset,*self.actors[uid]['position'])
        name=(self.name_for(uid)+'\0').encode('ascii')
        struct.pack_into('>I',profile,16,len(name))
        profile[20:20+self.name_size] = name
        return bytes(profile)

    def announce(self,uid):
        actor=self.actors[uid]
        tick=self.motion_tick(actor['created']) if self.motion_tick is not None else actor['sequence']
        return [(0x565,struct.pack('>B3iBQ',1,*actor['position'],0,uid)),
                (0xbe7,self.profile_for(uid)),*self.life_packets(uid),
                peer_motion(uid,actor['position'],tick)]

    def move_unseen(self,population,position,rng,now):
        """Reposition only surviving participants who have never loaded in view."""
        reserve=[actor for uid,actor in self.actors.items() if self.vitals[uid].current
                 and not actor.get('activation')
                 and math.dist(actor['position'][:2],position[:2])>self.LEAVE_RANGE]
        if not reserve:return
        target=self.zones.migration_target(now) if self.zones is not None else None
        if target is not None and not self.external_motion:
            outside=next((actor for actor in reserve if math.hypot(actor['position'][0]-target.x,
                          actor['position'][1]-target.y)>target.radius),None)
            if outside is not None:
                angle=rng.uniform(0,math.tau)
                radius=target.radius*rng.uniform(.35,.8)
                anchor=(target.x+round(radius*math.cos(angle)),target.y+round(radius*math.sin(angle)),position[2])
                spot=population.choose_spot(anchor,rng,peer=True,accept=lambda p:
                    math.hypot(p[0]-target.x,p[1]-target.y)<target.radius and
                    math.dist(p[:2],position[:2])>=7000)
                if spot is not None:outside.update(position=spot,origin=spot)
        if now<self.encounter_at:return
        self.encounter_at=now+15
        near=sum(self.vitals[uid].current>0 and math.dist(actor['position'][:2],position[:2])<=self.ENTER_RANGE
                 for uid,actor in self.actors.items())
        if near>=2:return
        current=self.zones.circle_at(now) if self.zones is not None else None
        if current and math.hypot(position[0]-current[0],position[1]-current[1])>current[2]:return
        angle=rng.uniform(0,math.tau)
        anchor=(position[0]+round(9500*math.cos(angle)),position[1]+round(9500*math.sin(angle)),position[2])
        spot=population.choose_spot(anchor,rng,peer=True,accept=lambda p:
            6500<=math.dist(p[:2],position[:2])<=13000 and
            (not current or math.hypot(p[0]-current[0],p[1]-current[1])<current[2]))
        if spot is not None:
            reserve[-1].update(position=spot,origin=spot)
            self.encounter_at=now+55

    def stream(self,population,position,rng,now):
        if self.placement_anchors is None:
            # Three early encounters, then groups of three spread over the map.
            width=getattr(population.terrain,'width',409600)
            sectors=[(round(width*x/8),round(width*y/8),position[2])
                     for x in range(1,8) for y in range(1,8)
                     if math.dist((width*x/8,width*y/8),position[:2])>24000]
            rng.shuffle(sectors)
            self.placement_anchors=[position]*min(self.squads.ally_count if self.squads else 3,self.count)
            group_size=self.squads.SIZE if self.squads else 1
            self.placement_anchors.extend(sectors[i//group_size%len(sectors)] if sectors else position
                                          for i in range(self.count-len(self.placement_anchors)))
            self.pending_placements=deque(range(self.count))
            self.encounter_at=now+90
        for _ in range(min(3,len(self.pending_placements))):
            index=self.pending_placements.popleft()
            uid=self.FIRST_UID+index
            anchor=self.placement_anchors[index]
            spot=population.choose_spot(anchor,rng,peer=True)
            if spot is None:
                # Move failed sectors to the end. A later visit can provide
                # walkable ground while preserving the original participant.
                width=getattr(population.terrain,'width',409600)
                self.placement_anchors[index]=(rng.randrange(1,8)*width//8,
                                               rng.randrange(1,8)*width//8,position[2])
                self.pending_placements.append(index)
                continue
            if not hasattr(population.terrain,'spawn_spot'):
                spot=(*spot[:2],spot[2]-25)
            self.actors[uid]=dict(origin=spot,position=spot,sequence=1,created=now,retry=3)

        self.move_unseen(population,position,rng,now)
        return self.update_interest(position, now)

    def update_interest(self, position, now, *, radius=None, max_new=3):
        distances={uid:math.dist(actor['position'][:2],position[:2]) for uid,actor in self.actors.items()}
        allies = set(self.squads.members(self.squads.game.actor_uid)) if self.squads else set()
        removed=sorted(uid for uid in self.active if (not self.keep_loaded and distances[uid]>self.LEAVE_RANGE
                       and uid not in allies)
                       or now>=self.actors[uid].get('retire_at',math.inf))
        replies=[]
        if removed:
            self.active.difference_update(removed)
            for uid in removed:
                self.actors[uid].pop('walking',None)
            # Native interest removal takes a short count and a UID list.
            replies.append((0x605,struct.pack('>H',len(removed))+b''.join(struct.pack('>Q',uid) for uid in removed)))
        nearby=sorted((uid not in allies,dist,uid) for uid,dist in distances.items()
                      if uid not in self.active and self.vitals[uid].alive
                      and (uid in allies or (dist<=radius if radius is not None
                                            else self.keep_loaded or dist<=self.ENTER_RANGE)))
        limit = self.count if self.keep_loaded else self.ACTIVE_LIMIT
        for _,_,uid in nearby[:min(max_new,limit-len(self.active))]:
            self.active.add(uid)
            actor=self.actors[uid]
            actor.update(created=now,retry=0)
            actor.pop('swim_motion_action',None)
            actor['activation']=actor.get('activation',0)+1
            replies.extend(self.announce(uid))
        return replies

    def life_packets(self,uid,*,include_downed_status=True):
        from offline_combat import death_packet
        hp=self.vitals[uid]
        replies=[hp.packet(uid)]
        if not hp.alive:
            replies.append(death_packet(uid))
        elif hp.downed and include_downed_status:
            replies.append(actor_status(uid,ACTOR_DOWNED))
        return replies

    def damage(self,uid,amount,*,killer=None,weapon=None,headshot=False):
        if killer is not None and self.same_team(uid, killer):return []
        hp=self.vitals.get(uid)
        if hp is None or not hp.alive or self.actors.get(uid, {}).get('airborne'):return []
        was_downed=hp.downed
        if not hp.damage(amount):return []
        actor=self.actors.get(uid)
        if hp.downed and not was_downed and killer is not None and actor is not None:
            actor['downer']=(killer,weapon,headshot)
        if not hp.alive and killer is None and actor is not None:
            killer,weapon,headshot=actor.get('downer',(None,weapon,headshot))
        notices=self.death_notice(uid,killer,weapon,headshot) if not hp.alive and self.death_notice else []
        if hp.downed and not was_downed and self.squads:
            notices.extend(self.squads.knock_notice(uid,killer,weapon,headshot))
        if self.streamed and uid not in self.active:
            parcel=self.death_parcel(uid) if not hp.alive and self.death_parcel is not None else []
            return parcel+notices
        replies = self.life_packets(uid,include_downed_status=not was_downed)
        if not hp.alive:
            if self.streamed:self.actors[uid]['retire_at']=time.monotonic()+self.CORPSE_SECONDS
            if self.death_parcel is not None:replies.extend(self.death_parcel(uid))
        return replies+notices

    def spawn(self, population, position, rng):
        if self.streamed:
            return self.stream(population,position,rng,time.monotonic())
        if len(self.actors)>=self.count:
            return []
        replies = []
        created=time.monotonic()
        for index in range(self.count):
            uid = self.FIRST_UID + index
            if uid in self.actors:continue
            spot = population.choose_spot(position, rng, peer=True)
            if spot is None:
                continue
            if not hasattr(population.terrain, 'spawn_spot'):
                spot = (spot[0], spot[1], spot[2] - 25)
            self.actors[uid] = dict(origin=spot, position=spot, sequence=1,created=created,retry=0)
            self.vitals[uid] = Vitals()
            replies.extend(self.announce(uid))
        if replies and self.started is None:self.started=created
        return replies

    def tick(self, population, now=None, *, retry_limit=None):
        now = time.monotonic() if now is None else now
        if not self.actors or now < self.next_tick:
            return []
        self.next_tick = now + .5
        replies = []
        retried=False
        retries_sent=0
        for uid, actor in self.active_actors():
            elapsed=max(0,now-actor.get('created',self.started))
            attempt=actor.get('retry',0)
            retry=attempt<3 and elapsed>=(1,3,6)[attempt]
            if retry and self.keep_loaded:
                gameplay=population.control.gameplay
                retry=(self.same_team(uid,gameplay.actor_uid)
                       or math.dist(actor['position'][:2],gameplay.player_position[:2])<=self.LEAVE_RANGE)
            if retry_limit is not None and retries_sent>=retry_limit:
                retry=False
            if retry:
                actor['retry']=attempt+1
                actor.pop('swim_motion_action',None)
                retried=True
                retries_sent+=1
                if actor.get('airborne'):
                    actor['descent_needs_pose']=True
                replies.extend(((0x565,struct.pack('>B3iBQ',1,*actor['position'],0,uid)),
                                (0xbe7,self.profile_for(uid))))
                replies.extend(self.life_packets(uid))
            if not self.vitals[uid].current:
                continue
            if self.external_motion or actor.get('airborne'):
                continue
            x, y, _ = actor['origin']
            # A small terrain-screened patrol, not original navigation/AI.
            angle = elapsed * .15
            px, py = round(x + 1200 * math.sin(angle)), round(y + 1200 * (1 - math.cos(angle)))
            if hasattr(population.terrain,'peer_walkable') and population.terrain.peer_walkable(px,py) is None:
                continue
            height = population.surface(px, py)
            if height is None or abs(height + 5 - actor['position'][2]) > 200:
                continue
            actor['position'] = (px, py, height + 5)
            actor['sequence'] = (actor['sequence'] + 1) & 0xffffffff
            replies.append(peer_motion(uid, actor['position'], actor['sequence']))
        if retried:self.retries+=1
        return replies

    def handle(self, message, body):
        if message != 0xbe6 or len(body) < 8:
            return None
        mode, count = struct.unpack_from('>II', body)
        if mode not in (1,2,3) or not 0 <= count <= 8 or len(body) != 8 + 8 * count:
            return []
        replies = []
        for index in range(count):
            uid = struct.unpack_from('>Q', body, 8 + index * 8)[0]
            if self.visible(uid):
                if self.actors[uid].get('airborne'):
                    self.actors[uid]['descent_needs_pose']=True
                replies.extend(((0xbe7, self.profile_for(uid)),))
                replies.extend(self.life_packets(uid))
        return replies
