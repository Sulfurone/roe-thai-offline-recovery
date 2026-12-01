"""Local bullet occlusion for moving land vehicles and landed supply crates."""
from dataclasses import dataclass
import math

from offline_collision import bounds_entry, rotate, sub


IDENTITY_ROTATION = (0.,0.,0.,1.)
# Conservative local hulls in centimetres, with +Y forward. The lower
# body and roof are solid while the window-height gap remains exposed.
VEHICLE_HULLS = {
    101: (94,185,26,126,(88,121,180,197)),
    102: (94,189,24,118,(83,105,159,177)),
    103: (82,178,20,99,(68,87,131,146)),
    104: (82,178,20,99,(68,87,131,146)),
    105: (96,220,28,118,(82,94,171,188)),
    106: (75,139,26,94,(76,115,177,194)),
    107: (86,185,22,104,(73,91,138,155)),
    108: (36,100,24,80,None),
}
SUPPLY_BOX = (((-87,-87,-16),(87,87,138)),)


def vehicle_boxes(width,length,bottom,top,roof):
    boxes=[((-width,-length,bottom),(width,length,top))]
    if roof is not None:
        width,length,bottom,top=roof
        boxes.append(((-width,-length,bottom),(width,length,top)))
    return tuple(boxes)


VEHICLE_BOXES = {config:vehicle_boxes(*hull) for config,hull in VEHICLE_HULLS.items()}


@dataclass(frozen=True)
class CoverBody:
    position: tuple
    rotation: tuple
    boxes: tuple
    permit_muzzle_exit: bool = False

    def blocks(self,start,end):
        # Broad-phase bounds enclose every configured box at any rotation.
        if any(self.position[i]+320<min(start[i],end[i])
               or self.position[i]-320>max(start[i],end[i]) for i in range(3)):
            return False
        rotation=tuple(-value for value in self.rotation[:3])+(self.rotation[3],)
        a=rotate(rotation,sub(start,self.position))
        b=rotate(rotation,sub(end,self.position))
        return any(bounds_entry(a,b,lower,upper) is not None
                   and not (self.permit_muzzle_exit and bounds_entry(a,a,lower,upper) is not None)
                   for lower,upper in self.boxes)


class BulletCover:
    def __init__(self,game,control=None,supplies=None):
        self.game,self.control,self.supplies=game,control,supplies

    def snapshot(self, *, firing_vehicle=None):
        vehicles=list(self.control.vehicles.values()) if self.control is not None else []
        if self.game.vehicle_announced:
            vehicles.append(self.game)
        bodies=[CoverBody(car.vehicle_position,car.vehicle_rotation,VEHICLE_BOXES[car.vehicle_config],
                          permit_muzzle_exit=car.vehicle_uid==firing_vehicle)
                for car in vehicles if car.vehicle_config in VEHICLE_BOXES]
        if self.supplies is not None:
            bodies.extend(CoverBody(drop.position,IDENTITY_ROTATION,SUPPLY_BOX)
                          for drop in self.supplies.landed.values())
        return tuple(bodies)

    def clear(self,start,end):
        return all(not body.blocks(start,end) for body in self.snapshot())


def bullet_path_clear(bodies,origin,impact,drop=0.):
    """Check moving cover along a flight segment ending at the hit point."""
    if not bodies:
        return True
    steps=max(1,math.ceil(math.dist(origin,impact)/2000))
    previous=origin
    for index in range(1,steps+1):
        fraction=index/steps
        x,y,z=(a+(b-a)*fraction for a,b in zip(origin,impact))
        point=(x,y,z+drop*fraction*(1-fraction))
        if any(body.blocks(previous,point) for body in bodies):
            return False
        previous=point
    return True
