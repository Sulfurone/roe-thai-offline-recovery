"""Session-owned bot equipment using the normal Thai inventory operations."""
from dataclasses import replace
import struct

from offline_attachments import compatible
from offline_inventory import Item, OfflineInventory
from offline_items import SPAWNABLE_EXTRA_ITEMS
from offline_weapons import AMMUNITION, WEAPONS, is_weapon


class BotInventory:
    def __init__(self, game, loadout):
        self.game = game
        self.inventory = OfflineInventory(0)
        self.inventory.items.clear()
        for slot, template in enumerate((loadout.primary, loadout.secondary), 1):
            spec = WEAPONS[template]
            item = Item(spec.kind, template, game.inventory.next_uid, 1)
            game.inventory.next_uid += 1
            self.inventory.items[1, slot] = item
            self.inventory.weapon_magazines[item.uid] = spec.capacity
        for slot, (template, count) in enumerate(loadout.supplies):
            spec = SPAWNABLE_EXTRA_ITEMS.get(template)
            kind = 3 if template in AMMUNITION else spec.kind
            key = (1, spec.slot) if spec and kind == 20 else (2, slot)
            self.inventory.items[key] = Item(kind, template, game.inventory.next_uid, count)
            game.inventory.next_uid += 1
        self.inventory.next_uid = game.inventory.next_uid

    def weapon(self, brain):
        return next(item for item in self.inventory.items.values() if item.uid == brain.weapon_uid)

    def sync(self, brain):
        self.inventory.weapon_magazines[brain.weapon_uid] = brain.magazine

    def select(self, brain, distance):
        """Prefer long guns at range and a loaded backup when ammunition runs out."""
        self.sync(brain)
        current = self.weapon(brain)
        weapons = [item for item in self.inventory.items.values() if is_weapon(item)]
        desired = next((item for item in weapons if item.template // 100 == 101), current) if distance >= 4500 else current
        if distance <= 2500 and current.template // 100 == 101:
            desired = next((item for item in weapons if item.template // 100 in (102, 103)), current)
        if not brain.magazine and not brain.reserve:
            desired = next((item for item in weapons if item.uid != current.uid
                            and self.inventory.weapon_magazines.get(item.uid, 0)), current)
        if desired.uid == current.uid:
            return False
        # Put the active reserve back into its calibre before taking the new one.
        if brain.reserve:
            self.inventory.next_uid=max(self.inventory.next_uid,self.game.inventory.next_uid)
            ammo = Item(3, WEAPONS[current.template].ammunition, self.inventory.next_uid, brain.reserve)
            if self.inventory.collect_ammunition(ammo) is None:
                return False
            self.inventory.next_uid += 1
            self.game.inventory.next_uid=max(self.game.inventory.next_uid,self.inventory.next_uid)
        ammunition = WEAPONS[desired.template].ammunition
        brain.reserve = self.inventory.reserve_for(ammunition)
        self.inventory.consume(brain.reserve, ammunition)
        brain.weapon_uid, brain.weapon = desired.uid, desired.template
        brain.magazine = self.inventory.weapon_magazines[desired.uid]
        brain.reload_at = 0
        brain.target = None
        brain.phase = 'search'
        return True

    def pickup_target(self, brain, item):
        """Return the normal pickup destination only for useful equipment."""
        inventory = self.inventory
        if is_weapon(item):
            category = item.template // 100
            current = next((value for key, value in inventory.items.items()
                            if key[0] == 1 and is_weapon(value) and value.template // 100 == category), None)
            if current is not None:
                return None
            # Replace a shotgun with an automatic rifle or a scoped long gun.
            key = next((key for key, value in inventory.items.items()
                        if is_weapon(value) and value.uid != brain.weapon_uid
                        and value.template // 100 == 104), None)
            return (key[1], 0, 0) if key and category in (101, 102) else None
        if item.kind == 3:
            calibres = {WEAPONS[value.template].ammunition for value in inventory.items.values() if is_weapon(value)}
            count = inventory.reserve_for(item.template)
            if item.template == WEAPONS[brain.weapon].ammunition:
                count += brain.reserve
            return (0, 0, 1) if item.template in calibres and count < 240 else None
        spec = SPAWNABLE_EXTRA_ITEMS.get(item.template)
        if spec is None:
            return None
        if spec.kind == 20:
            old = inventory.items.get((1, spec.slot))
            old_spec = SPAWNABLE_EXTRA_ITEMS.get(old.template) if old else None
            quality = spec.extra_weight + spec.defense + spec.head_defense
            old_quality = old_spec.extra_weight + old_spec.defense + old_spec.head_defense if old_spec else -1
            if spec.durability:
                quality *= (spec.durability if item.durability is None else item.durability) / spec.durability
            if old_spec and old_spec.durability:
                old_quality *= (old_spec.durability if old.durability is None else old.durability) / old_spec.durability
            if quality > old_quality:
                return (0, 0, 1)
            return None
        if spec.kind == 4:
            for value in inventory.items.values():
                if is_weapon(value) and compatible(value, item, spec.part_index) and spec.part_index not in dict(value.parts):
                    return (spec.part_index, value.uid, 0)
            return None
        if spec.kind == 7 and sum(value.count for value in inventory.items.values() if value.kind == 7) < 8:
            return (0, 0, 1)
        return None

    def pickup(self, game, brain, stack, position):
        target = self.pickup_target(brain, stack.item)
        if target is None:
            return []
        destination, owner, automatic = target
        world = game.ground_loot
        self.sync(brain)
        previous_items = dict(self.inventory.items)
        previous_magazines = dict(self.inventory.weapon_magazines)
        previous_stacks = dict(world.stacks)
        previous_entity, previous_uid = world.next_entity, self.inventory.next_uid
        previous_game_uid = game.inventory.next_uid
        self.inventory.next_uid=max(self.inventory.next_uid,previous_game_uid)
        container = 3 if owner else 0 if automatic else 1
        request = struct.pack('>IIQBHB3iB', stack.entity, 0, owner, container,
                              destination, automatic, *map(round, position), 0)
        replies = world.pickup(request, self.inventory, brain.uid, position, True,
                               remember=False, selected_slot=destination)
        if stack.entity in world.stacks:
            return []
        try:
            game.inventory.next_uid = max(game.inventory.next_uid, self.inventory.next_uid)
            game.save_state()
        except (OSError, ValueError):
            self.inventory.items = previous_items
            self.inventory.weapon_magazines = previous_magazines
            self.inventory.next_uid = previous_uid
            world.stacks = previous_stacks
            world.next_entity = previous_entity
            game.inventory.next_uid = previous_game_uid
            raise
        # A ground replacement may have changed the actively held firearm.
        if brain.weapon_uid not in self.inventory.weapon_magazines:
            selected = self.inventory.items[1, destination]
            brain.weapon_uid, brain.weapon = selected.uid, selected.template
            brain.magazine = self.inventory.weapon_magazines[selected.uid]
            brain.reload_at = 0
            brain.target = None
        return [reply for reply in replies if reply[0] in (0x821, 0x82b)]

    def drop_items(self, brain, next_uid):
        self.sync(brain)
        weapons = sorted((item for item in self.inventory.items.values() if is_weapon(item)),
                         key=lambda item: item.uid != brain.weapon_uid)
        items = [(item, self.inventory.weapon_magazines[item.uid]) for item in weapons]
        items.extend((item, 0) for item in self.inventory.items.values() if not is_weapon(item))
        if brain.reserve:
            ammunition=WEAPONS[brain.weapon].ammunition
            matching=next((index for index,(item,_) in enumerate(items) if item.kind==3
                           and item.template==ammunition and item.count+brain.reserve<=999),None)
            if matching is None:
                items.append((Item(3,ammunition,next_uid,brain.reserve),0))
            else:
                item,_=items[matching]
                items[matching]=(replace(item,count=item.count+brain.reserve),0)
        return items
