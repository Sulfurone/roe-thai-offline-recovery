import struct
import unittest
from dataclasses import replace
from types import SimpleNamespace
from control_actions import ControlSession
from offline_bullet_cover import BulletCover
from offline_bots import BotRoster,POSITION_MARKER
from offline_combat import BotCombat,death_packet,hit_feedback
from offline_collision import Instance,Model,primitive
from offline_dynamic_doors import Door,DynamicDoors
from offline_gameplay import OfflineGameplay
from offline_glass import GlassState,SceneShotDamage
from offline_inventory import Item
from offline_vitals import Vitals
from offline_visibility import StaticVisibility
from test_control_panel import jeep_template
from test_hit_reports import hit_body


def fixture():
    game=OfflineGameplay(inventory_enabled=True,vitals_enabled=True)
    game.actor_ready=True
    game.player_position=(325800,271700,6500)
    profile=struct.pack('>IIQI',3,1,1,12)+b'OfflineBot1\0'+POSITION_MARKER
    bots=BotRoster(profile)
    uid=0x1000000001100
    bots.actors[uid]=dict(origin=(326000,271700,6500),position=(326000,271700,6500),sequence=1)
    bots.vitals[uid]=Vitals(2*BotCombat.DAMAGE,1000)
    return game,bots,BotCombat(game,bots),uid


def shoot(game,combat,now=100,flag=0,serial=0,z=6600):
    body=struct.pack('>6fIB',325800,271700,z,326800,271700,z,serial,flag)
    before=game.magazine
    game.handle(0x11d3,body)
    return combat.record_shot(body,before,now)


