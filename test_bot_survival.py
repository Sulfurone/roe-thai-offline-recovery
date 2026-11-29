"""Bot world interactions conserve items, ammunition and interrupted healing."""
from dataclasses import replace
import math
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from offline_bot_navigation import local_route
from offline_bot_ai import Brain
from offline_bot_inventory import BotInventory
from offline_bot_parcels import BotParcels
from offline_collision import Instance,Model,primitive
from offline_dynamic_doors import Door,DynamicDoors
from offline_inventory import Item,item_uids
from offline_ground_loot import OfflineGroundLoot
from offline_visibility import StaticVisibility
from offline_weapons import WEAPONS,magazine_capacity
from test_bot_ai import setup,Flat


def ready():
    game,bots,ai,uid=setup()
    bots.vitals[uid].current=1000
    ai.brain_for(uid,100)
    game.ground_loot=OfflineGroundLoot()
    game.ground_loot.announced=True
    game.ground_loot.stacks.clear()
    ai.previous_tick=100
    return game,bots,ai,uid


def ground(game,template,kind,position,count=1,magazine=0):
    item=Item(kind,template,game.inventory.next_uid,count)
    game.inventory.next_uid+=1
    return game.ground_loot.add(item,tuple(round(v) for v in position),magazine)


class BotSurvivalTests(unittest.TestCase):
    def test_bot_picks_real_ground_ammo_and_player_cannot_collect_it_again(self):
        game,bots,ai,uid=ready()
        brain=ai.brains[uid]
        point=bots.actors[uid]['position']
        ammo=WEAPONS[brain.weapon].ammunition
        stack=ground(game,ammo,3,point,33)
        before=brain.kit.inventory.reserve_for(ammo)
        with patch.object(ai.visibility,'sight_clear',return_value=False):
            replies=ai.tick(100)
        self.assertNotIn(stack.entity,game.ground_loot.stacks)
        self.assertEqual(brain.kit.inventory.reserve_for(ammo),before+33)
        self.assertIn((0x82b,struct.pack('>Q',stack.entity)),replies)
        self.assertFalse({0x3e82,0x3b64}.intersection(message for message,_ in replies))
        self.assertEqual(ai.loot_nearby(brain,100,.1),None)
        request=struct.pack('>IIQBHB3iB',stack.entity,0,0,0,0,1,*point,0)
        player_items=dict(game.inventory.items)
        game.ground_loot.pickup(request,game.inventory,game.actor_uid,point,True)
        self.assertEqual(game.inventory.items,player_items)

    def test_failed_world_save_restores_ground_inventory_and_allocators(self):
        game,bots,ai,uid=ready()
        brain=ai.brains[uid]
        point=bots.actors[uid]['position']
        stack=ground(game,40305,4,point)
        inventory=brain.kit.inventory
        previous=(dict(inventory.items),dict(inventory.weapon_magazines),inventory.next_uid,
                  dict(game.ground_loot.stacks),game.ground_loot.next_entity,game.inventory.next_uid)
        with patch.object(game,'save_state',side_effect=OSError('test disk full')):
            with self.assertRaises(OSError):brain.kit.pickup(game,brain,stack,point)
        self.assertEqual((inventory.items,inventory.weapon_magazines,inventory.next_uid,
                          game.ground_loot.stacks,game.ground_loot.next_entity,game.inventory.next_uid),previous)

    def test_two_bots_competing_for_the_same_stack_only_remove_it_once(self):
        game,bots,ai,uid=ready()
        brain=ai.brains[uid]
        stack=ground(game,40305,4,bots.actors[uid]['position'])
        second_brain=Brain(uid+1,100,0)
        second_brain.kit=BotInventory(game,ai.loadouts[uid])
        second_brain.weapon_uid=second_brain.kit.inventory.items[1,1].uid
        first=brain.kit.pickup(game,brain,stack,stack.position)
        second=second_brain.kit.pickup(game,second_brain,stack,stack.position)
        self.assertEqual(sum(mid==0x82b for mid,_ in first+second),1)
        self.assertEqual(sum(stack.item.uid in item_uids(item) for item in brain.kit.inventory.items.values()),1)
        self.assertFalse(any(stack.item.uid in item_uids(item) for item in second_brain.kit.inventory.items.values()))

    def test_attachment_is_installed_announced_and_dropped_with_its_original_identity(self):
        game,bots,ai,uid=ready()
        brain=ai.brains[uid]
        stack=ground(game,40403,4,bots.actors[uid]['position'])
        self.assertTrue(brain.kit.pickup(game,brain,stack,stack.position))
        gun=brain.kit.weapon(brain)
        self.assertEqual(dict(gun.parts)[3],stack.item)
        self.assertEqual(magazine_capacity(gun),40)
        brain.magazine=35
        message,body=ai.equipment(uid)
        self.assertEqual(message,0x547)
        self.assertEqual(struct.unpack_from('>I',body,29)[0],2)
        self.assertEqual(struct.unpack_from('>III',body,33),(3,40403,0))
        parcels=BotParcels(game,bots,ai)
        parcels.drop(uid)
        owned=[s for _,items in parcels.parcels.values() for s in items.values()]
        dropped=next(s for s in owned if s.item.uid==gun.uid)
        self.assertEqual((dict(dropped.item.parts)[3].uid,dropped.magazine),(stack.item.uid,35))
        self.assertEqual(parcels.drop(uid),[])

    def test_healing_waits_consumes_one_item_and_cannot_resurrect(self):
        game,bots,ai,uid=ready()
        brain=ai.brains[uid]
        inventory=brain.kit.inventory
        inventory.items={key:item for key,item in inventory.items.items() if item.kind!=7}
        medicine=Item(7,70001,game.inventory.next_uid,2)
        game.inventory.next_uid+=1
        inventory.items[2,120]=medicine
        bots.vitals[uid].damage(500)
        ai.brain_for(uid,101)
        self.assertIsNone(ai.recover(brain,False,None,105,.1))
        ai.recover(brain,False,None,106,.1)
        self.assertEqual(brain.heal_at,109)
        ai.recover(brain,False,None,108,.1)
        self.assertEqual((bots.vitals[uid].current,inventory.items[2,120].count),(500,2))
        result=ai.recover(brain,False,None,109,.1)
        self.assertIn(bots.vitals[uid].packet(uid),result)
        self.assertEqual((bots.vitals[uid].current,inventory.items[2,120].count),(600,1))
        bots.vitals[uid].current=0
        brain.heal_at=110
        self.assertIsNone(ai.recover(brain,False,None,110,.1))
        self.assertEqual(bots.vitals[uid].current,0)

    def test_damage_zone_and_mode_changes_interrupt_healing_without_spending_medicine(self):
        for interrupted in ('damage','zone','mode'):
            with self.subTest(interrupted=interrupted):
                game,bots,ai,uid=ready()
                brain=ai.brains[uid]
                brain.heal_at=105
                medicines=[item for item in brain.kit.inventory.items.values() if item.kind==7]
                if interrupted=='damage':
                    bots.vitals[uid].damage(10)
                    ai.brain_for(uid,101)
                elif interrupted=='mode':
                    ai.set_mode('patrol')
                else:
                    x,y,z=bots.actors[uid]['position']
                    bots.zones=SimpleNamespace(migration_target=lambda *_:SimpleNamespace(x=x+2000,y=y,radius=1000))
                    ai.tick(101)
                self.assertEqual(brain.heal_at,0)
                self.assertEqual([item for item in brain.kit.inventory.items.values() if item.kind==7],medicines)

    def test_weapon_switches_preserve_per_gun_magazines_and_total_calibre_rounds(self):
        game,bots,ai,uid=ready()
        brain=ai.brains[uid]
        inventory=brain.kit.inventory
        secondary=inventory.items[1,2]
        inventory.items[1,2]=replace(secondary,template=10101)
        inventory.weapon_magazines[secondary.uid]=5
        ammo=WEAPONS[brain.weapon].ammunition
        before=brain.reserve+inventory.reserve_for(ammo)+brain.magazine+5
        brain.magazine-=3
        self.assertTrue(brain.kit.select(brain,5000))
        self.assertEqual((brain.weapon,brain.magazine),(10101,5))
        self.assertTrue(brain.kit.select(brain,1000))
        self.assertEqual((brain.weapon,brain.magazine),(10201,27))
        self.assertEqual(brain.reserve+inventory.reserve_for(ammo)+brain.magazine+5,before-3)

    def test_ammunition_and_health_survive_interest_reentry(self):
        game,bots,ai,uid=ready()
        brain=ai.brains[uid]
        brain.magazine=7
        brain.reserve=12
        bots.streamed=True
        bots.active.add(uid)
        bots.actors[uid]['activation']=4
        ai.tick(100)
        self.assertIs(ai.brains[uid].kit,brain.kit)
        self.assertEqual((brain.magazine,brain.reserve),(7,12))

    def test_bot_with_empty_guns_can_collect_ammo_and_reload_it_on_the_next_tick(self):
        game,bots,ai,uid=ready()
        brain=ai.brains[uid]
        inventory=brain.kit.inventory
        inventory.items={key:item for key,item in inventory.items.items() if item.kind!=3}
        inventory.weapon_magazines={gun:0 for gun in inventory.weapon_magazines}
        brain.magazine=brain.reserve=0
        ammunition=WEAPONS[brain.weapon].ammunition
        stack=ground(game,ammunition,3,bots.actors[uid]['position'],21)
        ai.tick(100)
        self.assertNotIn(stack.entity,game.ground_loot.stacks)
        ai.tick(100.1)
        self.assertEqual((brain.phase,brain.reserve),('reload',21))

    def test_switch_allocations_are_reserved_before_the_next_player_pickup(self):
        game,bots,ai,uid=ready()
        brain=ai.brains[uid]
        inventory=brain.kit.inventory
        secondary=inventory.items[1,2]
        inventory.items[1,2]=replace(secondary,template=10102)
        inventory.items={key:item for key,item in inventory.items.items() if item.kind!=3}
        brain.reserve=20
        game.inventory.next_uid+=50
        self.assertTrue(brain.kit.select(brain,5000))
        owned=[item for item in inventory.items.values() if item.kind==3]
        self.assertEqual(len(owned),1)
        self.assertLess(owned[0].uid,game.inventory.next_uid)
        stack=ground(game,70001,7,bots.actors[uid]['position'])
        self.assertNotEqual(stack.item.uid,owned[0].uid)

    def test_loot_behind_cover_and_on_a_different_floor_cannot_be_picked_up(self):
        for upper_floor in (False,True):
            game,bots,ai,uid=ready()
            brain=ai.brains[uid]
            x,y,z=bots.actors[uid]['position']
            stack=ground(game,40305,4,(x+50,y,z+300 if upper_floor else z))
            with patch.object(ai.visibility,'clear',return_value=False):
                ai.loot_nearby(brain,100,.1)
            self.assertIn(stack.entity,game.ground_loot.stacks)

    def test_unreachable_loot_is_skipped_so_the_bot_can_search_another_stack(self):
        game,bots,ai,uid=ready()
        brain=ai.brains[uid]
        point=bots.actors[uid]['position']
        first=ground(game,40305,4,point)
        second=ground(game,40403,4,(point[0]+50,*point[1:]))
        with patch.object(ai.visibility,'clear',return_value=False):
            ai.loot_nearby(brain,100,.1)
        self.assertIn(first.entity,brain.loot_avoid)
        ai.loot_nearby(brain,101,.1)
        self.assertIn(first.entity,game.ground_loot.stacks)
        self.assertNotIn(second.entity,game.ground_loot.stacks)

    def test_cover_movement_continues_between_cover_searches(self):
        game,bots,ai,uid=ready()
        brain=ai.brains[uid]
        point=bots.actors[uid]['position']
        bots.vitals[uid].damage(500)
        ai.brain_for(uid,101)
        brain.cover=(point[0]+500,point[1],point[2])
        brain.cover_at=110
        ai.previous_tick=101
        with patch.object(ai.visibility,'sight_clear',return_value=False):
            ai.recover(brain,True,game.player_position,101,.1)
        self.assertGreater(bots.actors[uid]['position'][0],point[0])
        self.assertEqual(brain.phase,'seek_cover')

    def test_open_door_uses_the_same_state_and_never_passes_through_a_wall(self):
        for wall in (False,True):
            game,bots,ai,uid=ready()
            bots.actors[uid]['position']=(50,-200,6505)
            door=Door(67,Instance('door',(0,0,6500),(0,0,0),1),(0,-math.pi/2,math.pi/2),0)
            model=Model([primitive('box',(50,0,100),extents=(50,3,100))])
            geometry=DynamicDoors([door],SimpleNamespace(get=lambda _:model))
            game.doors.catalogue={67:door}
            geometry.states=game.doors.states
            ai.visibility=StaticVisibility(Flat(),[(50,-150,6600,30)] if wall else [])
            ai.visibility.doors=geometry
            replies=ai.open_door(uid,(50,200,6505))
            self.assertEqual(bool(replies),not wall)
            if not wall:
                self.assertEqual(replies[0][0],0x6f55)
                self.assertFalse(geometry.blocks((50,-30,6600),(50,30,6600)))

    def test_bounded_route_walks_around_an_obstacle_and_checks_every_segment(self):
        visibility=StaticVisibility(Flat(),[(400,0,6600,120)])
        start=(0,0,6505)
        goal=(1000,0,6505)
        # Verify the complete route independently of the production time budget.
        with patch('offline_bot_navigation.time.perf_counter',return_value=0):
            route=local_route(visibility,start,goal)
        self.assertTrue(route)
        self.assertEqual(route[-1],goal)
        self.assertTrue(any(point[1] for point in route))
        for point in route:
            self.assertEqual(visibility.walk(start,point),point)
            start=point


if __name__=='__main__':
    unittest.main()
