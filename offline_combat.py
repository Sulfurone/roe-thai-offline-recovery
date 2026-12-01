"""Bounded offline bot damage candidate using the Thai life/death messages.

Cross-check native collisions against consumed shots, with a terrain-aware
fallback for loaded bots when the client omits a character collision.
"""
from collections import deque
from dataclasses import dataclass
import math
import struct
import time

from offline_hit_reports import character_hit
from offline_armour import local_region
from offline_bullet_cover import bullet_path_clear
from offline_weapons import MUZZLE_VELOCITIES,WEAPONS


BODY_RADIUS=45
CROUCH_BODY_HEIGHTS=(30,65,95)
CROUCH_MAX_HEIGHT=CROUCH_BODY_HEIGHTS[-1]+BODY_RADIUS
CROUCH_HEAD_HEIGHT=105


def death_packet(uid):
    if type(uid) is not int or not 0<uid<2**64:raise ValueError('Invalid death owner')
    return 0x533,struct.pack('>IQ',0,uid)


def hit_feedback(shooter,target,relative,part,damage,killed):
    if any(type(uid) is not int or not 0<uid<2**64 for uid in (shooter,target)):
        raise ValueError('Invalid hit owners')
    if (len(relative)!=3 or any(type(v) is not int or abs(v)>=2000000 for v in relative)
            or type(part) is not int or not 0<=part<=255
            or type(damage) is not int or not 0<=damage<=100000 or type(killed) is not bool):
        raise ValueError('Invalid hit feedback')
    return 0x11eb,struct.pack('>QQ3iBBIB',shooter,target,*relative,0,part,damage,int(killed))


@dataclass
class Shot:
    time: float
    origin: tuple
    aim: tuple
    weapon: int
    serial: int
    fallback: tuple | None = None
    scene: tuple | None = None
    scene_applied: bool = False
    crouched_targets: frozenset[int] | None = None
    cover: tuple = ()


