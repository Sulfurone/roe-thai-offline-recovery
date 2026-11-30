import math
import struct
import unittest
from unittest.mock import patch

from offline_combat import BotCombat, Shot
from offline_inventory import Item, OfflineInventory
from offline_match_status import room_kill_broadcast,survivor_count
from offline_peer_messages import ACTOR_ALIVE, ACTOR_DOWNED, ACTOR_END_RESCUE, ACTOR_RESCUE, actor_status
from test_bot_squads import setup
from test_hit_reports import hit_body


class SquadRecoveryTests(unittest.TestCase):
    def knock(self, bots, uid):
        with patch('offline_vitals.time.monotonic',return_value=100):
            killer=bots.squads.game.actor_uid if uid>=bots.FIRST_UID+3 else bots.FIRST_UID+3
            return bots.damage(uid,1000,killer=killer,weapon=10201)

    def test_knock_is_recoverable_and_finishing_damage_kills_only_once(self):
        game,bots,squads,_,_=setup()
        uid=bots.FIRST_UID
        packets=self.knock(bots,uid)
        self.assertTrue(bots.vitals[uid].downed)
        self.assertTrue(squads.alive(uid))
        self.assertEqual(survivor_count(game,bots),8)
        self.assertNotIn(0x533,[mid for mid,_ in packets])
        self.assertIn(actor_status(uid,ACTOR_DOWNED),packets)
        profile_request=struct.pack('>IIQ',2,1,uid)
        self.assertIn(actor_status(uid,ACTOR_DOWNED),bots.handle(0xbe6,profile_request))
        notice=next(body for mid,body in packets if mid==0x480)
        self.assertEqual(notice[-5],1)
        hp_body=bots.vitals[uid].packet(uid)[1]
        self.assertEqual(struct.unpack_from('>BII',hp_body,10),(13,1000,1000))
        self.assertEqual(struct.unpack_from('>BII',hp_body,19),(0,0,1000))
        packets=bots.damage(uid,1000,killer=bots.FIRST_UID+3,weapon=10201)
        self.assertEqual([mid for mid,_ in packets].count(0x533),1)
        self.assertFalse(squads.alive(uid))
        self.assertEqual(bots.damage(uid,1000),[])

    def test_standing_burst_knocks_once_and_only_a_new_low_shot_can_finish(self):
        game,bots,_,_,_=setup()
        target=bots.FIRST_UID+3
        foot=bots.actors[target]['position']
        combat=BotCombat(game,bots)
        bots.vitals[target].current=200

        def hit(fired_at, height, serial):
            impact=(*foot[:2],foot[2]+height)
            shot=Shot(fired_at,game.player_position,impact,10201,serial)
            combat.shots.append(shot)
            return combat.apply_hit(shot,target,foot,impact,2,source='test')

        with patch('offline_vitals.time.monotonic',return_value=100):
            first=hit(99.9,130,1)
            self.assertIn(actor_status(target,ACTOR_DOWNED),first)
            self.assertTrue(combat.last_event['downed'])
            self.assertEqual(hit(99.95,50,2),[])
        with patch('offline_vitals.time.monotonic',return_value=101):
            self.assertEqual(hit(100.8,130,3),[])
            self.assertEqual(bots.vitals[target].down_hp,1000)
            for serial in range(4,9):
                packets=hit(100.95,50,serial)
                self.assertEqual(any(mid==0x533 for mid,_ in packets),serial==8)
                self.assertNotIn(actor_status(target,ACTOR_DOWNED),packets)

    def test_ai_moves_to_downed_teammate_then_completes_eight_second_rescue(self):
        game,bots,squads,ai,_=setup()
        uid=bots.FIRST_UID
        self.knock(bots,uid)
        rescuer=uid+1
        ai.previous_tick=100
        brain=ai.brain_for(rescuer,100)
        old=bots.actors[rescuer]['position']
        ai.rescue_teammate(brain,100,.5)
        self.assertEqual(brain.phase,'rescue_squad')
        self.assertNotEqual(bots.actors[rescuer]['position'],old)
        point=bots.actors[uid]['position']
        bots.actors[rescuer]['position']=(point[0]+100,point[1],point[2])
        packets=ai.rescue_teammate(brain,101,.5)
        self.assertEqual(brain.phase,'reviving')
        self.assertIn(actor_status(rescuer,ACTOR_RESCUE),packets)
        self.assertNotIn(actor_status(rescuer,ACTOR_RESCUE),ai.rescue_teammate(brain,102,.5))
        squads.recovery_tick(108.9)
        self.assertTrue(bots.vitals[uid].downed)
        packets=squads.recovery_tick(109)
        self.assertEqual(bots.vitals[uid].current,300)
        self.assertFalse(bots.vitals[uid].downed)
        self.assertNotIn(0x533,[mid for mid,_ in packets])
        self.assertIn(actor_status(rescuer,ACTOR_END_RESCUE),packets)
        self.assertIn(actor_status(uid,ACTOR_ALIVE),packets)

    def test_rescue_animation_uses_crouched_hitbox_for_both_shot_paths(self):
        for native in (False,True):
            for height,after_rescue,expected in ((90,False,2),(116,False,1),(160,False,None),
                                                (116,True,2),(160,True,1)):
                with self.subTest(native=native,height=height,after_rescue=after_rescue):
                    game,bots,squads,ai,_=setup()
                    target=bots.FIRST_UID+3
                    rescuer=target+1
                    foot=(121800,121000,6505)
                    bots.actors[target]['position']=(foot[0]+170,*foot[1:])
                    bots.actors[rescuer]['position']=foot
                    self.knock(bots,target)
                    brain=ai.brain_for(rescuer,100)
                    self.assertIn(actor_status(rescuer,ACTOR_RESCUE),ai.rescue_teammate(brain,100,0))
                    self.assertFalse(bots.actors[rescuer].get('crouched',False))

                    game.inventory=OfflineInventory(0)
                    game.inventory.items[1,1]=Item(1,10102,0x100101,1)
                    game.selected_slot=1
                    game.set_weapon_magazine((1,1),5)
                    game.player_position=(foot[0],foot[1]-1000,foot[2])
                    origin=(*game.player_position[:2],foot[2]+height)
                    impact=(*foot[:2],origin[2])
                    combat=BotCombat(game,bots,ai.visibility)
                    self.assertEqual(ai.actor_impact(origin,impact,foot,target_uid=rescuer) is not None,
                                     height<=140)
                    if after_rescue:
                        squads.recovery_tick(108)
                    fired=108.01 if after_rescue else 107.99
                    shot=struct.pack('>6fIB',*origin,*impact,6,0)
                    before=game.magazine
                    game.handle(0x11d3,shot)
                    self.assertTrue(combat.record_shot(shot,before,fired))
                    # Finish the action before the pending report resolves.
                    if not after_rescue:
                        squads.recovery_tick(108)
                    self.assertNotIn(rescuer,squads.rescues)
                    if native:
                        report=bytearray(hit_body(shot_serial=6,shooter=origin,muzzle=origin,target=foot,impact=impact))
                        struct.pack_into('>Q',report,4,rescuer)
                        replies=combat.handle(report,108.03)
                    else:
                        replies=combat.tick(108.2)
                    feedback=[body for mid,body in replies if mid==0x11eb]
                    self.assertEqual([body[29] for body in feedback],[] if expected is None else [expected])
                    self.assertEqual(bots.vitals[rescuer].current,{None:1000,2:800,1:0}[expected])
                    self.assertEqual(combat.tick(108.3),[])

    def test_ai_throws_one_smoke_before_reviving_and_smoke_blocks_sight(self):
        game, bots, squads, ai, _ = setup()
        game.inventory = OfflineInventory(0)
        target = bots.FIRST_UID
        rescuer = target + 1
        bots.actors[rescuer]['position'] = (120150, 121000, 6505)
        for other in (target + 2, *range(target + 3, target + 7)):
            bots.active.discard(other)
        self.knock(bots, target)
        brain = ai.brain_for(rescuer, 100)
        remaining = lambda: sum(item.count for item in brain.kit.inventory.items.values() if item.template == 50002)
        before = remaining()
        release = next(body for mid, body in ai.tick(100) if mid == 0x1006)
        template, serial, owner = struct.unpack_from('>IIQ', release)
        self.assertEqual((template, owner), (50002, rescuer))
        launch = struct.unpack_from('>3i', release, 16)
        self.assertEqual(launch,(120150,121000,6640))
        self.assertEqual(remaining(), before - 1)
        self.assertNotIn(rescuer, squads.rescues)
        self.assertFalse(any(mid in (0x1006, 0x1009) for mid, _ in ai.tick(100.5)))
        burst = next(body for mid, body in ai.tick(101) if mid == 0x1009)
        self.assertEqual(struct.unpack('>II3iBQI', burst),(50002,serial,120380,121000,6505,0,rescuer,0))
        smoke_point=struct.unpack_from('>3i',burst,8)
        self.assertGreater(math.dist(smoke_point[:2],bots.actors[target]['position'][:2]),300)
        self.assertGreater(math.dist(smoke_point[:2],launch[:2]),150)
        self.assertFalse(ai.sight_clear((119000, 121000, 6650), (121000, 121000, 6650)))
        self.assertTrue(ai.sight_clear((119000, 122000, 6650), (121000, 122000, 6650)))
        self.assertIn(rescuer, squads.rescues)
        ai.tick(109)
        self.assertEqual(bots.vitals[target].current, 300)
        ai.tick(116)
        self.assertTrue(ai.sight_clear((119000, 121000, 6650), (121000, 121000, 6650)))

    def test_damage_distance_and_cancel_interrupt_rescue(self):
        game,bots,squads,_,_=setup()
        uid=bots.FIRST_UID
        self.knock(bots,uid)
        game.player_position=bots.actors[uid]['position']
        game.accept_self_position(game.player_position,101)
        request=struct.pack('>Q',uid)
        self.assertEqual(squads.handle(0xd64,request,101),[(0xd65,struct.pack('>II',8,0))])
        stopped=[actor_status(game.actor_uid,ACTOR_END_RESCUE),(0xd67,request)]
        self.assertEqual(squads.handle(0xd66,request,102),stopped)
        self.assertEqual(squads.handle(0xd66,request,102.01),[])
        self.assertEqual(squads.handle(0xd66,bytes(8),102.02),[])
        self.assertFalse(squads.rescues)
        self.assertTrue(squads.start_rescue(game.actor_uid,uid,101))
        with patch('offline_vitals.time.monotonic',return_value=102):
            game.vitals.damage(40)
        self.assertEqual(squads.recovery_tick(102)[-2:],stopped)
        self.assertEqual(squads.recovery_events[-1]['result'],'damage')
        self.assertFalse(squads.rescues)
        game.accept_self_position((0,0,6505),102)
        self.assertFalse(squads.start_rescue(game.actor_uid,uid,102))

    def test_player_revives_teammate_and_leaves_rescue_animation(self):
        game,bots,squads,_,_=setup()
        uid=bots.FIRST_UID
        self.knock(bots,uid)
        point=bots.actors[uid]['position']
        request=struct.pack('>Q',uid)
        game.accept_self_position(point,101)
        game.player_position=(0,0,6505)  # Delayed trajectory must not override the fresh feet.
        self.assertEqual(squads.handle(0xd64,request,101),[(0xd65,struct.pack('>II',8,0))])
        self.assertEqual(squads.handle(0xd64,request,101.1),[])
        game.accept_self_position(point,108.9)
        self.assertNotIn(actor_status(uid,ACTOR_ALIVE),squads.recovery_tick(108.9))
        # The client may send its stop notification at the exact deadline,
        # before the next scheduled recovery tick.
        packets=squads.handle(0xd66,request,109)
        self.assertIn(bots.vitals[uid].packet(uid),packets)
        self.assertIn(actor_status(uid,ACTOR_ALIVE),packets)
        self.assertEqual(packets[-2:],[actor_status(game.actor_uid,ACTOR_END_RESCUE),(0xd67,request)])
        self.assertEqual(bots.vitals[uid].current,300)
        self.assertEqual(squads.recovery_events[-1]['result'],'revived')
        self.assertEqual(squads.handle(0xd66,bytes(8),109.1),[])

    def test_player_can_be_knocked_and_helped_by_an_ai(self):
        game,bots,squads,_,_=setup()
        with patch('offline_vitals.time.monotonic',return_value=100):
            game.vitals.damage(1000)
        self.assertTrue(game.vitals.downed)
        uid=bots.FIRST_UID
        bots.actors[uid]['position']=game.player_position
        self.assertTrue(squads.start_rescue(uid,game.actor_uid,100))
        squads.recovery_tick(108)
        self.assertEqual(game.vitals.current,300)

    def test_ai_knock_notice_uses_the_elimination_feed_and_actual_weapon(self):
        game,bots,squads,ai,_=setup()
        enemy=bots.FIRST_UID+3
        game.vitals.current=1
        impact=(*game.player_position[:2],game.player_position[2]+90)
        packets=ai.damage_player(enemy,impact,10301)
        elimination=room_kill_broadcast(enemy,bots.name_for(enemy).encode('ascii'),game.actor_uid,
                                        squads.player_name.rstrip(b'\0'),10301,8)
        knock=next(body for mid,body in packets if mid==elimination[0])
        source_size=12+struct.unpack_from('>I',elimination[1],8)[0]
        self.assertEqual(knock[:13],struct.pack('>QI',0,1)+b'\0')
        self.assertEqual(knock[13:13+source_size],elimination[1][:source_size])
        self.assertEqual(knock[13+source_size:-5],elimination[1][source_size+13:-5])
        self.assertEqual(knock[-5:],b'\1'+elimination[1][-4:])
        self.assertFalse(any(mid in (0x47e,0x533) for mid,_ in packets))

    def test_team_wipe_and_bleeding_finish_downed_members(self):
        game,bots,squads,_,_=setup()
        uid=bots.FIRST_UID+3
        self.knock(bots,uid)
        bots.vitals[uid].down_hp=20
        squads.recovery_tick(101)
        self.assertFalse(bots.vitals[uid].alive)
        for member in (game.actor_uid,bots.FIRST_UID,bots.FIRST_UID+1):
            with patch('offline_vitals.time.monotonic',return_value=102):
                squads.health(member).damage(1000)
        squads.health(bots.FIRST_UID+2).damage(1000)
        squads.recovery_tick(102)
        self.assertTrue(all(not squads.alive(member) for member in squads.members(game.actor_uid)))


if __name__=='__main__':unittest.main()
