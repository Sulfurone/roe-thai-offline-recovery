"""Local bullet armour rule using original Thai defense/durability facts.

Interpreting nDEF/nDEFHead as percentages and deriving wear from incoming
bullet damage are explicit local rules, not recovered original server formulas.
Hit regions are supplied by the local geometric body approximation, not by
guessing the opaque native character-hit part enum.
"""
from dataclasses import dataclass,replace
from offline_items import EXTRA_ITEMS


DURABILITY_PER_DAMAGE=3


@dataclass(frozen=True)
class ArmourHit:
    damage:int
    absorbed:int=0
    slot:int|None=None
    uid:int|None=None
    before:int|None=None
    after:int|None=None


def absorb_bullet(inventory,amount,region):
    if type(amount) is not int or not 0<=amount<=100000 or region not in ('head','torso','limb'):
        raise ValueError('Invalid local armour hit')
    plain=ArmourHit(amount)
    if inventory is None or not amount or region=='limb':return plain
    slot=10 if region=='head' else 12
    item=inventory.items.get((1,slot))
    spec=EXTRA_ITEMS.get(item.template) if item is not None else None
    if item is None or spec is None or spec.slot!=slot:return plain
    before=item.current_durability
    if type(before) is not int or not 0<before<=spec.durability:return plain
    rating=spec.head_defense if region=='head' else spec.defense
    # The shot that breaks the armour gets only the protection its remaining
    # durability can support. Ordinary hits still use the full defence rating.
    wear=min(before,amount*DURABILITY_PER_DAMAGE)
    absorbed=wear*rating//(100*DURABILITY_PER_DAMAGE)
    after=before-wear
    inventory.items[1,slot]=replace(item,durability=after)
    return ArmourHit(amount-absorbed,absorbed,slot,item.uid,before,after)


def local_region(impact,feet):
    """Coarse standing body only; no claim about original bone/pose mapping."""
    height=impact[2]-feet[2]
    return 'head' if height>=145 else 'torso' if height>=55 else 'limb'
