"""Finite original-Thai firearm, ammunition and equipment ground loot.

The original 0x821 entity-type 1/subtype 2 is one ground item. Container
loot has a separate slot-list protocol and is deliberately not encoded here.
"""
from dataclasses import dataclass,replace
import math
import struct
from offline_inventory import Item,MAX_AMMO,supported,stack_limit,item_fields,read_item,item_uids
from offline_weapons import magazine_capacity,AMMUNITION,WEAPONS,is_weapon
from offline_items import EXTRA_ITEMS,is_extra

# Server working-set bound for independent 0x821 entities. This is unrelated
# to the original inventory delta's fixed 128-row array.
MAX_GROUND_STACKS=512
PICKUP_DISTANCE=500  # Original client EntityTable.m_nMaxOpDistance, cm (both supported items).


@dataclass(frozen=True)
class GroundStack:
    entity: int
    position: tuple
    item: Item
    magazine: int = 0

    def spawn(self):
        # DCAC50 common entity: config, UID, three NUL strings, XYZ+flag,
        # rotation, entity kind, kind-specific union, four bools, state, owners.
        name=(b'LocalM4A1\0' if self.item.template==10201 else b'LocalWeapon\0') if is_weapon(self.item) else b'LocalAmmo\0'
        body=struct.pack('>IQI',self.item.template,self.entity,len(name))+name
        body+=struct.pack('>I',1)+b'\0'+struct.pack('>I',1)+b'\0'
        body+=struct.pack('>3iBfI',*self.position,0,0.,1)
        # Subtype 2 keeps count and durability in separate DWORDs.
        body+=struct.pack('>IQB5I',0,0,2,self.item.template,self.item.count,self.entity,0,
                          self.item.current_durability or 0)
        body+=bytes(4)+struct.pack('>IB',0,0)
        return 0x821,body


