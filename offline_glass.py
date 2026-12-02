"""Thai scene destruction and a ray check for missing object reports."""
import math
from pathlib import Path
import re
import struct

from offline_client_map import read_scene
from offline_collision import Instance
from offline_dynamic_doors import Door


def read_glass_instances(path):
    root=read_scene(Path(path),'EntityStatusInPxScene')
    glass={}
    for row in root.iter('mTable'):
        name=row.get('mEntityFullName','').rsplit('.',1)[-1]
        destruct=row.find('mDestructStatus')
        if 'glass' not in name.lower() or destruct is None or destruct.get('mType')!='EStatus_IRREVERSIBLE':
            continue
        parts=destruct.findall('mPartStatus/mPartStatus')
        if len(parts)!=1 or parts[0].get('mDamageThreshold')!='1' or parts[0].get('mPartStatus')!='1':
            continue
        position=tuple(float(row.get('mPos'+axis)) for axis in 'XYZ')
        match=re.fullmatch(r'(.+)_mesh[0-9a-f]+',name,re.I)
        if match and all(math.isfinite(value) for value in position):
            path='Data/Scene/general/building/'+match[1]+'_collision.xml'
            angles=tuple(float(row.get('mRotate'+axis)) for axis in 'XYZ')
            entity=int(row.get('mID'))
            glass[entity]=Door(entity,Instance(path,position,angles,float(row.get('mScale'))),(0.,)*3,0,((1,1),))
    return glass


def read_glass(path):
    return {entity:pane.instance.position for entity,pane in read_glass_instances(path).items()}


class GlassState:
    def __init__(self,panes):
        self.panes=panes
        self.broken=set()

    def handle(self,body,actor_uid):
        if len(body) not in (88,96):
            return []
        entity,parts,damage,size=struct.unpack_from('>4I',body)
        position=self.panes.get(entity)
        if (position is None or entity in self.broken or parts!=1 or not 0<damage<=1000000 or size!=72):
            return []
        context=body[16:88]
        actor,part,x,y,z=struct.unpack_from('<QI3f',context)
        if actor!=actor_uid or part!=0 or not all(math.isfinite(value) for value in (x,y,z)):
            return []
        if math.dist(position,(x,y,z))>650:
            return []
        self.broken.add(entity)
        return [(0x6f56,struct.pack('>6I',1,entity,0,1,0,size)+context)]


class SceneShotDamage:
    RANGE=6000  # centimetres

    def __init__(self,visibility,doors,glass,destructibles=None):
        self.visibility=visibility
        self.doors=doors
        self.glass=glass
        self.destructibles=destructibles
        self.geometry=tuple(mesh for mesh in (visibility.doors,visibility.glass if glass else None,
                                             visibility.destructibles if destructibles else None)
                            if mesh is not None)

    def trace(self,origin,aim,speed,gravity,max_range):
        direction=tuple(b-a for a,b in zip(origin,aim))
        length=math.hypot(*direction)
        unit=tuple(v/length for v in direction)
        distance=min(self.RANGE,max_range)
        points=[origin]
        for start_at in range(0,distance,2000):
            end_at=min(distance,start_at+2000)
            start=points[-1]
            end=tuple(o+d*end_at for o,d in zip(origin,unit))
            end=(*end[:2],end[2]-.5*gravity*(end_at/speed)**2)
            hits=[hit for mesh in self.geometry if (hit:=mesh.first_impact(start,end)) is not None]
            if not hits:
                points.append(end)
                continue
            fraction,entity,part=min(hits)
            point=tuple(a+(b-a)*fraction for a,b in zip(start,end))
            near=max(0.,fraction-2/math.dist(start,end))
            points.append(tuple(a+(b-a)*near for a,b in zip(start,end)))
            if all(self.visibility.clear(a,b) for a,b in zip(points,points[1:])):
                return entity,part,point,unit,start_at+fraction*(end_at-start_at)
            return None
        return None

    def apply(self,shot,actor):
        entity,part,point,unit,_=shot.scene
        damage=20 if shot.weapon//100 in (103,200) else 30
        context=struct.pack('<QI11fI',actor,part,*point,*unit,*point,float(damage),15000.,shot.serial)+bytes(12)
        if self.glass is not None and entity in self.glass.panes:
            return self.glass.handle(struct.pack('>4I',entity,1,damage,72)+context,actor)
        if self.destructibles is not None and entity in self.destructibles.catalogue:
            count=len(self.destructibles.catalogue[entity].parts)
            return self.destructibles.apply(entity,count,part,damage,point,context)
        amounts=[0]*4
        amounts[part]=damage
        return self.doors.damage(struct.pack('>7I',entity,4,*amounts,72)+context,actor)
