"""Thai remote actor weapon and firing messages, original-codec checked."""
import math
import struct
from offline_weapons import WEAPONS,magazine_capacity
from offline_inventory import Item,supported
from offline_lobby import CLOTHES

# The Thai client names the downed life state Articulo. NotUseItem ends Rescue.
ACTOR_ALIVE = 0x0c
ACTOR_RESCUE = 0x17
ACTOR_END_RESCUE = 0x1b
ACTOR_DOWNED = 0x1d


def uid(value):
    if type(value) is not int or not 0<value<2**64:raise ValueError('Invalid peer/item UID')


def peer_equipment(actor,weapon,template=10201,slot=1,magazine=30,*,clothing=(),parts=()):
    uid(actor);uid(weapon)
    spec=WEAPONS.get(template)
    item=Item(spec.kind,template,weapon,1,parts) if spec else None
    if (spec is None or slot not in spec.slots or type(magazine) is not int
            or not supported(item) or not 0<=magazine<=magazine_capacity(item)):
        raise ValueError('Invalid remote loadout')
    # 547 is a compact remote-equipment record, not the own 5FB inventory.
    # Its order is template, item UID, slot, flag, bounded attachment rows,
    # seven attribute DWORDs and two opaque DWORDs. Row 7 carries loaded ammo.
    attributes=(30000 if 10401<=template<=10403 else 100000,0,0,0,20,magazine_capacity(item),0)
    row=struct.pack('>IQIBI',template,weapon,slot,0,1+len(parts))
    row+=b''.join(struct.pack('>III',index,part.template,0) for index,part in sorted(parts))
    row+=struct.pack('>III',7,spec.ammunition,magazine)
    row+=struct.pack('>9I',*attributes,0,0)
    slots=set()
    for garment_slot,garment,item_uid in clothing:
        uid(item_uid)
        if garment_slot in slots or garment not in CLOTHES.get(garment_slot,()):
            raise ValueError('Invalid remote garment')
        slots.add(garment_slot)
        row+=struct.pack('>IQIBI9I',garment,item_uid,garment_slot,0,0,*([0]*9))
    return 0x547,struct.pack('>QI',actor,1+len(slots))+row+struct.pack('>IB',slot,0)


def peer_fire(actor,origin,target,stop=False):
    uid(actor)
    if (len(origin)!=3 or len(target)!=3 or type(stop) is not bool
            or any(not math.isfinite(v) or abs(v)>=2000000 for v in (*origin,*target))
            or math.dist(origin,target)<1):raise ValueError('Invalid peer shot')
    # 11D4: UID, origin XYZ floats, target XYZ floats, stop byte. The C2S
    # 11D3 extra DWORD is absent from this S2C counterpart.
    return 0x11d4,struct.pack('>Q6fB',actor,*origin,*target,int(stop))


def peer_facing(actor,heading,vertical):
    """Thai simple turn broadcast. Elevation is the unit vector's Z component."""
    uid(actor)
    if not -math.pi<=heading<=math.pi or not -1<=vertical<=1:
        raise ValueError('Invalid peer facing')
    return 0x30,struct.pack('>QHH',actor,round((heading/math.pi+1)*65535/2),round((vertical+1)*65535/2))


def peer_glider_open(actor):
    """Native one-shot open action emitted on entry to the glider state."""
    uid(actor)
    payload = struct.pack('<IQI', 7, actor, 0)
    return 0x11ec, struct.pack('>I', len(payload)) + payload


def actor_status(actor, status):
    """0x2B applies a native E_EU_ST value to a player actor."""
    uid(actor)
    return 0x2b, struct.pack('>QI', actor, status)