class CombatTests(unittest.TestCase):
    def test_reversed_hip_fire_checks_near_glass_and_door_and_respects_cover(self):
        for pane,blocked in ((True,False),(False,False),(True,True)):
            with self.subTest(pane=pane,blocked=blocked):
                game,bots,combat,uid=fixture()
                bots.actors[uid]['position']=(330000,271900,6500)
                target=(326020,271700,6600)
                parts=((1,1),) if pane else ((9,30),)*4
                prop=Door(67,Instance('wall.xml',target,(0,0,0),1),(0.,)*3,0,parts)
                model=Model([primitive('box',extents=(2,45,60),part=None if pane else 2)])
                geometry=DynamicDoors([prop],SimpleNamespace(get=lambda path:model))
                game.doors.catalogue={67:prop}
                glass=GlassState({67:target}) if pane else None
                scene=StaticVisibility(FlatTerrain(),[(325940,271700,6600,10)] if blocked else [])
                if pane:
                    scene.glass=geometry
                else:
                    scene.doors=geometry
                    geometry.health=game.doors.health
                combat.visibility=scene
                combat.scene_damage=SceneShotDamage(scene,game.doors,glass)
                game.accept_self_position((325800,271700,6500),99.98)
                combat.record_facing(struct.pack('>3f',1,0,0),99.98)
                fire=struct.pack('>6fIB',325840,271700,6600,324840,271700,6600,7,0)
                before=game.magazine
                game.handle(0x11d3,fire)
                self.assertTrue(combat.record_shot(fire,before,100))
                self.assertTrue(combat.shot_check['reversed_reference'])
                self.assertEqual(combat.tick(100.10),[])
                result=combat.tick(100.25)
                if blocked:
                    self.assertEqual(result,[])
                    continue
                self.assertEqual([mid for mid,_ in result],[0x6f56])
                body=result[0][1]
                if pane:
                    request=struct.pack('>4I',67,1,30,72)+body[24:]
                    self.assertEqual(glass.broken,{67})
                else:
                    request=struct.pack('>7I',67,4,0,0,30,0,72)+body[36:]
                    self.assertEqual(game.doors.health[67],(30,30,0,30))
                self.assertTrue(combat.suppress_duplicate_scene_hit(request,100.27))
                self.assertFalse(combat.suppress_duplicate_scene_hit(request,100.28))

    def test_due_burst_applies_killing_shot_in_same_combat_tick(self):
        game,bots,combat,uid=fixture()
        combat.visibility=StaticVisibility(FlatTerrain(),[])
        self.assertTrue(shoot(game,combat,100,serial=1))
        self.assertTrue(shoot(game,combat,100.01,serial=2))
        self.assertEqual(combat.tick(100.05),[])
        replies=combat.tick(100.09)
        self.assertEqual([mid for mid,_ in replies],[0x1069,0x11eb,0x1069,0x11eb,0x533])
        self.assertEqual([h['shot_serial'] for h in combat.tick_events],[1,2])
        self.assertEqual(bots.vitals[uid].current,0)

    def test_rifle_scope_ray_can_break_more_than_one_door_part(self):
        for weapon,optics in ((10201,(40304,40303)),(10204,(40304,40303)),(10207,(None,None))):
            with self.subTest(weapon=weapon):
                game,bots,combat,uid=fixture()
                bots.actors[uid]['position']=(332000,271900,6500)
                pos=(327900,271700,6500)
                door=Door(67,Instance('door.xml',pos,(0,0,0),1),(0.,)*3,0,((9,30),)*4)
                model=Model([primitive('box',(0,0,105),extents=(2,40,31),part=2),
                             primitive('box',(0,0,176),extents=(2,40,31),part=1)])
                scene=StaticVisibility(FlatTerrain(),[])
                scene.doors=DynamicDoors([door],SimpleNamespace(get=lambda _:model))
                game.doors.catalogue={67:door}
                scene.doors.health=game.doors.health
                combat.visibility=scene
                combat.scene_damage=SceneShotDamage(scene,game.doors,None)
                for i,optic in enumerate(optics):
                    scope=((2,Item(4,optic,0x100131,1)),) if optic is not None else ()
                    game.inventory.items[1,1]=replace(game.inventory.items[1,1],template=weapon,parts=scope)
                    z=6600+70*i
                    body=struct.pack('>6fIB',325800,271700,z,335800,271700,z,i,0)
                    before=game.magazine
                    game.handle(0x11d3,body)
                    self.assertTrue(combat.record_shot(body,before,100+i))
                    self.assertEqual([mid for mid,_ in combat.tick(100+i+.31)],[0x6f56])
                self.assertEqual(game.doors.health[67],(30,0,0,30))

    def test_sniper_headshot_kills_full_health_with_native_and_fallback_hits(self):
        for weapon,height,crouched,native,kills in (
                (10102,160,False,True,True), (10102,160,False,False,True),
                (10103,115,True,False,True), (10102,100,False,True,False),
                (10201,160,False,True,False)):
            with self.subTest(weapon=weapon,height=height,crouched=crouched,native=native):
                game,bots,combat,uid=fixture()
                game.inventory.items[1,1]=replace(game.inventory.items[1,1],template=weapon)
                game.set_weapon_magazine((1,1),5)
                bots.actors[uid]['crouched']=crouched
                bots.vitals[uid]=Vitals()
                if not native:combat.visibility=StaticVisibility(FlatTerrain(),[])
                z=6500+height
                self.assertTrue(shoot(game,combat,serial=6,z=z))
                if native:
                    replies=combat.handle(hit_body(shot_serial=6,muzzle=(325800,271700,z),
                                                    impact=(326000,271700,z)),100.02)
                else:
                    replies=combat.tick(100.4)
                self.assertEqual(bots.vitals[uid].current,0 if kills else 800)
                self.assertEqual(combat.last_event['headshot'],height!=100)
                self.assertEqual([mid for mid,_ in replies],[0x1069,0x11eb,0x533] if kills else [0x1069,0x11eb])
                self.assertEqual(replies[1][1][29],1 if height!=100 else 2)
                self.assertEqual(combat.tick(100.5),[])

    def test_native_death_broadcast_is_emitted_once_with_consumed_weapon(self):
        from offline_match_status import room_kill_broadcast

        game,bots,combat,uid=fixture()
        weapon=game.inventory.items[1,1].template
        bots.death_notice=lambda victim,killer,item,head: [
            room_kill_broadcast(killer,b'RoeTest',victim,b'AI-1',item,1,headshot=head)]
        for shot in (0,1):
            self.assertTrue(shoot(game,combat,100+shot,serial=shot))
            body=struct.pack('>I',37+shot)+hit_body(shot_serial=shot)[4:]
            replies=combat.handle(body,100.01+shot)
            if shot==0:self.assertNotIn(0x480,[mid for mid,_ in replies])
        self.assertEqual(replies[-1],room_kill_broadcast(game.actor_uid,b'RoeTest',uid,b'AI-1',weapon,1))
        self.assertEqual(combat.handle(struct.pack('>I',39)+hit_body(shot_serial=1)[4:],101.02),[])

    def test_shotgun_shell_accepts_native_pellet_collision_once(self):
        game,bots,combat,uid=fixture()
        game.inventory.items[1,1]=replace(game.inventory.items[1,1],template=10403)
        game.set_weapon_magazine((1,1),5)
        bots.actors[uid]['position']=(326225,271700,6500)
        self.assertTrue(shoot(game,combat,serial=39))
        report=hit_body(shot_serial=39,target=(326225,271700,6500),impact=(326222,271712,6600))
        self.assertEqual([mid for mid,_ in combat.handle(report,100.01)],[0x1069,0x11eb])
        for sequence in range(38,45):
            self.assertEqual(combat.handle(struct.pack('>I',sequence)+report[4:],100.02),[])
        self.assertEqual(game.magazine,4)
        self.assertEqual(bots.vitals[uid].current,BotCombat.DAMAGE)

    def test_long_ray_uses_weapon_drop_and_recently_displayed_body(self):
        game,bots,combat,uid=fixture()
        game.inventory.items[1,1]=replace(game.inventory.items[1,1],template=10302)
        game.set_weapon_magazine((1,1),25)
        combat.visibility=StaticVisibility(FlatTerrain(),[])
        actor=bots.actors[uid]
        actor['position']=(339800,271700,6500)
        combat.tick(99.8)
        actor['position']=(339800,271800,6500)
        # At 140 m the 350 m/s round falls ~79 cm. The straight ray
        # passes above the model and its current position is 1 m off line.
        self.assertTrue(shoot(game,combat,serial=3,z=6720))
        self.assertEqual(combat.tick(100.45),[])
        self.assertEqual([mid for mid,_ in combat.tick(100.49)],[0x1069,0x11eb])
        self.assertAlmostEqual(combat.last_event['distance_m'],140,delta=1)
        self.assertTrue(shoot(game,combat,101,serial=4,z=6720))
        self.assertEqual(combat.tick(102),[])
        self.assertEqual(bots.vitals[uid].current,BotCombat.DAMAGE)

    def test_missing_client_collision_still_confirms_a_close_or_long_clear_hit(self):
        for distance in (200,14000):
            game,bots,combat,uid=fixture()
            target=(325800+distance,271700,6500)
            bots.actors[uid]['position']=target
            combat.visibility=StaticVisibility(FlatTerrain(),[])
            self.assertTrue(shoot(game,combat,serial=12))
            self.assertEqual(combat.tick(100.05),[])
            replies=combat.tick(101)
            self.assertEqual([mid for mid,_ in replies],[0x1069,0x11eb])
            self.assertEqual(combat.last_event['source'],'local_ray')
            report=hit_body(shot_serial=12,target=target,impact=(*target[:2],6600))
            self.assertEqual(combat.handle(report,101.01),[])
            self.assertEqual(combat.tick(101.02),[])
            self.assertEqual(bots.vitals[uid].current,BotCombat.DAMAGE)

    def test_reversed_live_hip_fire_reference_can_hit_the_forward_body(self):
        # Captured second round of a continuous burst after its first hit.
        for situation in ('clear','blocked','stale_facing','stale_position','turned'):
            with self.subTest(situation=situation):
                game,bots,combat,uid=fixture()
                foot=(33878,180660,9658)
                game.accept_self_position(foot,98 if situation=='stale_position' else 99.96)
                bots.actors[uid]['position']=(33839,181640,9662)
                bounds=[(33865,181200,9800,60)] if situation=='blocked' else []
                combat.visibility=StaticVisibility(FlatTerrain(),bounds)
                x,y=(-.08648084,.99625355) if situation!='turned' else (.08648084,-.99625355)
                combat.record_facing(struct.pack('>3f',x,y,0),99 if situation=='stale_facing' else 99.89)
                fire=struct.pack('>6fIB',33890,180700,9808,33954.16,179702.22,9825.38,2,0)
                before=game.magazine
                game.handle(0x11d3,fire)
                self.assertTrue(combat.record_shot(fire,before,100))
                self.assertEqual(combat.shot_check['reversed_reference'],situation in ('clear','blocked'))
                self.assertEqual(combat.tick(100.05),[])
                replies=combat.tick(100.4)
                self.assertEqual([mid for mid,_ in replies],[0x1069,0x11eb] if situation=='clear' else [])

    def test_fallback_rejects_misses_blocked_rays_and_unloaded_bots(self):
        for reason in ('miss','blocked','unloaded'):
            game,bots,combat,uid=fixture()
            bots.actors[uid]['position']=(331800,271800 if reason=='miss' else 271700,6500)
            bounds=[(330000,271700,6600,50)] if reason=='blocked' else []
            combat.visibility=StaticVisibility(FlatTerrain(),bounds)
            if reason=='unloaded':bots.streamed=True
            self.assertTrue(shoot(game,combat,serial=12))
            self.assertEqual(combat.tick(101),[])
            self.assertEqual(bots.vitals[uid].current,2*BotCombat.DAMAGE)

    def test_native_report_wins_before_delayed_fallback(self):
        game,bots,combat,uid=fixture()
        combat.visibility=StaticVisibility(FlatTerrain(),[])
        self.assertTrue(shoot(game,combat))
        self.assertEqual([mid for mid,_ in combat.handle(hit_body(),100.1)],[0x1069,0x11eb])
        self.assertEqual(combat.last_event['source'],'client_collision')
        self.assertEqual(combat.tick(101),[])

    def test_close_hip_fire_and_distant_hits_match_serial_and_emit_native_feedback(self):
        for distance in (40,2469,14000):
            game,bots,combat,uid=fixture()
            target=(325800+distance,271700,6500)
            bots.actors[uid]['position']=(target[0]+130,target[1],target[2])
            self.assertTrue(shoot(game,combat,serial=11))
            self.assertTrue(shoot(game,combat,100.05,serial=12))
            hit=dict(shooter=(325780,271720,6450),target=target,
                     impact=(target[0],target[1],6600))
            self.assertEqual(combat.handle(hit_body(shot_serial=13,**hit),100.1),[])
            self.assertEqual(combat.handle(hit_body(shot_serial=12,muzzle=(325800,271708,6600),**hit),100.1),[])
            feedback=combat.handle(hit_body(shot_serial=12,**hit),100.1)
            self.assertEqual([mid for mid,_ in feedback],[0x1069,0x11eb])
            self.assertEqual(feedback[1],hit_feedback(game.actor_uid,uid,(0,0,100),2,BotCombat.DAMAGE,False))
            self.assertEqual([shot.serial for shot in combat.shots],[11])
            self.assertEqual(combat.handle(struct.pack('>I',38)+hit_body(shot_serial=12,**hit)[4:],100.2),[])

    def test_two_consumed_bullets_kill_once_and_dead_queries_do_not_revive(self):
        game,bots,combat,uid=fixture()
        self.assertTrue(shoot(game,combat))
        first=combat.handle(hit_body()+bytes(8),100.1)
        self.assertEqual([m for m,b in first],[0x1069,0x11eb])
        self.assertEqual(bots.vitals[uid].current,BotCombat.DAMAGE)
        self.assertEqual(game.magazine,29)
        self.assertTrue(shoot(game,combat,100.2))
        self.assertEqual(combat.handle(hit_body(),100.3),[])
        self.assertEqual(combat.last_event['reason'],'duplicate')
        final=combat.handle(struct.pack('>I',38)+hit_body()[4:],100.4)
        self.assertEqual([m for m,b in final],[0x1069,0x11eb,0x533])
        self.assertEqual(final[-1],death_packet(uid))
        self.assertEqual(game.magazine,28)
        self.assertEqual(bots.vitals[uid].current,0)
        self.assertEqual(bots.damage(uid,20),[])
        self.assertEqual([m for m,b in bots.handle(0xbe6,struct.pack('>IIQ',3,1,uid))],[0xbe7,0x1069,0x533])
        self.assertEqual(bots.vitals[uid].current,0)
        bots.started=100
        self.assertEqual(bots.tick(object(),100.5),[])
        self.assertEqual([m for m,b in bots.tick(object(),101.5)],[0x565,0xbe7,0x1069,0x533])

    def test_unknown_dead_and_outside_target_reports_cannot_damage_a_peer(self):
        for kind in ('uid','dead','position','impact','origin','expired','no_shot'):
            game,bots,combat,uid=fixture()
            if kind!='no_shot':self.assertTrue(shoot(game,combat))
            body=bytearray(hit_body())
            if kind=='uid':struct.pack_into('>Q',body,4,999)
            if kind=='dead':bots.vitals[uid].damage(1000)
            if kind=='position':struct.pack_into('>i',body,37,300000)
            if kind=='impact':struct.pack_into('>f',body,50,326500)
            if kind=='origin':struct.pack_into('>i',body,12,300000)
            before=bots.vitals[uid].current
            self.assertEqual(combat.handle(bytes(body),104 if kind=='expired' else 100.1),[])
            self.assertEqual(bots.vitals[uid].current,before)
            self.assertFalse(combat.last_event['accepted'])

    def test_empty_stop_unready_dead_and_seated_shots_get_no_damage_ticket(self):
        for kind in ('empty','stop','unready','dead','seated'):
            game,bots,combat,uid=fixture()
            if kind=='empty':game.set_weapon_magazine((1,1),0)
            if kind=='unready':game.actor_ready=False
            if kind=='dead':game.vitals.damage(1000)
            if kind=='seated':game.seated=True
            self.assertFalse(shoot(game,combat,flag=int(kind=='stop')))
            self.assertEqual(combat.handle(hit_body(),100.1),[])
            self.assertEqual(bots.vitals[uid].current,2*BotCombat.DAMAGE)

    def test_land_vehicle_passengers_can_fire_but_driver_cannot(self):
        for seat in (1,2,3,4):
            for native_hit in (True,False):
                with self.subTest(seat=seat,native_hit=native_hit):
                    game,bots,combat,uid=fixture()
                    game.vehicle_config=4  # The match's aircraft config remains after entering a Jeep.
                    control=ControlSession(game,jeep_template(),client_boarding=True)
                    control.spawn_vehicle(game.player_position)
                    vehicle_uid,=control.vehicles
                    control.handle(0x6541,struct.pack('>QI',vehicle_uid,1))
                    control.handle(0x6547,struct.pack('>I',seat))
                    self.assertEqual((game.seated,game.seat),(True,seat))
                    combat.visibility=StaticVisibility(FlatTerrain(),[])
                    self.assertEqual(shoot(game,combat),seat!=1)
                    self.assertEqual(game.magazine,30 if seat==1 else 29)
                    if native_hit:
                        replies=combat.handle(hit_body(),100.05)
                    else:
                        replies=combat.tick(100.25)
                    self.assertEqual([mid for mid,_ in replies],[] if seat==1 else [0x1069,0x11eb])
                    self.assertEqual(bots.vitals[uid].current,BotCombat.DAMAGE*(2 if seat==1 else 1))

    def test_seat_change_after_firing_does_not_discard_a_round_already_in_flight(self):
        game,bots,combat,uid=fixture()
        game.vehicle_position=game.player_position
        game.board(4,now=100)
        self.assertTrue(shoot(game,combat))
        game.handle(0x6547,struct.pack('>I',1))
        self.assertFalse(shoot(game,combat,now=100.05,serial=1))
        self.assertEqual([mid for mid,_ in combat.handle(hit_body(),100.1)],[0x1069,0x11eb])
        self.assertEqual(bots.vitals[uid].current,BotCombat.DAMAGE)

    def test_car_and_airdrop_block_native_and_fallback_hits_at_the_time_of_fire(self):
        for kind in ('vehicle','supply'):
            with self.subTest(kind=kind):
                game,bots,combat,uid=fixture()
                center=(326100,271700,6505)
                target=(326400,271700,6500)
                bots.actors[uid]['position']=target
                combat.visibility=StaticVisibility(FlatTerrain(),[])
                control=ControlSession(game,jeep_template(),client_boarding=True)
                supplies=SimpleNamespace(landed={})
                if kind=='vehicle':
                    control.spawn_vehicle(center,101)
                else:
                    supplies.landed[1]=SimpleNamespace(position=center)
                combat.bullet_cover=BulletCover(game,control,supplies)
                self.assertTrue(shoot(game,combat,serial=32))
                self.assertEqual(combat.shot_check['result'],'dynamic_cover')
                if kind=='vehicle':
                    car,=control.vehicles.values()
                    car.vehicle_position=(326100,272700,6505)
                else:
                    supplies.landed.clear()
                self.assertEqual(combat.tick(100.2),[])
                report=hit_body(shot_serial=32,target=target,impact=(*target[:2],6600))
                self.assertEqual(combat.handle(report,100.25),[])
                self.assertEqual(combat.last_event['reason'],'dynamic_cover')
                self.assertEqual(bots.vitals[uid].current,2*BotCombat.DAMAGE)
                self.assertTrue(shoot(game,combat,101,serial=33))
                self.assertEqual([mid for mid,_ in combat.tick(101.2)],[0x1069,0x11eb])

    def test_vehicle_cover_follows_reported_rotation_and_leaves_windows_exposed(self):
        game,_,_,_=fixture()
        control=ControlSession(game,jeep_template(),client_boarding=True)
        control.spawn_vehicle((325800,271700,6500),101)
        car,=control.vehicles.values()
        cover=BulletCover(game,control)
        lower=((325950,271300,6580),(325950,272100,6580))
        self.assertTrue(cover.clear(*lower))
        movement=bytearray(69)
        struct.pack_into('>Q',movement,0,car.vehicle_uid)
        struct.pack_into('>3i',movement,13,*car.vehicle_position)
        struct.pack_into('>4f',movement,53,0,0,2**-.5,2**-.5)
        control.handle(0x6549,movement)
        self.assertFalse(cover.clear(*lower))
        windows=((325800,271300,6650),(325800,272100,6650))
        self.assertTrue(cover.clear(*windows))

    def test_passenger_shot_can_leave_its_own_car_but_cannot_penetrate_another_car(self):
        game,bots,combat,uid=fixture()
        combat.visibility=StaticVisibility(FlatTerrain(),[])
        control=ControlSession(game,jeep_template(),client_boarding=True)
        control.spawn_vehicle(game.player_position)
        own,=control.vehicles
        control.handle(0x6541,struct.pack('>QI',own,2))
        combat.bullet_cover=BulletCover(game,control)
        self.assertTrue(shoot(game,combat))
        self.assertEqual([mid for mid,_ in combat.handle(hit_body(),100.05)],[0x1069,0x11eb])
        outside=struct.pack('>6fIB',325650,271700,6600,326800,271700,6600,1,0)
        before=game.magazine
        game.handle(0x11d3,outside)
        self.assertTrue(combat.record_shot(outside,before,101))
        self.assertEqual(combat.shot_check['result'],'dynamic_cover')
        control.spawn_vehicle((326100,271700,6500))
        target=(326400,271700,6500)
        bots.actors[uid]['position']=target
        self.assertTrue(shoot(game,combat,102,serial=2))
        self.assertEqual(combat.shot_check['result'],'dynamic_cover')
        self.assertEqual(combat.handle(hit_body(shot_serial=2,target=target,impact=(*target[:2],6600)),102.1),[])
        self.assertEqual(bots.vitals[uid].current,BotCombat.DAMAGE)

    def test_report_needs_the_consumed_shot_line_and_each_ticket_is_single_use(self):
        game,bots,combat,uid=fixture()
        self.assertTrue(shoot(game,combat))
        combat.shots[0].aim=(325800,273000,6600)
        self.assertEqual(combat.handle(hit_body(),100.1),[])
        combat.shots[0].aim=(327000,271700,6600)
        self.assertEqual(len(combat.handle(hit_body(),100.2)),2)
        self.assertEqual(combat.handle(struct.pack('>I',38)+hit_body()[4:],100.3),[])
        self.assertEqual(bots.vitals[uid].current,BotCombat.DAMAGE)

    def test_malformed_reports_and_feedback_fields_fail_without_damage(self):
        game,bots,combat,uid=fixture()
        self.assertTrue(shoot(game,combat))
        self.assertEqual(combat.handle(hit_body()[:-1],100.1),[])
        self.assertEqual(bots.vitals[uid].current,2*BotCombat.DAMAGE)
        for owner in (0,-1,2**64,True):
            with self.assertRaises(ValueError):death_packet(owner)
        for values in ((0,uid,(0,0,0),1,20,False),(256,uid,(0,0,0),1,-1,False),
                       (256,uid,(0,0,0),1,20,1),(256,uid,(0.,0,0),1,20,False)):
            with self.assertRaises(ValueError):hit_feedback(*values)


class FlatTerrain:
    def height_at(self,x,y):return 6500


if __name__=='__main__':unittest.main()
