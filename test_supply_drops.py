import math
from pathlib import Path
import struct
import unittest

from offline_armour import absorb_bullet
from offline_bot_parcels import WorldParcels
from offline_bullet_cover import BulletCover
from offline_supply_drops import SupplyDrops
from offline_zone_schedule import ZonePlan,ZoneSchedule
from offline_weapons import WEAPONS,is_weapon
from test_control_panel import ready_game
from test_offline_motion import plane_body


class Terrain:
    def height_at(self,x,y):
        return 9500 if 30000<=x<=380000 and 30000<=y<=380000 else 6300


def scenario(terrain=None):
    game=ready_game(empty_start=True,vitals_enabled=True)
    game.player_position=(204800,204800,9501)
    plan=ZonePlan.read(Path(__file__).with_name('examples')/'thai-match-circle-plan.json')
    zones=ZoneSchedule(game,terrain if terrain is not None else Terrain(),plan)
    parcels=WorldParcels(game)
    return game,zones,parcels,SupplyDrops(game,zones,parcels,plane_body(),seed=13)


class SupplyTests(unittest.TestCase):
    def test_airdrop_weapon_pool_and_calibre_specific_reserves(self):
        _, _, _, drops = scenario()
        seen = set()
        for _ in range(32):
            gun, ammo, *extras = drops.loot()
            template = gun[0]
            self.assertIn(template, (10101, 10105, 10207))
            self.assertEqual(ammo, (WEAPONS[template].ammunition, 3,
                                   {10101: 15, 10105: 10, 10207: 60}[template], 0))
            if template == 10105:
                self.assertIn((40302, 4, 1, 0), extras)
            seen.add(template)
        self.assertEqual(seen, {10101, 10105, 10207})

    def test_airdrop_armour_lists_full_condition_and_replaces_broken_equipment(self):
        game,_,parcels,drops=scenario()
        position=game.player_position
        for cargo_uid in (1001,1002):
            entity=parcels.add_airdrop(cargo_uid,position,drops.loot())
            (message,body),=parcels.handle(0x656f,struct.pack('>Q',cargo_uid))
            self.assertEqual(message,0x3b61)
            self.assertEqual(struct.unpack_from('>2I',body),(entity,9))
            rows={}
            offset=8
            while offset<len(body):
                slot,kind,template,count=struct.unpack_from('>4I',body,offset)
                offset+=16
                condition=None
                if kind in (1,2):
                    condition,=struct.unpack_from('>I',body,offset)
                    offset+=4
                rows[template]=(slot,kind,count,condition)
            self.assertEqual(offset,len(body))
            self.assertEqual(rows[70003][1:],(3,2,None))
            for template,equip_slot,full in ((200103,10,2300),(201003,12,2500)):
                slot,kind,count,condition=rows[template]
                self.assertEqual((kind,count,condition),(1,1,full))
                request=struct.pack('>IIQBHB3iB',entity,slot,game.actor_uid,0,0,1,*position,0)
                replies=parcels.handle(0x3b63,request)
                self.assertEqual(replies[0][0],0x3e82)
                self.assertEqual(struct.unpack_from('>I',replies[0][1],34)[0],full)
                self.assertEqual(game.inventory.items[1,equip_slot].current_durability,full)
                if cargo_uid==1002:
                    message,body=replies[1]
                    self.assertEqual(message,0x821)
                    self.assertEqual(struct.unpack_from('>I',body,len(body)-13)[0],0)
            if cargo_uid==1001:
                for region in ('head','torso'):
                    self.assertEqual(absorb_bullet(game.inventory,900,region).after,0)
        self.assertEqual({(stack.item.template,stack.item.durability) for stack in game.ground_loot.stacks.values()
                          if stack.item.current_durability is not None},
                         {(200103,0),(201003,0)})

    def test_timed_flyby_cargo_landing_pickup_and_expiration(self):
        game,zones,parcels,drops=scenario()
        self.assertEqual(drops.tick(500),[])
        zones.started=100
        self.assertEqual(drops.tick(219.99),[])
        started=drops.tick(220)
        self.assertEqual([mid for mid,_ in started],[0x4a6,0x654b,0x6564])
        flight=drops.flight
        cover=BulletCover(game,supplies=drops)
        x,y,z=flight.landing
        ray=((x-300,y,z+80),(x+300,y,z+80))
        circle=zones.plan.stages[0].target
        self.assertLess(math.dist((circle.x,circle.y),flight.landing[:2]),circle.radius)
        self.assertEqual(struct.unpack('>3iB3iB',started[0][1]),(*flight.landing[:2],flight.start[2],0,0,0,0,0))
        self.assertEqual(drops.status(221),('incoming',*flight.landing[:2],18))
        self.assertEqual([mid for mid,_ in drops.tick(225)],[0x6563])
        cargo=drops.tick(226)
        self.assertEqual([mid for mid,_ in cargo],[0x654b,0x6563])
        cargo_body=cargo[0][1]
        self.assertEqual(struct.unpack_from('>I',cargo_body,12+struct.unpack_from('>I',cargo_body,8)[0])[0],501)
        self.assertEqual(struct.unpack_from('>Q',cargo_body)[0],flight.airborne_cargo)
        self.assertFalse(parcels.parcels)
        self.assertTrue(cover.clear(*ray))
        self.assertEqual([mid for mid,_ in drops.tick(232)],[0x654c])
        landed=drops.tick(239)
        self.assertFalse(cover.clear(*ray))
        self.assertEqual([mid for mid,_ in landed],[0x654c,0x654b,0x6571,0x6546])
        self.assertEqual(landed[0][1],struct.pack('>Q',flight.airborne_cargo))
        cargo_uid=flight.landed_cargo
        self.assertNotEqual(cargo_uid,flight.airborne_cargo)
        self.assertEqual(struct.unpack_from('>Q',landed[1][1])[0],cargo_uid)
        self.assertEqual(landed[2][1],struct.pack('>QI',cargo_uid,next(iter(parcels.parcels))))
        self.assertEqual(struct.unpack('>Q6I',landed[3][1]),(cargo_uid,0,0,1,5,20000,0))
        self.assertEqual(drops.tick(240),[])
        offset=12+struct.unpack_from('>I',landed[1][1],8)[0]
        self.assertEqual(struct.unpack_from('>III3i',landed[1][1],offset),(501,1,100,*flight.landing))
        entity=next(iter(parcels.parcels))
        position,items=parcels.parcels[entity]
        self.assertEqual(drops.status(239),('landed',*position[:2],0))
        templates={stack.item.template for stack in items.values()}
        weapon=next(stack.item for stack in items.values() if is_weapon(stack.item))
        self.assertIn(WEAPONS[weapon.template].ammunition,templates)
        self.assertTrue({200103,201003,200903,70003,50001,50002}<=templates)
        search=struct.pack('>Q',cargo_uid)
        self.assertEqual(parcels.handle(0x656f,search),[])
        # A live Thai client searched 122 metres from the original landing
        # transform. Replay that offset and use the same cargo ID for pickup.
        game.player_position=(position[0]+10956,position[1]+5340,position[2]-1626)
        self.assertIsNone(parcels.handle(0x656f,struct.pack('>Q',flight.airborne_cargo)))
        (contents_id,contents),=parcels.handle(0x656f,search)
        self.assertEqual(contents_id,0x3b61)
        self.assertEqual(struct.unpack_from('>5I',contents,8),(1,weapon.kind,weapon.template,1,0))
        position,items=parcels.parcels[entity]
        self.assertEqual(position,game.player_position)
        self.assertTrue(all(stack.position==position for stack in items.values()))
        self.assertEqual(drops.tick(241),[])
        self.assertTrue(cover.clear(*ray))
        x,y,z=position
        self.assertFalse(cover.clear((x-300,y,z+80),(x+300,y,z+80)))
        request=struct.pack('>IIQBHB3iB',entity,1,game.actor_uid,0,0,1,*position,0)
        self.assertEqual([mid for mid,_ in parcels.handle(0x3b63,request)],[0x3e82,0x3b64,0x3b61])
        self.assertEqual(game.inventory.items[1,1],weapon)
        self.assertEqual(game.weapon_magazine((1,1)),WEAPONS[weapon.template].capacity)
        self.assertEqual(parcels.handle(0x3b63,request),[parcels.contents(entity)])
        self.assertEqual([mid for mid,_ in drops.tick(520)],[0x4a6,0x654b,0x6564])
        self.assertEqual([mid for mid,_ in drops.tick(526)],[0x654b,0x6563])
        self.assertEqual(drops.tick(538.99),[(0x654c,struct.pack('>Q',drops.flight.aircraft))])
        self.assertEqual([mid for mid,_ in drops.tick(539)],[0x654c,0x654c,0x654b,0x6571,0x6546])
        self.assertNotIn(entity,parcels.parcels)
        self.assertTrue(cover.clear(*ray))

    def test_waits_for_dry_ground_and_does_not_spawn_after_death(self):
        water=Terrain()
        water.height_at=lambda x,y:4000
        game,zones,parcels,drops=scenario(water)
        zones.started=100
        self.assertEqual(drops.tick(220),[])
        self.assertEqual(drops.next_attempt,225)
        self.assertEqual(drops.index,0)
        water.height_at=Terrain().height_at
        self.assertEqual(drops.tick(224),[])
        game.vitals.damage(1000)
        self.assertEqual(drops.tick(230),[])
        self.assertFalse(parcels.parcels)


if __name__=='__main__':
    unittest.main()
