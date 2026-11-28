"""Per-round reversible state and damage for catalogue doors."""
import math
import struct


class DoorState:
    def __init__(self,catalogue=None):
        self.catalogue={} if catalogue is None else catalogue
        self.states = {}
        self.health = {}
        self.destroyed = set()

    def part_health(self,door):
        return self.health.get(door.entity,tuple(health for _,health in door.parts))

    def handle(self, body):
        if len(body) != 8:
            return []
        entity, state = struct.unpack('>II', body)
        if not 0 < entity < 2**24 or state not in (0, 1, 2) or entity in self.destroyed:
            return []
        if entity not in self.states and len(self.states) >= 4096:
            return []
        self.states[entity] = state
        door=self.catalogue.get(entity)
        health=self.part_health(door) if door is not None and door.parts else (0,)
        # The reversible-state callback also applies the part values.
        return [(0x6f55,struct.pack(f'>{4+len(health)}I',entity,state,len(health),*health,0))]

    def damage(self,body,actor_uid):
        if len(body) not in (100,108):return []
        entity,count,*values,size=struct.unpack_from('>7I',body)
        door=self.catalogue.get(entity)
        if door is None or len(door.parts)!=4 or count!=4 or size!=72 or entity in self.destroyed:
            return []
        context=body[28:100]
        actor,part,x,y,z=struct.unpack_from('<QI3f',context)
        if actor!=actor_uid or part>=count or sum(values)!=values[part]:
            return []
        if (not door.parts[part][0]<=values[part]<=1000000
                or not all(math.isfinite(v) for v in (x,y,z))
                or math.dist(door.instance.position,(x,y,z))>650):
            return []
        health=list(self.part_health(door))
        if health[part]==0:return []
        health[part]=max(0,health[part]-values[part])
        self.health[entity]=tuple(health)
        if not any(health):self.destroyed.add(entity)
        state=self.states.get(entity,door.initial)
        # 6F56 carries absolute health, plus the client's collision context.
        return [(0x6f56,struct.pack('>9I',1,entity,state,count,*health,size)+context)]
