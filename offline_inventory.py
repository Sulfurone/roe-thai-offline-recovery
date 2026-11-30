"""Bounded original-Thai inventory transfers and a small equipment catalogue.

Known firearms/ammunition and whitelisted generic item variants are encoded.
External containers and item-use operations remain separate protocols.
Ground drop is implemented by offline_ground_loot.
"""
from dataclasses import dataclass,replace
import struct
from offline_weapons import WEAPONS,AMMUNITION,AMMO_STACK_MAX,is_weapon,magazine_capacity,MAX_LOADED_AMMO
from offline_items import EXTRA_ITEMS,is_extra
from offline_attachments import compatible

WEAPON_TEMPLATE=10201
AMMO_TEMPLATE=30001
MAX_AMMO=AMMO_STACK_MAX
MAX_RESERVE=128*MAX_AMMO


def stack_limit(item):
    return EXTRA_ITEMS[item.template].max_stack if is_extra(item) else MAX_AMMO if item.kind==3 and item.template in AMMUNITION else 1


def supported(item):
    base=is_weapon(item) or is_extra(item) or (item.kind==3 and item.template in AMMUNITION and 0<item.count<=MAX_AMMO)
    indices=[index for index,_ in item.parts]
    spec=EXTRA_ITEMS.get(item.template)
    condition=(item.durability is None or item.kind==20 and spec is not None and spec.durability>0
               and type(item.durability) is int and 0<=item.durability<=spec.durability)
    return (base and condition and len(indices)<=7 and len(set(indices))==len(indices)
            and all(type(index) is int and 0<=index<7 and not part.parts
                    and compatible(item,part,index) for index,part in item.parts))


@dataclass(frozen=True)
class Item:
    kind: int
    template: int
    uid: int
    count: int
    parts: tuple = ()
    durability: int | None = None

    @property
    def current_durability(self):
        spec=EXTRA_ITEMS.get(self.template)
        if self.kind!=20 or spec is None or not spec.durability:
            return None
        return spec.durability if self.durability is None else self.durability

    def wire(self,magazine=0, *, expiration=None):
        # OBJECT_INFO has only empty / unique / stack union branches. These
        # are unrelated to ItemTable.mCategory (ammo=3, parts=4, etc.).
        weapon=is_weapon(self)
        wire_kind=0 if self.kind==0 else 1 if weapon or self.kind==20 else 2
        base=struct.pack('>BBIQIIBBIH',wire_kind,0,self.template,self.uid,
                         self.count if expiration is None else expiration,0,0,0,0,0)
        if wire_kind==1:
            # Native F61EC0 reads attachments from the bounded 12-byte rows,
            # NOT the preceding seven opaque DWORDs. Row 7 carries ammo type
            # and loaded rounds. Omitting it resets the native gun to zero.
            rows=[(index,part.template,0) for index,part in sorted(self.parts)]
            if weapon:
                if type(magazine) is not int or not 0<=magazine<=magazine_capacity(self):
                    raise ValueError('Loaded rounds exceed the weapon capacity')
                rows.append((7,WEAPONS[self.template].ammunition,magazine))
            # F61EC0 calls native 1118C80 for these seven weapon attributes.
            # Confirmed fields are range [0], damage [4], capacity [5]. Keep
            # the remaining, still unidentified attributes at the old zero.
            attributes=((30000 if 10401<=self.template<=10403 else 100000,0,0,0,20,
                         magazine_capacity(self),0) if weapon else (0,)*7)
            extra=struct.pack('>9I',self.current_durability or 0,
                              *attributes,len(rows))
            extra+=b''.join(struct.pack('>3I',*row) for row in rows)+bytes(4)
        elif wire_kind==2:
            extra=struct.pack('>H',self.count)+bytes(22)
        else:
            extra=b'\0'
        return base+extra+bytes(4)


EMPTY=Item(0,0,0,0)


def item_uids(item):
    return [item.uid]+[part.uid for _,part in item.parts]


def item_fields(item):
    row=dict(kind=item.kind,template=item.template,uid=item.uid,count=item.count)
    if item.parts:
        row['parts']=[dict(index=index,**item_fields(part)) for index,part in sorted(item.parts)]
    if item.durability is not None:row['durability']=item.durability
    return row


