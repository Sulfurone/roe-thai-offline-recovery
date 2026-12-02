"""State-aware local door primitives from the owned Thai entity catalogue.

Only exact building-model resource keys are accepted after a bounded name
mapping. This is a local collision candidate, not original animation/physics.
"""
from dataclasses import dataclass
import math
from pathlib import Path
import re

from offline_client_map import read_scene
from offline_collision import Instance,bounds_entry,plane_entry


@dataclass(frozen=True)
class Door:
    entity:int
    instance:Instance
    rotations:tuple
    initial:int
    parts:tuple=()


def read_doors(path):
    root=read_scene(Path(path),'EntityStatusInPxScene')
    result=[];seen=set()
    for row in root.iter('mTable'):
        switch=row.find('mSwitcherStatus')
        if switch is None or switch.get('mType')!='EStatus_REVERSIBLE' or switch.get('mSwitcherType')!='ESwitcher_DOOR':continue
        name=row.get('mEntityFullName','').rsplit('.',1)[-1]
        match=re.fullmatch(r'([a-z0-9_]*door[a-z0-9_]*)_mesh[0-9a-f]+',name,re.I)
        if not match:continue  # Glass/destructible objects need their own state mapping.
        model='Data/Scene/general/building/'+match[1]+'_collision.xml'
        values=switch.find('mDoorRelativeZRotation')
        if values is None:continue
        rotations=tuple(float(c.get('v')) for c in values.findall('mDoorRelativeZRotation'))
        if (values.get('ArrayCount')!='3' or len(rotations)!=3
                or any(not math.isfinite(v) or abs(v)>math.tau for v in rotations)):continue
        entity=int(row.get('mID'));initial=int(switch.get('mStatus'))
        if not 0<entity<2**24 or initial not in (0,1,2) or entity in seen:raise ValueError('Door catalogue identity differs')
        seen.add(entity)
        instance=Instance(model,tuple(float(row.get('mPos'+a)) for a in 'XYZ'),
                          tuple(float(row.get('mRotate'+a)) for a in 'XYZ'),float(row.get('mScale')))
        destruct=row.find('mDestructStatus')
        parts=()
        if destruct is not None and destruct.get('mType')=='EStatus_IRREVERSIBLE':
            rows=destruct.findall('mPartStatus/mPartStatus')
            values=tuple((int(p.get('mDamageThreshold')),int(p.get('mPartStatus'))) for p in rows)
            if len(values)==4 and all(0<threshold<=health<=1000000 for threshold,health in values):
                parts=values
        result.append(Door(entity,instance,rotations,initial,parts))
        if len(result)>4096:raise ValueError('Door catalogue exceeds bound')
    return result


def read_destructibles(path):
    root=read_scene(Path(path),'EntityStatusInPxScene')
    result={}
    for row in root.iter('mTable'):
        name=row.get('mEntityFullName','').rsplit('.',1)[-1]
        match=re.fullmatch(r'((?:RO_Roadblocks_001|FA_object_010[a-g]|FM_object_02e|MJ_Lowwall_[a-z0-9_]+)_DM)_mesh[0-9a-f]+',name,re.I)
        if match is None:continue
        status=row.find('mDestructStatus')
        if status is None or status.get('mType')!='EStatus_IRREVERSIBLE':continue
        parts=tuple((int(part.get('mDamageThreshold')),int(part.get('mPartStatus')))
                    for part in status.findall('mPartStatus/mPartStatus'))
        if not 1<=len(parts)<=9 or any(not 0<threshold<=health<=1000000 for threshold,health in parts):
            continue
        entity=int(row.get('mID'))
        if not 0<entity<2**24 or entity in result:raise ValueError('Invalid destructible entity ID')
        instance=Instance('Data/Scene/general/building/'+match[1]+'_collision.xml',
                          tuple(float(row.get('mPos'+a)) for a in 'XYZ'),
                          tuple(float(row.get('mRotate'+a)) for a in 'XYZ'),float(row.get('mScale')))
        result[entity]=Door(entity,instance,(0.,)*3,0,parts)
    return result


class DynamicDoors:
    CELL=1000

    def __init__(self,doors,assets):
        self.assets=assets;self.states=None;self.destroyed=set();self.items=[];self.grid={};self.fallback=0
        self.health={}
        self.poses=[]
        for door in doors:
            model=assets.get(door.instance.path)
            if model is None:self.fallback+=1;continue
            radius=door.instance.scale*math.sqrt(sum(max(abs(a),abs(b))**2 for a,b in zip(model.root.lower,model.root.upper)))
            if not 0<radius<5000:self.fallback+=1;continue
            index=len(self.items);self.items.append((door,model))
            instance=door.instance
            self.poses.append(tuple(Instance(instance.path,instance.position,
                                             (*instance.angles[:2],instance.angles[2]+rotation),instance.scale)
                                    if rotation else instance for rotation in door.rotations))
            x,y,_=door.instance.position
            for gx in range(math.floor((x-radius)/self.CELL),math.floor((x+radius)/self.CELL)+1):
                for gy in range(math.floor((y-radius)/self.CELL),math.floor((y+radius)/self.CELL)+1):
                    self.grid.setdefault((gx,gy),set()).add(index)

    def candidates(self,start,end,padding=0):
        candidates=set()
        for gx in range(math.floor((min(start[0],end[0])-padding)/self.CELL),math.floor((max(start[0],end[0])+padding)/self.CELL)+1):
            for gy in range(math.floor((min(start[1],end[1])-padding)/self.CELL),math.floor((max(start[1],end[1])+padding)/self.CELL)+1):
                candidates.update(self.grid.get((gx,gy),()))
        for index in candidates:
            door,model=self.items[index]
            if door.entity in self.destroyed:continue
            state=self.states.get(door.entity,door.initial) if self.states is not None else door.initial
            if state not in (0,1,2):state=door.initial
            yield door,model,self.poses[index][state]

    def blocks(self,start,end,padding=0,mode='solid'):
        for door,model,instance in self.candidates(start,end,padding):
            a,b=instance.local_ray(start,end)
            health=self.health.get(door.entity,())
            removed=tuple(index for index,value in enumerate(health) if not value)
            if model.blocks(a,b,padding/instance.scale,mode,removed):return True
        return False

    def first_impact(self,start,end):
        closest=None
        for door,model,instance in self.candidates(start,end):
            if not door.parts:continue
            a,b=instance.local_ray(start,end)
            if bounds_entry(a,b,model.root.lower,model.root.upper) is None:continue
            health=self.health.get(door.entity)
            for shape in model.shapes:
                part=0 if len(door.parts)==1 else shape.part
                if (part is None or part>=len(door.parts) or health is not None and not health[part] or not shape.planes
                        or 'physxThrough' in shape.flags):continue
                fraction=plane_entry(a,b,shape.planes)
                if fraction is not None and (closest is None or fraction<closest[0]):
                    closest=(fraction,door.entity,part)
        return closest