class BotCombat:
    WINDOW=3.
    MAX_RANGE=100000  # centimetres; the 11D3 aim point encodes direction
    SHOTGUN_RANGE=30000
    PELLET_SLOPE=math.tan(math.radians(3))
    REPORT_GRACE=.065
    SCENE_GRACE=.18
    GRAVITY=981.  # local ballistic approximation, centimetres per second squared
    POSITION_WINDOW=.25
    FACING_WINDOW=.75
    DOWNED_HIT_HEIGHT=95
    REVERSED_ALIGNMENT=-.98
    DAMAGE=200  # Local balance on the 1000-point health scale.

    def __init__(self,game,bots,visibility=None):
        self.game,self.bots=game,bots
        self.visibility=visibility
        self.shots=deque(maxlen=64)
        self.seen={}
        self.last_event=None
        self.tick_events=[]
        self.recent_positions={}
        self.shot_check=None
        self.facing=None
        self.scene_damage=None
        self.bullet_cover=None

    def record_facing(self,body,now=None):
        """Remember the client's original 0x002F horizontal facing vector."""
        if len(body) not in (12,20):return
        x,y,z=struct.unpack_from('>3f',body)
        length=math.hypot(x,y)
        if not .98<=length<=1.02 or not math.isfinite(z) or abs(z)>.02:return
        self.facing=(time.monotonic() if now is None else now,(x/length,y/length))

    def fallback_aim(self,shot):
        """Correct a backwards 10 m reference when the gun is still in front."""
        if self.facing is None or not self.game.has_fresh_self_position(shot.time):return shot.aim
        at,heading=self.facing
        if not 0<=shot.time-at<=self.FACING_WINDOW:return shot.aim
        direction=tuple(b-a for a,b in zip(shot.origin,shot.aim))
        if not 990<=math.hypot(*direction)<=1010:return shot.aim
        horizontal=math.hypot(*direction[:2])
        if horizontal<500:return shot.aim
        alignment=sum(a*b for a,b in zip(direction,heading))/horizontal
        if alignment>self.REVERSED_ALIGNMENT:return shot.aim
        muzzle_offset=tuple(a-b for a,b in zip(shot.origin,self.game.self_position))
        if not 15<=sum(a*b for a,b in zip(muzzle_offset,heading))<=85:return shot.aim
        return tuple(a-b for a,b in zip(shot.origin,direction))

    def record_positions(self,now):
        current={}
        for uid,actor in self.bots.active_actors():
            if not self.bots.vitals[uid].alive:continue
            activation=actor.get('activation',0)
            positions=self.recent_positions.get(uid)
            if positions is None:positions=deque(maxlen=8)
            while positions and (now-positions[0][0]>self.POSITION_WINDOW or positions[0][1]!=activation):
                positions.popleft()
            foot=actor['position']
            if positions and positions[-1][2]==foot:
                positions[-1]=(now,activation,foot)
            else:
                positions.append((now,activation,foot))
            current[uid]=positions
        self.recent_positions=current

    def crouched_for_shot(self,shot,uid):
        if shot.crouched_targets is not None:
            return uid in shot.crouched_targets
        return self.bots.is_crouching(uid)

    def ray_hit(self,shot,now,aim):
        """Intersect the muzzle trajectory with current or recently displayed bodies."""
        origin=shot.origin
        direction=tuple(b-a for a,b in zip(origin,aim))
        length=math.hypot(*direction)
        unit=tuple(value/length for value in direction)
        speed=MUZZLE_VELOCITIES[shot.weapon]
        drop=self.GRAVITY/(2*speed**2)
        closest=self.SHOTGUN_RANGE if self.is_shotgun(shot) else self.MAX_RANGE
        hit=None
        for uid,actor in self.bots.active_actors():
            hp=self.bots.vitals[uid]
            if not hp.alive:continue
            activation=actor.get('activation',0)
            foot=actor['position']
            feet={foot}
            feet.update(position for at,revision,position in self.recent_positions.get(uid,())
                        if 0<=now-at<=self.POSITION_WINDOW and revision==activation)
            heights=(30,50) if hp.downed else CROUCH_BODY_HEIGHTS if self.crouched_for_shot(shot,uid) else (45,90,135)
            for point in feet:
                for height in heights:
                    center=(point[0]-origin[0],point[1]-origin[1],point[2]+height-origin[2])
                    projection=sum(a*b for a,b in zip(center,unit))
                    adjusted=(*center[:2],center[2]+drop*projection**2)
                    projection=sum(a*b for a,b in zip(adjusted,unit))
                    radial_sq=sum(v*v for v in adjusted)-projection**2
                    if radial_sq>BODY_RADIUS**2:continue
                    half=math.sqrt(BODY_RADIUS**2-radial_sq)
                    entry=max(0,projection-half)
                    if projection+half<=0 or entry>=closest:continue
                    closest=entry
                    hit=(uid,point,entry,activation)
        if hit is None:return None,'no_body_intersection'

        uid,foot,distance,activation=hit
        # Follow the curved path for cover checks, including hills and doors.
        steps=max(1,math.ceil(distance/2000))
        previous=origin
        for step in range(1,steps+1):
            along=distance*step/steps
            point=(origin[0]+along*unit[0],origin[1]+along*unit[1],
                   origin[2]+along*unit[2]-drop*along**2)
            if not self.visibility.clear(previous,point):return None,'blocked'
            if any(body.blocks(previous,point) for body in shot.cover):return None,'dynamic_cover'
            previous=point
        return (uid,foot,previous,distance,activation),'awaiting_collision'

    @staticmethod
    def is_shotgun(shot):
        return WEAPONS[shot.weapon].ammunition==30004

    def record_shot(self,body,previous_magazine,now=None):
        now=time.monotonic() if now is None else now
        g=self.game
        self.shot_check=None
        # Observe after the gameplay handler: only a genuinely consumed round
        # authorizes a collision. Stop, empty, malformed and fake shots do not.
        if (not g.actor_ready or not g.seat_allows_weapon_fire() or not g.vitals.current
                or previous_magazine<=0 or g.magazine!=previous_magazine-1
                or len(body) not in (29,37) or body[28]!=0):return False
        item=g.inventory.items.get((1,g.selected_slot)) if g.inventory else None
        if item is None or item.template not in WEAPONS:return False
        coords=struct.unpack_from('>6f',body)
        if any(not math.isfinite(v) or abs(v)>=2000000 for v in coords):return False
        origin,aim=tuple(coords[:3]),tuple(coords[3:])
        anchor=g.vehicle_position if g.seated else g.player_position
        if math.dist(origin,anchor)>500 or math.dist(origin,aim)<1:return False
        serial=struct.unpack_from('>I',body,24)[0]
        # Delayed reports and the fallback must use the pose this shot saw,
        # even if the rescue ends before the server resolves the hit.
        crouched=frozenset(uid for uid,_ in self.bots.active_actors() if self.bots.is_crouching(uid))
        cover=()
        if self.bullet_cover is not None:
            own_vehicle=None
            if g.seated:
                control=self.bullet_cover.control
                own_vehicle=(control.active_vehicle if control is not None else None) or g.vehicle_uid
            cover=self.bullet_cover.snapshot(firing_vehicle=own_vehicle)
        shot=Shot(now,origin,aim,item.template,serial,crouched_targets=crouched,cover=cover)
        if self.visibility is not None:
            fallback_aim=shot.aim if g.seated else self.fallback_aim(shot)
            shot.fallback,reason=self.ray_hit(shot,now,fallback_aim)
            if self.scene_damage is not None:
                shot.scene=self.scene_damage.trace(origin,fallback_aim,MUZZLE_VELOCITIES[shot.weapon],
                    self.GRAVITY,self.SHOTGUN_RANGE if self.is_shotgun(shot) else self.MAX_RANGE)
                if shot.scene is not None:
                    drop=.5*self.GRAVITY*(shot.scene[-1]/MUZZLE_VELOCITIES[shot.weapon])**2
                    if not bullet_path_clear(shot.cover,origin,shot.scene[2],drop):
                        shot.scene=None
                if shot.scene is not None and shot.fallback is not None:
                    if shot.scene[-1] < shot.fallback[3]:shot.fallback=None
                    else:shot.scene=None
            self.shot_check=dict(shot_serial=serial,weapon=item.template,result=reason,
                                 reversed_reference=fallback_aim!=shot.aim,
                                 distance_m=round(shot.fallback[3]/100,2) if shot.fallback else None)
        self.shots.append(shot)
        return True

    def suppress_duplicate_scene_hit(self,body,now=None):
        now=time.monotonic() if now is None else now
        if len(body) not in (88,96,100,108) or self.scene_damage is None:return False
        entity,count=struct.unpack_from('>2I',body)
        size_offset=8+count*4
        if count not in (1,4) or len(body)-(size_offset+4) not in (72,80):return False
        if struct.unpack_from('>I',body,size_offset)[0]!=72:return False
        actor,part,*impact=struct.unpack_from('<QI3f',body,size_offset+4)
        if actor!=self.game.actor_uid or part>=count or not all(map(math.isfinite,impact)):return False
        values=struct.unpack_from(f'>{count}I',body,8)
        if not 0<values[part]<=1000000 or sum(values)!=values[part]:return False
        for shot in self.shots:
            if (shot.scene is not None and 0<=now-shot.time<=1 and shot.scene[:2]==(entity,part)
                    and math.dist(shot.scene[2],impact)<=80):
                shot.scene=None
                return shot.scene_applied
        return False

    def tick(self,now=None):
        """Give the native report priority, then resolve only confirmed rays."""
        now=time.monotonic() if now is None else now
        self.last_event=None
        self.tick_events=[]
        if self.visibility is not None:self.record_positions(now)
        self.shots=deque((s for s in self.shots if 0<=now-s.time<=self.WINDOW),maxlen=64)
        if not self.game.vitals.current:return []
        replies=[]
        for shot in tuple(self.shots):
            if (shot.scene is not None and not shot.scene_applied
                    and now-shot.time>=self.SCENE_GRACE+shot.scene[-1]/MUZZLE_VELOCITIES[shot.weapon]):
                props=self.scene_damage.apply(shot,self.game.actor_uid)
                if props:
                    shot.scene_applied=True
                    replies.extend(props)
                    self.tick_events.append(dict(source='scene_ray',entity=shot.scene[0],part=shot.scene[1],
                                                 weapon=shot.weapon,shot_serial=shot.serial))
                else:shot.scene=None
            if shot.fallback is None:continue
            uid,foot,impact,distance,activation=shot.fallback
            if now-shot.time<self.REPORT_GRACE+distance/MUZZLE_VELOCITIES[shot.weapon]:continue
            shot.fallback=None
            actor=self.bots.actors.get(uid)
            if (actor is None or not self.bots.visible(uid) or not self.bots.vitals[uid].alive
                    or actor.get('activation',0)!=activation):continue
            replies.extend(self.apply_hit(shot,uid,foot,impact,2,source='local_ray'))
            self.tick_events.append(self.last_event)
        return replies

    def has_pending_shot(self):
        return any(shot.fallback is not None or shot.scene is not None and not shot.scene_applied
                   for shot in self.shots)

    def handle(self,body,now=None):
        now=time.monotonic() if now is None else now
        self.last_event=None
        self.shots=deque((s for s in self.shots if 0<=now-s.time<=self.WINDOW),maxlen=64)
        self.seen={seq:t for seq,t in self.seen.items() if 0<=now-t<=120}
        def reject(reason,uid=None):
            self.last_event=dict(accepted=False,reason=reason,target_uid=uid,damage_applied=False)
            return []
        h=character_hit(body)
        if h is None:return reject('invalid_report')
        g=self.game
        if not g.actor_ready or not g.vitals.current:return reject('player_not_active',h.target_uid)
        if h.sequence in self.seen:return reject('duplicate',h.target_uid)
        actor=self.bots.actors.get(h.target_uid)
        hp=self.bots.vitals.get(h.target_uid)
        if actor is None or hp is None or not hp.alive or not self.bots.visible(h.target_uid):
            return reject('unknown_or_dead_target',h.target_uid)
        p=h.target_position
        if math.dist(p,actor['position'])>250 and not any(
                0<=now-at<=self.POSITION_WINDOW and revision==actor.get('activation',0)
                and math.dist(p,position)<=250 for at,revision,position in self.recent_positions.get(h.target_uid,())):
            return reject('target_position',h.target_uid)
        if (math.hypot(h.impact[0]-p[0],h.impact[1]-p[1])>120
                or not -30<=h.impact[2]-p[2]<=220):return reject('impact_outside_target',h.target_uid)
        candidate=next((shot for shot in reversed(self.shots) if shot.serial==h.shot_serial
                        and math.dist(h.muzzle_position,shot.origin)<=2),None)
        if candidate is None:return reject('no_matching_consumed_shot',h.target_uid)
        if math.dist(h.shooter_position,candidate.origin)>500:
            return reject('shooter_position',h.target_uid)
        direction=tuple(b-a for a,b in zip(candidate.origin,candidate.aim))
        offset=tuple(b-a for a,b in zip(candidate.origin,h.impact))
        length=math.hypot(*direction)
        distance=sum(a*b for a,b in zip(direction,offset))/length
        drop=.5*self.GRAVITY*(distance/MUZZLE_VELOCITIES[candidate.weapon])**2
        lateral=math.hypot(*(v-a*distance/length for v,a in zip(offset,direction)))
        corrected=math.hypot(*(v-a*distance/length for v,a in zip((*offset[:2],offset[2]+drop),direction)))
        # All native pellet reports from a shell share the shot serial. The
        # first valid hit consumes that shell once, without multiplying damage.
        shotgun=self.is_shotgun(candidate)
        limit=self.SHOTGUN_RANGE if shotgun else self.MAX_RANGE
        tolerance=100+distance*self.PELLET_SLOPE if shotgun else 100
        if not 0<=distance<=limit or min(lateral,corrected)>tolerance:
            return reject('shot_trajectory',h.target_uid)
        if not bullet_path_clear(candidate.cover,candidate.origin,h.impact,drop):
            return reject('dynamic_cover',h.target_uid)
        if (not hp.downed and self.crouched_for_shot(candidate,h.target_uid)
                and h.impact[2]-p[2]>CROUCH_MAX_HEIGHT):
            return reject('impact_above_crouched_target',h.target_uid)
        self.seen[h.sequence]=now
        if len(self.seen)>512:del self.seen[next(iter(self.seen))]
        return self.apply_hit(candidate,h.target_uid,p,h.impact,h.part,source='client_collision',sequence=h.sequence)

    def apply_hit(self,shot,uid,foot,impact,part,*,source,sequence=None):
        self.shots.remove(shot)
        if self.bots.same_team(uid, self.game.actor_uid):
            self.last_event=dict(accepted=False,reason='friendly_fire',target_uid=uid,source=source)
            return []
        hp=self.bots.vitals[uid]
        if hp.downed and (shot.time<hp.downed_at or impact[2]-foot[2]>self.DOWNED_HIT_HEIGHT):
            reason='shot_before_knock' if shot.time<hp.downed_at else 'downed_hit_position'
            self.last_event=dict(accepted=False,reason=reason,target_uid=uid,source=source,
                                 shot_serial=shot.serial,damage_applied=False)
            return []
        before=hp.down_hp if hp.downed else hp.current
        was_downed=hp.downed
        headshot=not was_downed and (impact[2]-foot[2]>=CROUCH_HEAD_HEIGHT if self.crouched_for_shot(shot,uid)
                                    else local_region(impact,foot)=='head')
        damage=before if headshot and shot.weapon//100==101 else self.DAMAGE
        replies=self.bots.damage(uid,damage,killer=self.game.actor_uid,weapon=shot.weapon,headshot=headshot)
        applied=before-(hp.down_hp if was_downed else hp.current)
        relative=tuple(round(v-p0) for v,p0 in zip(impact,foot))
        feedback_part=1 if headshot else 2 if part==1 else part
        replies.insert(1,hit_feedback(self.game.actor_uid,uid,relative,feedback_part,applied,not hp.alive))
        self.last_event=dict(accepted=True,target_uid=uid,sequence=sequence,source=source,
            damage_applied=bool(applied),damage=applied,current=hp.current,downed=hp.downed,dying_hp=hp.down_hp,
            weapon=shot.weapon,shot_serial=shot.serial,
            headshot=headshot,distance_m=round(math.dist(shot.origin,impact)/100,2),original_damage_formula=False)
        return replies
