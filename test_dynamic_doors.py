import math
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from offline_collision import Instance,Model,primitive
from offline_dynamic_doors import Door,DynamicDoors,read_doors
from offline_doors import DoorState,SceneDamageState
from offline_glass import SceneShotDamage
from offline_visibility import StaticVisibility


class DoorCollisionTests(unittest.TestCase):
    def test_low_barrier_takes_native_impact_or_bullet_and_clears_only_the_broken_part(self):
        actor=0x1000000000100
        origin=(0,0,7000)
        barrier=Door(42,Instance('barrier.xml',origin,(0,0,0),1),(0.,)*3,0,((9,30),)*2)
        model=Model([primitive('box',(0,100*part,70),extents=(2,46,70),part=part) for part in range(2)])
        for vehicle in (False,True):
            with self.subTest(vehicle=vehicle):
                state=SceneDamageState({42:barrier})
                scene=StaticVisibility(SimpleNamespace(height_at=lambda *_:6900),[])
                scene.destructibles=DynamicDoors([barrier],SimpleNamespace(get=lambda _:model))
                scene.destructibles.health=state.health
                scene.destructibles.destroyed=state.destroyed
                broken_ray=((-300,0,7080),(300,0,7080))
                intact_ray=((-300,100,7080),(300,100,7080))
                self.assertFalse(scene.clear(*broken_ray))
                self.assertFalse(scene.clear(*intact_ray))
                if vehicle:
                    context=struct.pack('<QI11fI',actor,0,-2.,0.,7080.,1.,0.,0.,-2.,0.,7080.,7000.,55000.,1)+bytes(12)
                    report=struct.pack('>5I',42,2,7000,0,72)+context
                    self.assertEqual(state.damage(report,actor+1),[])
                    replies=state.damage(report,actor)
                    self.assertEqual(state.damage(report,actor),[])
                else:
                    shots=SceneShotDamage(scene,DoorState(),None,state)
                    hit=shots.trace(*broken_ray,80000,0,600)
                    self.assertEqual(hit[:2],(42,0))
                    replies=shots.apply(SimpleNamespace(scene=hit,weapon=10201,serial=1),actor)
                self.assertEqual([code for code,_ in replies],[0x6f56])
                self.assertEqual(struct.unpack_from('>7I',replies[0][1]),(1,42,0,2,0,30,72))
                self.assertTrue(scene.clear(*broken_ray))
                self.assertFalse(scene.clear(*intact_ray))

    def test_damage_uses_hit_position_and_preserves_open_state_and_other_parts(self):
        door=Door(67,Instance('door.xml',(0,0,7000),(0,0,0),1),(0,-1.68,1.68),0,((9,30),)*4)
        state=DoorState({door.entity:door})
        actor=0x1000000000100
        state.handle(struct.pack('>II',67,2))

        def report(amount, *, x=0, owner=actor, extra=0, entity=67):
            context=struct.pack('<QI3f',owner,1,x,0,7100)+bytes(48)
            return struct.pack('>7I',entity,4,extra,amount,0,0,72)+context

        for bad in (report(8),report(20,x=800),report(20,owner=actor+1),
                    report(20,extra=1),report(20,entity=68),report(20)[:-1]):
            self.assertEqual(state.damage(bad,actor),[])
        for amount,remaining in ((20,10),(30,0),(30,None)):
            hit=report(amount)
            replies=state.damage(hit,actor)
            if remaining is None:
                self.assertEqual(replies,[])
                continue
            self.assertEqual(replies,[(0x6f56,struct.pack('>9I',1,67,2,4,30,remaining,30,30,72)+hit[28:])])
        self.assertEqual(state.handle(struct.pack('>II',67,0)),
                         [(0x6f55,struct.pack('>8I',67,0,4,30,0,30,30,0))])
        self.assertFalse(state.destroyed)

    def test_closed_open_both_sides_and_reclose_follow_same_native_state_dictionary(self):
        model=Model([primitive('box',(50,0,100),extents=(50,3,100))])
        door=Door(67,Instance('own.xml',(0,0,7000),(0,0,0),1),(0,-math.pi/2,math.pi/2),0)
        geometry=DynamicDoors([door],SimpleNamespace(get=lambda path:model))
        state=DoorState();geometry.states=state.states
        across=((50,-30,7100),(50,30,7100))
        self.assertTrue(geometry.blocks(*across))
        for value,y in ((1,-50),(2,50)):
            replies=state.handle(struct.pack('>II',67,value))
            self.assertEqual(replies[0][0],0x6f55)
            self.assertFalse(geometry.blocks(*across))
            self.assertTrue(geometry.blocks((-30,y,7100),(30,y,7100)))
        state.handle(struct.pack('>II',67,0))
        self.assertTrue(geometry.blocks(*across))

    def test_unrelated_or_invalid_requests_do_not_change_the_door_query(self):
        model=Model([primitive('box',extents=(50,3,100))])
        door=Door(67,Instance('own.xml',(0,0,7000),(0,0,0),1),(0,-1.68,1.68),0)
        geometry=DynamicDoors([door],SimpleNamespace(get=lambda path:model))
        state=DoorState();geometry.states=state.states
        state.handle(struct.pack('>II',68,1))
        self.assertEqual(state.handle(struct.pack('>II',67,3)),[])
        self.assertTrue(geometry.blocks((25,-30,7000),(25,30,7000)))

    def test_opening_door_never_removes_an_independent_house_wall(self):
        door_model=Model([primitive('box',(50,0,100),extents=(50,3,100))])
        wall=Model([primitive('box',(50,0,100),extents=(100,10,200))])
        door=Door(67,Instance('door.xml',(0,0,7000),(0,0,0),1),(0,-1.68,1.68),0)
        geometry=DynamicDoors([door],SimpleNamespace(get=lambda path:door_model))
        geometry.states={67:1}
        class Flat:
            def height_at(self,x,y):return 6500
        bound=(50,0,7100,300)
        scene=StaticVisibility(Flat(),[bound],{bound:[Instance('wall.xml',(0,0,7000),(0,0,0),1)]},
                               SimpleNamespace(get=lambda path:wall))
        scene.doors=geometry
        ray=((50,-30,7100),(50,30,7100))
        self.assertFalse(geometry.blocks(*ray))
        self.assertFalse(scene.clear(*ray))

    def test_catalogue_uses_three_original_rotations_and_does_not_treat_glass_as_a_door(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'scene.xml'
            row=('<mTable mID="67" mEntityFullName="data.world.EU_KillZone_2048.MJ_door_001_DM_mesh123a" '
                'mPosX="0" mPosY="0" mPosZ="7000" mRotateX="0" mRotateY="0" mRotateZ="0" mScale="1">'
                '<mSwitcherStatus mType="EStatus_REVERSIBLE" mSwitcherType="ESwitcher_DOOR" mStatus="0">'
                '<mDoorRelativeZRotation ArrayCount="3"><mDoorRelativeZRotation v="0"/>'
                '<mDoorRelativeZRotation v="-1.68"/><mDoorRelativeZRotation v="1.68"/>'
                '</mDoorRelativeZRotation></mSwitcherStatus></mTable>')
            path.write_text('<r ObjName="x.eu_killzone_2048.ClientTable.EntityStatusInPxScene">'+row+'</r>')
            doors=read_doors(path)
            self.assertEqual(len(doors),1)
            self.assertEqual(doors[0].rotations,(0,-1.68,1.68))
            self.assertTrue(doors[0].instance.path.endswith('MJ_door_001_DM_collision.xml'))
            path.write_text(path.read_text().replace('MJ_door_001_DM','MJ_glass_001_DM'))
            self.assertEqual(read_doors(path),[])


if __name__=='__main__':unittest.main()
