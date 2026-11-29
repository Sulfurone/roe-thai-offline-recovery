"""Bounded single-player life state and the original Thai 1069 HP delta.

The original Thai medical conditions and full-heal target both use 1000 HP.
Combat damage, item-use timing and death actions are separate work.
"""
from dataclasses import dataclass, field
import struct
import time


@dataclass
class Vitals:
    current: int = 1000
    maximum: int = 1000
    down_hp: int = field(default=0, init=False)
    downed_at: float | None = field(default=None, init=False)
    last_damage_at: float = field(default=-float('inf'), init=False)
    knock_allowed: object = field(default=None, repr=False, compare=False)

    @property
    def alive(self):
        return self.current > 0 or self.down_hp > 0

    @property
    def downed(self):
        return self.down_hp > 0

    def __post_init__(self):
        if (type(self.current) is not int or type(self.maximum) is not int
                or not 1<=self.maximum<=100000 or not 0<=self.current<=self.maximum):
            raise ValueError('Invalid offline life state')

    def damage(self,amount):
        if type(amount) is not int or amount<0:raise ValueError('Invalid damage')
        if not amount or not self.alive:return 0
        self.last_damage_at=time.monotonic()
        if self.downed:
            applied=min(amount,self.down_hp)
            self.down_hp-=applied
            return applied
        applied=min(amount,self.current)
        self.current-=applied
        if not self.current and self.knock_allowed is not None and self.knock_allowed():
            self.down_hp=1000
            self.downed_at=self.last_damage_at
        return applied

    def revive(self):
        if not self.downed:return False
        self.down_hp=0
        self.current=min(300,self.maximum)
        return True

    def heal(self,amount):
        if type(amount) is not int or amount<0:raise ValueError('Invalid healing')
        # Reanimation is a separate state transition, not healing from zero.
        applied=min(amount,self.maximum-self.current) if self.current else 0
        self.current+=applied
        return applied

    def packet(self,uid):
        if type(uid) is not int or not 0<uid<2**64:raise ValueError('Invalid life owner')
        # D775D0/D77690: UID, flag, byte count, indexed (byte, DWORD, DWORD)
        # rows. Native 127B080 index 0 reads BOTH current and maximum HP.
        health=struct.pack('>BII',0,self.current,self.maximum)
        if self.downed_at is None:
            return 0x1069,struct.pack('>QBB',uid,0,1)+health
        # Native 127B138 writes index 13 to dying HP (+94/+98). Populate
        # it before zero health so the native consumer sees a recoverable actor.
        dying=struct.pack('>BII',13,self.down_hp,1000)
        rows=dying+health if self.downed else health+dying
        return 0x1069,struct.pack('>QBB',uid,0,2)+rows