def read_item(row,nested=False):
    fields={'kind','template','uid','count'}
    if (not isinstance(row,dict) or not fields<=set(row)<=fields|{'parts','durability'}
            or any(type(row[k]) is not int for k in fields)):
        raise ValueError('Unknown offline item schema')
    if 'durability' in row and type(row['durability']) is not int:
        raise ValueError('Invalid item durability field')
    parts=row.get('parts',[])
    if nested and parts or not isinstance(parts,list) or len(parts)>7:
        raise ValueError('Invalid nested offline parts')
    decoded=[]
    for part in parts:
        if not isinstance(part,dict) or set(part)!=fields|{'index'} or type(part['index']) is not int:
            raise ValueError('Unknown installed part schema')
        decoded.append((part['index'],read_item({k:part[k] for k in fields},True)))
    item=Item(*(row[k] for k in ('kind','template','uid','count')),tuple(decoded),row.get('durability'))
    if not supported(item):
        raise ValueError('Unsupported offline item or installed part')
    return item


class OfflineInventory:
    def __init__(self,reserve=120):
        if type(reserve) is not int or not 0<=reserve<=MAX_AMMO:
            raise ValueError('Initial offline ammunition stack exceeds the original stack limit')
        self.items={(1,1):Item(1,WEAPON_TEMPLATE,0x100101,1)}
        if reserve:
            self.items[2,0]=Item(3,AMMO_TEMPLATE,0x100102,reserve)
        self.next_uid=0x100103
        # Loaded rounds per carried weapon uid; the original keeps one
        # magazine per gun, not per character.
        self.weapon_magazines={}
        self.last_transfer_event=None

    @staticmethod
    def valid_slot(key):
        container,slot=key
        return (container==1 and slot in (1,2,3,5,10,11,12)) or (container==2 and 0<=slot<128)

    @classmethod
    def fits(cls,key,item):
        if not cls.valid_slot(key):
            return False
        if is_weapon(item):
            return key[0]==1 and key[1] in WEAPONS[item.template].slots
        return key[0]==2 or is_extra(item) and EXTRA_ITEMS[item.template].slot==key[1]

    @property
    def reserve(self):
        return sum(item.count for (container,_),item in self.items.items()
                   if container==2 and item.kind==3)

    def reserve_for(self,template):
        return sum(item.count for (container,_),item in self.items.items()
                   if container==2 and item.kind==3 and item.template==template)

    def weapon(self):
        return next((item for item in self.items.values() if is_weapon(item)),None)

    def weapon_slot(self):
        return next((slot for (container,slot),item in self.items.items()
                     if container==1 and is_weapon(item)),None)

    def pickup_weapon_slot(self, item, selected):
        slots = WEAPONS[item.template].slots
        for slot in slots:
            if (1, slot) not in self.items:
                return (1, slot)
        return (1, selected if selected in slots else slots[0])

    def full_body(self, equipped_clothes=()):
        body=struct.pack('>I',len(self.items)+len(equipped_clothes))
        for (container,slot),item in sorted(self.items.items()):
            body+=bytes((container,slot))+self.item_wire(item)
        for (container,slot),item in equipped_clothes:
            body+=bytes((container,slot))+item.wire(expiration=0)
        return body+bytes(8)+b'\1'

    def item_wire(self,item):
        return item.wire(self.weapon_magazines.get(item.uid,0))

    def delta(self,keys):
        keys=sorted(set(keys))
        # Original delta DTO has 128 native rows before its final owner flag.
        if len(keys)>128 or any(not self.valid_slot(key) for key in keys):
            raise ValueError('Inventory delta exceeds the local slot bound')
        body=bytes((len(keys),))
        for container,slot in keys:
            body+=struct.pack('>HB',slot,container)+self.item_wire(self.items.get((container,slot),EMPTY))
        return 0x3e82,body+b'\1'

    @staticmethod
    def reply(command,error=0,template=0):
        return 0x3e81,struct.pack('>BIIB',command,error,template,1)

    def transfer(self,source,destination,quantity):
        item=self.items.get(source)
        target=self.items.get(destination)
        if (not self.valid_slot(source) or not self.valid_slot(destination)
                or item is None or not 0<quantity<=item.count
                or not self.fits(destination,item)):
            return [self.reply(1,1)]
        if source==destination:
            return [self.reply(1)]
        if (item.kind==20 and destination[0]==2
                or target is not None and target.kind==20 and source[0]==2):
            return [self.reply(1,1)]
        updated=dict(self.items)
        changed={source,destination}
        if target is None:
            if quantity==item.count:
                updated.pop(source)
                updated[destination]=item
            else:
                if self.next_uid>=2**64:
                    return [self.reply(1,1)]
                updated[source]=replace(item,count=item.count-quantity)
                updated[destination]=replace(item,count=quantity,uid=self.next_uid)
                self.next_uid+=1
        elif item.kind==target.kind and item.template==target.template and stack_limit(item)>1:
            if target.count+quantity>stack_limit(item):
                return [self.reply(1,1)]
            updated[destination]=replace(target,count=target.count+quantity)
            if quantity==item.count:
                updated.pop(source)
            else:
                updated[source]=replace(item,count=item.count-quantity)
        elif quantity==item.count and self.fits(source,target):
            updated[source],updated[destination]=target,item
        elif (source[0]==2 and destination[0]==1 and quantity<item.count
                and self.fits(source,target)):
            # The native equipment drag can request one item from a stack.
            # Keep its remainder and return the previous equipped item to a
            # separate bag slot. Reject atomically when that slot is absent.
            spare=next(((2,i) for i in range(128) if (2,i) not in updated),None)
            if spare is None or self.next_uid>=2**64:
                return [self.reply(1,1)]
            updated[source]=replace(item,count=item.count-quantity)
            updated[destination]=replace(item,count=quantity,uid=self.next_uid)
            updated[spare]=target
            self.next_uid+=1
            changed.add(spare)
        else:
            return [self.reply(1,1)]
        self.items=updated
        # Apply the actual slot updates before acknowledging the operation.
        return [self.delta(changed),self.reply(1,template=item.template)]

    def handle(self,body):
        self.last_transfer_event=None
        if not body:
            return []
        command=body[0]
        if command==6:
            return self.transfer_part(body)
        if command!=1:
            return [self.reply(command,1)]
        if len(body) not in (10,18):
            return []
        command,src,src_slot,dst,dst_slot,quantity,current=struct.unpack('>BBHBHHB',body[:10])
        if current!=1:
            return [self.reply(1,1)]
        source=self.items.get((src,src_slot))
        target=self.items.get((dst,dst_slot))
        replies=self.transfer((src,src_slot),(dst,dst_slot),quantity)
        self.last_transfer_event=dict(source=[src,src_slot],destination=[dst,dst_slot],quantity=quantity,
            source_template=source.template if source else None,source_count=source.count if source else 0,
            target_template=target.template if target else None,target_count=target.count if target else 0,
            accepted=any(mid==0x3e81 and struct.unpack_from('>I',payload,1)[0]==0
                         for mid,payload in replies))
        return replies

    def transfer_part(self,body):
        if len(body) not in (26,34):
            return []
        command,source_uid,src,src_slot,target_uid,dst,dst_slot,quantity,current=struct.unpack('>BQBHQBHHB',body[:26])
        failure=[self.reply(6,1)]
        if current!=1 or quantity!=1 or src not in (1,2,3) or dst not in (1,2,3):
            return failure
        # Container 3 addresses a part index inside the weapon identified by
        # UID. Other containers address a real inventory slot plus its UID.
        source_key=(next((k for k,v in self.items.items() if v.uid==source_uid and is_weapon(v)),None)
                    if src==3 else (src,src_slot))
        source=self.items.get(source_key)
        part=(dict(source.parts).get(src_slot) if source is not None and src==3 else source)
        # Original F625B0 identifies ordinary bag sources by slot with UID 0.
        # The explicit-identity path also exists in real client captures.
        if (source is None or source_uid not in (0,source.uid) or src==3 and source_uid==0
                or part is None or part.kind!=4
                or not is_extra(part) or part.count!=1):
            return failure
        target_key=(next((k for k,v in self.items.items() if v.uid==target_uid and is_weapon(v)),None)
                    if dst==3 else (dst,dst_slot))
        target=self.items.get(target_key)
        if dst==3:
            if target is None or not compatible(target,part,dst_slot):
                return failure
            previous=dict(target.parts).get(dst_slot)
        else:
            # The native UI uses zero for an empty bag target UID.
            if (target_key is None or not self.fits(target_key,part)
                    or target is not None or target_uid!=0):
                return failure
            previous=None
        if source_key==target_key:
            return [self.reply(6)] if src==dst==3 and src_slot==dst_slot else failure
        if previous is not None and src==3 and not compatible(source,previous,src_slot):
            return failure
        updated=dict(self.items)
        if src==3:
            parts=dict(source.parts)
            if previous is None:parts.pop(src_slot)
            else:parts[src_slot]=previous
            updated[source_key]=replace(source,parts=tuple(sorted(parts.items())))
        elif previous is None:
            del updated[source_key]
        else:
            updated[source_key]=previous
        if dst==3:
            parts=dict(target.parts)
            parts[dst_slot]=part
            updated[target_key]=replace(target,parts=tuple(sorted(parts.items())))
        else:
            updated[target_key]=part
        changed=self.commit_part_change(updated,{source_key,target_key})
        if changed is None:return failure
        return [self.delta(changed),self.reply(6,template=part.template)]

    def ground_part_target(self,uid,index,part):
        for key,weapon in self.items.items():
            if key[0]==1 and weapon.uid==uid and compatible(weapon,part,index):
                return key
        return None

    def install_ground_part(self,key,index,part):
        weapon=self.items[key]
        parts=dict(weapon.parts)
        previous=parts.get(index)
        parts[index]=part
        updated=dict(self.items)
        updated[key]=replace(weapon,parts=tuple(sorted(parts.items())))
        changed=self.commit_part_change(updated,{key},minimum_uid=part.uid+1)
        return (changed,previous) if changed is not None else None

    def commit_part_change(self,updated,changed,minimum_uid=1):
        # Removing an extension must never erase loaded rounds. Stage the
        # overflow as ordinary ammunition; reject atomically if the bag is full.
        magazines=dict(self.weapon_magazines)
        next_uid=max(self.next_uid,minimum_uid)
        for key,weapon in list(updated.items()):
            if not is_weapon(weapon):continue
            loaded=magazines.get(weapon.uid,0)
            capacity=magazine_capacity(weapon)
            remaining=max(0,loaded-capacity)
            if not remaining:continue
            magazines[weapon.uid]=capacity
            ammo=WEAPONS[weapon.template].ammunition
            for bag_key,stack in sorted(updated.items()):
                if bag_key[0]!=2 or stack.kind!=3 or stack.template!=ammo:continue
                amount=min(remaining,MAX_AMMO-stack.count)
                if amount:
                    updated[bag_key]=replace(stack,count=stack.count+amount)
                    changed.add(bag_key);remaining-=amount
                if not remaining:break
            for slot in range(128):
                if not remaining:break
                bag_key=(2,slot)
                if bag_key in updated:continue
                if next_uid>=2**64-1:return None
                amount=min(remaining,MAX_AMMO)
                updated[bag_key]=Item(3,ammo,next_uid,amount)
                next_uid+=1;remaining-=amount;changed.add(bag_key)
            if remaining:return None
        self.items=updated
        self.weapon_magazines=magazines
        self.next_uid=next_uid
        return changed

    def consume(self,quantity,template=AMMO_TEMPLATE):
        if template not in AMMUNITION or not 0<=quantity<=self.reserve_for(template):
            raise ValueError('Not enough offline ammunition')
        changed=[]
        for key,item in sorted(list(self.items.items())):
            if not quantity:
                break
            if key[0]!=2 or item.kind!=3 or item.template!=template:
                continue
            used=min(quantity,item.count)
            quantity-=used
            changed.append(key)
            if used==item.count:
                del self.items[key]
            else:
                self.items[key]=replace(item,count=item.count-used)
        return self.delta(changed)

    def collect_ammunition(self,item,preferred=None):
        """Pack one pickup and existing matching bag rounds, atomically.

        Retained stacks keep their identities. A pickup never creates rounds
        or exceeds the original 999-round stack and 128-slot bag bounds.
        None means no room; the inventory is unchanged in that case.
        """
        if item.kind!=3 or item.template not in AMMUNITION or not supported(item):
            raise ValueError('Expected a supported ammunition pickup')
        keys=sorted(k for k,v in self.items.items()
                    if k[0]==2 and v.kind==3 and v.template==item.template)
        total=item.count+sum(self.items[k].count for k in keys)
        slots=list(keys)
        if (preferred is not None and preferred[0]==2 and self.valid_slot(preferred)
                and preferred not in self.items):slots.append(preferred)
        slots.extend((2,i) for i in range(128) if (2,i) not in self.items and (2,i) not in slots)
        needed=(total+MAX_AMMO-1)//MAX_AMMO
        if needed>len(slots):return None
        updated=dict(self.items)
        for key in keys:del updated[key]
        for key in slots[:needed]:
            count=min(MAX_AMMO,total);total-=count
            updated[key]=replace(self.items.get(key,item),count=count)
        changed=[key for key in set(keys+slots[:needed]) if self.items.get(key)!=updated.get(key)]
        self.items=updated
        return changed

    def snapshot(self,magazine,selected_slot):
        return {'version':2,'magazine':magazine,'selected_slot':selected_slot,
                'next_uid':self.next_uid,'items':[
                    dict(container=key[0],slot=key[1],**item_fields(item))
                    for key,item in sorted(self.items.items())],
                'weapon_magazines':[{'uid':uid,'magazine':count}
                                    for uid,count in sorted(self.weapon_magazines.items())]}

    @classmethod
    def restore(cls,data):
        fields={'version','magazine','selected_slot','next_uid','items'}
        if not isinstance(data,dict) or set(data) not in (fields,fields|{'weapon_magazines'}):
            raise ValueError('Unknown offline inventory profile schema')
        version=1 if set(data)==fields else 2
        if data['version']!=version:
            raise ValueError('Unknown offline inventory profile schema')
        for field,minimum,maximum in [('version',1,2),('magazine',0,MAX_LOADED_AMMO),
                                      ('selected_slot',0,6),('next_uid',1,2**64-1)]:
            if type(data[field]) is not int or not minimum<=data[field]<=maximum:
                raise ValueError(f'Invalid offline profile {field}')
        if not isinstance(data['items'],list) or len(data['items'])>135:
            raise ValueError('Too many offline inventory entries')
        inventory=cls(0)
        inventory.items={}
        inventory.next_uid=data['next_uid']
        uids=set()
        for row in data['items']:
            required={'container','slot','kind','template','uid','count'}
            if not isinstance(row,dict) or not required<=set(row)<=required|{'parts','durability'}:
                raise ValueError('Unknown offline item schema')
            if any(type(row[k]) is not int for k in ('container','slot')):
                raise ValueError('Offline item fields must be integers')
            key=(row['container'],row['slot'])
            item=read_item({k:v for k,v in row.items() if k not in ('container','slot')})
            identities=item_uids(item)
            legacy_bag_weapon=key[0]==2 and inventory.valid_slot(key) and is_weapon(item)
            if (not (inventory.fits(key,item) or legacy_bag_weapon) or key in inventory.items
                    or any(not 0<uid<inventory.next_uid or uid in uids for uid in identities)
                    or len(set(identities))!=len(identities)):
                raise ValueError('Invalid or duplicate offline item identity/slot')
            if not supported(item):
                raise ValueError('Unsupported offline item type/count')
            inventory.items[key]=item
            uids.update(identities)
        # Older saves can still contain a gun in the bag. The gameplay path
        # moves these to the world after landing.
        weapons=[item for item in inventory.items.values() if is_weapon(item)]
        if inventory.reserve>MAX_RESERVE:
            raise ValueError('Offline loadout exceeds its supported limits')
        if version==1:
            # v1 profiles carried a single gun whose magazine was global.
            weapon=next(iter(weapons),None)
            if weapon is not None:
                if data['magazine']>magazine_capacity(weapon):
                    raise ValueError('Magazine exceeds this firearm capacity')
                inventory.weapon_magazines[weapon.uid]=data['magazine']
        else:
            weapon_by_uid={item.uid:item for item in weapons}
            for row in data['weapon_magazines']:
                if (not isinstance(row,dict) or set(row)!={'uid','magazine'}
                        or any(type(value) is not int for value in row.values())):
                    raise ValueError('Invalid offline weapon magazine entry')
                weapon=weapon_by_uid.get(row['uid'])
                if (weapon is None or not 0<=row['magazine']<=magazine_capacity(weapon)
                        or row['uid'] in inventory.weapon_magazines):
                    raise ValueError('Invalid or duplicate offline weapon magazine entry')
                inventory.weapon_magazines[row['uid']]=row['magazine']
            active=inventory.items.get((1,data['selected_slot']))
            expected=(inventory.weapon_magazines.get(active.uid,0)
                      if active is not None and is_weapon(active) else 0)
            if data['magazine']!=expected:
                raise ValueError('Saved magazine does not match the selected weapon')
        return inventory