class OfflineGroundLoot:
    def __init__(self):
        self.stacks={}
        self.next_entity=0x400001
        self.announced=False
        self.last_rejection=None
        self.recent_pickups={}

    def snapshot(self):
        return {'next_entity':self.next_entity,'stacks':[
            {'entity':stack.entity,'position':list(stack.position),'magazine':stack.magazine,
             'item':item_fields(stack.item)}
            for _,stack in sorted(self.stacks.items())]}

    @classmethod
    def restore(cls,data,inventory):
        if not isinstance(data,dict) or set(data)!={'next_entity','stacks'}:
            raise ValueError('Unknown ground-loot profile schema')
        if (type(data['next_entity']) is not int or not 0x400001<=data['next_entity']<=2**32
                or not isinstance(data['stacks'],list) or len(data['stacks'])>MAX_GROUND_STACKS):
            raise ValueError('Invalid ground entity allocator/count')
        world=cls()
        world.next_entity=data['next_entity']
        uids={uid for item in inventory.items.values() for uid in item_uids(item)}
        for row in data['stacks']:
            if not isinstance(row,dict) or set(row) not in ({'entity','position','item'},
                                                          {'entity','position','item','magazine'}):
                raise ValueError('Unknown ground-stack schema')
            entity,position,fields=row['entity'],row['position'],row['item']
            if (type(entity) is not int or not 0x400001<=entity<world.next_entity
                    or entity in world.stacks or not isinstance(position,list) or len(position)!=3
                    or any(type(x) is not int or abs(x)>=2000000 for x in position)
                    or not isinstance(fields,dict)):
                raise ValueError('Invalid ground identity/position/item fields')
            item=read_item(fields)
            identities=item_uids(item)
            magazine=row.get('magazine',0)
            if (not cls.supported(item) or type(magazine) is not int or magazine<0
                    or is_weapon(item) and (magazine>magazine_capacity(item) or 'magazine' not in row)
                    or not is_weapon(item) and magazine!=0
                    or any(not 0<uid<inventory.next_uid or uid in uids for uid in identities)
                    or len(set(identities))!=len(identities)):
                raise ValueError('Unsupported or duplicate ground item/magazine')
            world.stacks[entity]=GroundStack(entity,tuple(position),item,magazine)
            uids.update(identities)
        return world

    @staticmethod
    def supported(item):
        return supported(item)

    @staticmethod
    def error(entity):
        # Kind 1 requires the additional entity DWORD after the error.
        return [(0x3b66,struct.pack('>BII',1,1,entity))]

    def add(self,item,position,magazine=0):
        if (not self.supported(item) or type(magazine) is not int or magazine<0
                or is_weapon(item) and magazine>magazine_capacity(item)
                or not is_weapon(item) and magazine!=0
                or len(self.stacks)>=MAX_GROUND_STACKS or self.next_entity>=2**32
                or len(position)!=3 or any(type(x) is not int or abs(x)>=2000000 for x in position)):
            raise ValueError('Unsupported or out-of-bounds ground item/magazine')
        stack=GroundStack(self.next_entity,tuple(position),item,magazine)
        self.next_entity+=1
        self.stacks[stack.entity]=stack
        return stack

    def announce(self):
        if self.announced:
            return []
        self.announced=True
        return [stack.spawn() for stack in self.stacks.values()]

    def release_plan(self,item,position,magazine,next_uid,*,replacing=False):
        """Reserve enough room for the complete ground drop before changing a slot."""
        weapon=is_weapon(item)
        parts=[part for _,part in sorted(item.parts)]
        bare=replace(item,parts=()) if parts else item
        overflow=magazine-min(magazine,magazine_capacity(bare)) if weapon else 0
        if overflow:
            if next_uid>=2**64-1:
                return None
            parts.append(Item(3,WEAPONS[item.template].ammunition,next_uid,overflow))
        if (len(self.stacks)-int(replacing)+1+len(parts)>MAX_GROUND_STACKS
                or self.next_entity+1+len(parts)>2**32):
            return None
        x,y,z=position
        entries=[(bare,position,magazine-overflow)]
        directions=((1,0),(1,1),(0,1),(-1,1),(-1,0),(-1,-1),(0,-1),(1,-1))
        for part,(dx,dy) in zip(parts,directions):
            px=x+45*dx if abs(x+45*dx)<2000000 else x-90*dx
            py=y+45*dy if abs(y+45*dy)<2000000 else y-90*dy
            entries.append((part,(px,py,z),0))
        return entries

    def release(self,entries,inventory):
        stacks=[self.add(*entry) for entry in entries]
        inventory.next_uid=max(inventory.next_uid,*(stack.item.uid+1 for stack in stacks))
        return [stack.spawn() for stack in stacks]

    def pickup(self,body,inventory,actor_uid,player_position,can_interact,*,remember=True,selected_slot=0):
        self.last_rejection=None
        if len(body) not in (33,41):
            self.last_rejection={'reason':'length'}
            return []
        entity,slot,owner,container,destination,automatic,*camera=struct.unpack('>IIQBHB3iB',body[:33])
        stack=self.stacks.get(entity)
        direct_part=container==3 and not automatic and owner!=0
        valid=(can_interact and self.announced and slot in (0,0xffffffff)
               and automatic in (0,1) and (owner in (0,actor_uid) or direct_part))
        if remember and valid and stack is None and entity in self.recent_pickups:
            # The inventory delta and notification already went out on TCP.
            # Repeat only the idempotent world removal for stale selections.
            return [(0x82b,struct.pack('>Q',entity))]
        actor_distance=math.dist(player_position,stack.position) if stack else math.inf
        request_camera=tuple(camera[:3])
        camera_distance=(math.dist(request_camera,stack.position) if stack and any(request_camera)
            and all(abs(v)<2000000 for v in request_camera) else math.inf)
        # The original sender includes the live camera position (535000+38).
        # Walking command keyframes can lag behind it. Retain the original
        # 500 cm range and accept either independently bounded viewpoint.
        nearby=min(actor_distance,camera_distance)<=PICKUP_DISTANCE
        if not valid or stack is None or not nearby:
            self.last_rejection={'reason':'distance' if stack and not nearby else 'identity_or_state',
                'entity':entity,'actor_distance_cm':round(actor_distance) if math.isfinite(actor_distance) else None,
                'camera_distance_cm':round(camera_distance) if math.isfinite(camera_distance) else None}
            return self.error(entity)
        if direct_part:
            key=inventory.ground_part_target(owner,destination,stack.item)
            if key is None:
                self.last_rejection={'reason':'attachment_destination','entity':entity}
                return self.error(entity)
            previous=dict(inventory.items[key].parts).get(destination)
            replacement=[]
            if previous is not None:
                replacement=self.release_plan(previous,stack.position,0,inventory.next_uid,replacing=True)
                if replacement is None:
                    return self.error(entity)
            installed=inventory.install_ground_part(key,destination,stack.item)
            if installed is None:
                self.last_rejection={'reason':'attachment_ammunition_space','entity':entity}
                return self.error(entity)
            changed,_=installed
            return self.complete_pickup(stack,slot,inventory,changed,replacement,remember)
        wearable=stack.item.kind==20 and is_extra(stack.item)
        weapon=is_weapon(stack.item)
        if automatic and weapon:
            key=inventory.pickup_weapon_slot(stack.item,selected_slot)
        elif wearable:
            key=(1,EXTRA_ITEMS[stack.item.template].slot)
        elif automatic:
            equip=((EXTRA_ITEMS[stack.item.template].slot,) if
                   is_extra(stack.item) and EXTRA_ITEMS[stack.item.template].slot else ())
            key=next(((1,i) for i in equip if (1,i) not in inventory.items),None)
            if key is None and stack_limit(stack.item)>1:
                key=next((key for key,item in sorted(inventory.items.items())
                          if item.kind==stack.item.kind and item.template==stack.item.template
                          and (stack.item.kind!=3 or key[0]==2) and (stack.item.kind==3 or
                              item.count+stack.item.count<=stack_limit(stack.item))),None)
            if key is None:
                key=next(((2,i) for i in range(128) if (2,i) not in inventory.items),None)
        else:
            key=(container,destination)
        if key is None or not inventory.fits(key,stack.item):
            self.last_rejection={'reason':'destination_or_capacity','entity':entity}
            return self.error(entity)
        target=inventory.items.get(key)
        replace_equipped=wearable or weapon
        replacement=[]
        if replace_equipped and target is not None:
            rounds=inventory.weapon_magazines.get(target.uid,0)
            replacement=self.release_plan(target,stack.position,rounds,max(inventory.next_uid,stack.item.uid+1),
                                          replacing=True)
            if replacement is None:
                self.last_rejection={'reason':'replacement_entity_limit','entity':entity}
                return self.error(entity)
        ammo_pickup=stack.item.kind==3 and key[0]==2
        if ammo_pickup:
            # Even the native explicit-slot pickup can name a new bag slot.
            # Consolidate matching rounds instead of leaving one pile per click.
            if target is not None and (target.kind!=3 or target.template!=stack.item.template):
                self.last_rejection={'reason':'occupied_or_full','entity':entity}
                return self.error(entity)
            changed=inventory.collect_ammunition(stack.item,key)
            if changed is None:
                self.last_rejection={'reason':'occupied_or_full','entity':entity}
                return self.error(entity)
        else:
            changed=[key]
        if not replace_equipped and not ammo_pickup and target is not None and (stack_limit(stack.item)<=1 or target.kind!=stack.item.kind or target.template!=stack.item.template
                                   or target.count+stack.item.count>stack_limit(stack.item)):
            self.last_rejection={'reason':'occupied_or_full','entity':entity}
            return self.error(entity)
        if not ammo_pickup:
            inventory.items[key]=(replace(target,count=target.count+stack.item.count)
                                  if target and not replace_equipped else stack.item)
        if weapon:
            inventory.weapon_magazines[stack.item.uid]=stack.magazine
            if target is not None:
                inventory.weapon_magazines.pop(target.uid,None)
        return self.complete_pickup(stack,slot,inventory,changed,replacement,remember)

    def complete_pickup(self,stack,slot,inventory,changed,replacement,remember):
        entity=stack.entity
        inventory.next_uid=max(inventory.next_uid,stack.item.uid+1)
        del self.stacks[entity]
        spawned=self.release(replacement,inventory) if replacement else []
        if remember:
            if len(self.recent_pickups)>=MAX_GROUND_STACKS:
                del self.recent_pickups[next(iter(self.recent_pickups))]
            self.recent_pickups[entity]=None
        # Apply the bag delta, remove the entire single-item entity, then
        # emit the original pickup-template/count sound notification.
        notice=struct.pack('>IIBII',entity,slot,stack.item.kind if is_weapon(stack.item) else 3,stack.item.template,stack.item.count)
        if is_weapon(stack.item):
            notice+=bytes(4)  # Original kind 1/2 union has three DWORDs.
        return [inventory.delta(changed),(0x82b,struct.pack('>Q',entity)),*spawned,(0x3b64,notice)]

    def drop(self,body,inventory,actor_uid,player_position,can_interact,magazine=0):
        if len(body) not in (15,23):
            return []
        command,container,slot,quantity,owner,current=struct.unpack('>BBHHQB',body[:15])
        key=(container,slot)
        item=inventory.items.get(key)
        # Original UI 0x13D74EE sends quantity zero when dropping a whole
        # item. The client's live M4A1 drop uses exactly this form.
        if item is not None and quantity==0:
            quantity=item.count
        if (command!=2 or current!=1 or not can_interact or not inventory.valid_slot(key)
                or owner not in (0,actor_uid) or item is None or not self.supported(item)
                or not 0<quantity<=item.count or quantity<item.count and inventory.next_uid>=2**64-1):
            return [inventory.reply(2,1)]
        # The owning gameplay session commits inventory and world together
        # before sending any acknowledgement when world persistence is used.
        dropped=item if quantity==item.count else replace(item,count=quantity,uid=inventory.next_uid)
        entries=self.release_plan(dropped,tuple(player_position),magazine if is_weapon(item) else 0,inventory.next_uid)
        if entries is None:
            return [inventory.delta([key]),inventory.reply(2,1)]
        spawned=self.release(entries,inventory)
        if quantity==item.count:
            del inventory.items[key]
        else:
            inventory.items[key]=replace(item,count=item.count-quantity)
        return [*spawned,inventory.delta([key]),inventory.reply(2,template=item.template)]
