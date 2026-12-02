"""Per-round state for native destructible objects and reversible doors."""
import math
import struct


def scene_hit(body,actor_uid):
    """Read one native damage report and its optional transport suffix."""
    if len(body)<88:return None
    entity,count=struct.unpack_from('>2I',body)
    offset=8+count*4
    if not 1<=count<=9 or len(body) not in (offset+76,offset+84):return None
    if struct.unpack_from('>I',body,offset)[0]!=72:return None
    context=body[offset+4:offset+76]
    actor,part,x,y,z=struct.unpack_from('<QI3f',context)
    if actor!=actor_uid or part>=count or not all(map(math.isfinite,(x,y,z))):return None
    values=struct.unpack_from(f'>{count}I',body,8)
    if not 0<values[part]<=1000000 or sum(values)!=values[part]:return None
    return entity,count,part,values[part],(x,y,z),context


class SceneDamageState:
    def __init__(self,catalogue=None):
        self.catalogue={} if catalogue is None else catalogue
        self.health = {}
        self.destroyed = set()

    def part_health(self,item):
        return self.health.get(item.entity,tuple(health for _,health in item.parts))

    def damage(self,body,actor_uid):
        hit=scene_hit(body,actor_uid)
        return self.apply(*hit) if hit is not None else []

    def apply(self,entity,count,part,amount,point,context):
        item=self.catalogue.get(entity)
        if item is None or count!=len(item.parts) or entity in self.destroyed:
            return []
        if amount<item.parts[part][0] or math.dist(item.instance.position,point)>650:
            return []
        health=list(self.part_health(item))
        if not health[part]:return []
        health[part]=max(0,health[part]-amount)
        self.health[entity]=tuple(health)
        if not any(health):self.destroyed.add(entity)
        return [(0x6f56,struct.pack(f'>{5+count}I',1,entity,self.status(item),count,*health,72)+context)]

    def status(self,item):
        return item.initial


class DoorState(SceneDamageState):
    def __init__(self,catalogue=None):
        super().__init__(catalogue)
        self.states = {}

    def status(self,item):
        return self.states.get(item.entity,item.initial)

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
        hit=scene_hit(body,actor_uid)
        return self.apply(*hit) if hit is not None and hit[1]==4 else []
