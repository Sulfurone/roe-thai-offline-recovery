"""Exercise the Thai peer trajectory decoder, queue and animation inputs."""
import json
import math
import struct
import sys
from types import SimpleNamespace

from native_codec_probe import NativeCodec, ROOT
from unicorn import UC_HOOK_CODE
from unicorn.x86_const import (UC_X86_REG_EAX, UC_X86_REG_ECX, UC_X86_REG_EDX, UC_X86_REG_EIP,
                              UC_X86_REG_ESP)

sys.path.insert(0,str(ROOT))
from offline_bots import PEER_TICK_MS,peer_clock,peer_locomotion,peer_motion
from offline_bot_ai import BotAI
from offline_peer_messages import peer_facing,peer_glider_open


def main():
    codec=NativeCodec()
    uc=codec.uc
    actor,controller,ride,nodes=0x10900000,0x10901000,0x10902000,0x10b00000
    motion=controller+0x80
    timeline=motion+0xc0
    queue=timeline+0xb8
    world,clock=0x10904000,0x10905000
    model,model_vtable=0x10906000,0x10907000
    uid=0x1000000001100
    allocated=[]
    animation={}
    actions=[]
    aircraft_exits=[]
    check_glider_factory=False

    def put(address,value):
        uc.mem_write(address,struct.pack('<I',value))

    uc.mem_map(0,4096)
    actor_vtable=0x1090a000
    for address,value in ((actor,actor_vtable),(actor_vtable+0x1a8,0x13820f0),
                          (actor+0x10,0x25a3780),(actor+0x348,controller),
                          (actor+0x7c8,ride),(actor+0x2f8,0x402),
                          (controller,0x261e788),(controller+8,actor),
                          (motion,0x261e978),(motion+0x1b8,actor),(motion+0x1bc,controller),
                          (timeline,motion),(queue,queue),(queue+4,queue),
                          (actor+0x104,model),(model,model_vtable),(model_vtable+0x1e8,0xbae420),
                          (0x2eed5b0,world),(world+0xc8,clock)):
        put(address,value)
    # Stand in for the two CRT x87 imports while leaving the original
    # quantization, normalization and angle conversion instructions intact.
    uc.mem_write(0x1428fb8,b'\xd9\xff\xc3')  # FCOS
    uc.mem_write(0x1428fbe,b'\xd9\xfe\xc3')  # FSIN

    def dependency(uc,address,*_):
        sp=uc.reg_read(UC_X86_REG_ESP)
        ret=codec.read32(sp)
        pop=0
        result=0
        if address in (0x1130210,0x1130320):
            if struct.unpack('<Q',uc.mem_read(sp+4,8))[0]!=uid:
                raise ValueError('Wrong peer UID at actor lookup')
            result=actor
        elif address==0x65ae50:
            if codec.read32(sp+4)!=0xa0 or len(allocated)>=1024:
                raise ValueError('Unexpected allocation at native queue')
            result=nodes+len(allocated)*0x100
            allocated.append(result)
        elif address==0xbae420:
            prop,value,size=struct.unpack('<3I',uc.mem_read(sp+4,12))
            if size!=4:raise ValueError('Unexpected model parameter size')
            animation[prop]=struct.unpack('<f',uc.mem_read(value,4))[0]
            pop=12
        elif address in (0x13820f0,0x12cd690,0xe6d640):
            if address==0xe6d640:actions.append(codec.read32(sp+4))
            pop=4
        elif address==0xe6af40:
            aircraft_exits.append(uc.reg_read(UC_X86_REG_ECX))
            if check_glider_factory:
                return
        uc.reg_write(UC_X86_REG_EAX,result)
        uc.reg_write(UC_X86_REG_ESP,sp+4+pop)
        uc.reg_write(UC_X86_REG_EIP,ret)

    for address in (0x1130210,0x1130320,0x65ae50,0x65ae90,0xbae420,0xe6d640,0x13820f0,
                    0xe51750,0x12d0130,0x12d1340,0x12cdce0,0x1333730,0x12cd690,0xe6af40):
        uc.hook_add(UC_HOOK_CODE,dependency,begin=address,end=address)

    def deliver(handler,message,body):
        result=codec.decode_server(message,body)
        if result['code'] or result['consumed']!=result['bytes']:
            raise ValueError(result)
        dto=bytes(uc.mem_read(codec.ROOT_OBJECT+10,0x116))
        uc.mem_write(codec.OBJECT,struct.pack('<I',message)+dto)
        codec.invoke(handler,0,[codec.OBJECT])

    def sync_clock(tick):
        message,body=peer_clock(tick)
        result=codec.decode_server(message,body)
        if result['code'] or result['consumed']!=result['bytes']:raise ValueError(result)
        # Transport dispatch 0xD573F1 applies the decoded body here.
        codec.invoke(0xd54bc0,clock,[codec.ROOT_OBJECT+10])
        if codec.read32(clock+0x74)!=PEER_TICK_MS or codec.read32(clock+0x70)!=tick:
            raise ValueError('Original clock did not accept the server tick period or timestamp')

    sync_clock(16)

    start,end=(100000,200000,7000),(100006,200010,7000)
    heading=math.pi/3
    deliver(0x1278350,*peer_locomotion(uid,start,end,17,220,heading,16,17))
    points=[struct.unpack('<3f',uc.mem_read(node+8,12)) for node in allocated]
    if points!=[start,end] or codec.read32(queue+8)!=2:
        raise ValueError(f'Wrong base or relative keyframe: {points}')
    first=allocated[0]+8
    if [codec.read32(node+8+0x5c) for node in allocated]!=[16,17]:
        raise ValueError('Keyframes did not use the native world tick')
    facing=struct.unpack('<3f',uc.mem_read(first+0x48,12))
    expected=(math.cos(heading),math.sin(heading),0)
    if math.dist(facing,expected)>.001:
        raise ValueError(f'Wrong decoded facing: {facing}')
    uc.mem_write(timeline+4,struct.pack('<f',.825))
    codec.invoke(0x1335b50,timeline,[])
    if (abs(animation.get(0x28,0)-220)>.01 or animation.get(0x29)!=0
            or abs(animation.get(0x59,0)-220)>.01 or uc.mem_read(controller+0x5c,1)[0]!=1):
        raise ValueError(f'Wrong model parameters after interpolation: {animation}')
    walking_parameters=animation.copy()

    deliver(0x12783c0,*peer_motion(uid,end,17))
    if uc.mem_read(allocated[-1]+8+0x89,1)[0]!=1:
        raise ValueError('Position-only update did not set the queue reset flag')
    deliver(0x1278350,*peer_locomotion(uid,end,end,18,0,heading,17,18,action=2))
    stop=allocated[-1]+8
    codec.invoke(0x12d01e0,motion,[stop])
    if any(animation.get(prop)!=0 for prop in (0x28,0x29,0x59)) or uc.mem_read(controller+0x5c,1)[0]!=0 or actions!=[1]:
        raise ValueError(f'Wrong idle animation parameters: {animation}')
    idle_parameters=animation.copy()
    deliver(0x1278350,*peer_locomotion(uid,end,end,19,0,heading,18,19,action=1))
    codec.invoke(0x12d01e0,motion,[allocated[-1]+8])
    if actions!=[1,0]:raise ValueError(f'Original crouch and stand actions differ: {actions}')

    turned=[]

    def rotation(uc,*_):
        vector=codec.read32(uc.reg_read(UC_X86_REG_ESP)+4)
        turned.append(struct.unpack('<3f',uc.mem_read(vector,12)))
        uc.reg_write(UC_X86_REG_EIP,codec.RETURN)

    uc.hook_add(UC_HOOK_CODE,dependency,begin=0x10f37b0,end=0x10f37b0)
    uc.hook_add(UC_HOOK_CODE,rotation,begin=0x12b1d30,end=0x12b1d30)
    deliver(0x1278400,*peer_facing(uid,-math.pi/2,.6))
    if len(turned)!=1 or math.dist(turned[0],(0,-.8,.6))>.001:
        raise ValueError(f'Original turn direction differs: {turned}')

    # Advance the real clock and timeline at 60 FPS. Packet delivery alternates
    # between two, three and four render frames to exercise normal jitter.
    movement,movement_vtable=0x10908000,0x10909000
    put(motion+0x1cc,movement)
    put(movement,movement_vtable)
    put(movement_vtable+0x24,0x12cd690)
    frame_time=struct.unpack('<I',struct.pack('<f',1/60))[0]
    startup_frames=30  # Allow the native queue to establish its playback buffer.
    steady_frames={}
    for speed in (BotAI.WALK_SPEED,BotAI.RUN_SPEED):
        running=speed==BotAI.RUN_SPEED
        codec.invoke(0x13353c0,timeline,[])
        put(timeline,motion)
        uc.mem_write(clock,bytes(0x98))
        sync_clock(100)
        frames=0
        first=100
        for index in range(60):
            last=max(first+1,101+frames//3)
            x=start[0]+round((first-100)*speed/20)
            next_x=start[0]+round((last-100)*speed/20)
            deliver(0x1278350,*peer_locomotion(uid,(x,start[1],start[2]),
                                              (next_x,start[1],start[2]),index+2,speed,0,first,last,running=running))
            first=last
            for _ in range((2,4,3)[index%3]):
                codec.invoke(0xd54ef0,clock,[frame_time])
                codec.invoke(0x13358d0,timeline,[])
                codec.invoke(0x1335e40,timeline,[frame_time])
                forward=struct.unpack('<f',uc.mem_read(motion+0x1f8,4))[0]
                if frames>=startup_frames and abs(forward-speed)>.01:
                    raise ValueError(f'Movement input {speed} dropped at frame {frames}: {forward}')
                if frames>=startup_frames and codec.read32(actor+0x448)!=(2 if running else 0):
                    raise ValueError('The native movement mode differs from the selected pace')
                frames+=1
        steady_frames[speed]=frames-startup_frames

    # Exercise production tick placement with packets spaced 50–150 ms apart.
    codec.invoke(0x13353c0,timeline,[])
    put(timeline,motion)
    uc.mem_write(clock,bytes(0x98))
    mover=BotAI.__new__(BotAI)
    mover.motion_epoch=-99*PEER_TICK_MS/1000
    mover.bots=SimpleNamespace(keep_loaded=True)
    sync_clock(100)
    position=(100000,200000,7000)
    peer={'sequence':500}
    frame=last_frame=0
    for i in range(36):
        mover.previous_tick=frame/60
        following=(position[0]+round((frame-last_frame)*BotAI.RUN_SPEED/60),*position[1:])
        deliver(0x1278350,*mover.ground_motion(uid,peer,position,following,BotAI.RUN_SPEED))
        position=following
        last_frame=frame
        for _ in range((3,7,5,9)[i%4]):
            codec.invoke(0xd54ef0,clock,[frame_time])
            codec.invoke(0x13358d0,timeline,[])
            codec.invoke(0x1335e40,timeline,[frame_time])
            forward=struct.unpack('<f',uc.mem_read(motion+0x1f8,4))[0]
            if frame>=startup_frames and abs(forward-BotAI.RUN_SPEED)>.01:
                raise ValueError(f'Buffered bot running stalls at render frame {frame}: {forward}')
            frame+=1
    buffered_frames=frame-startup_frames

    # The aircraft exit action calls the actor's native glider binding.
    # The separate glider cue below opens the glider on the peer model.
    put(actor_vtable+0x17c,0xe6de50)
    put(actor_vtable+0x2b8,0xe6af40)
    stance_actions=actions.copy()
    actions.clear()
    for sequence, (wire_action, start_z, end_z) in enumerate(((24, 75000, 74040),
            (0, 18000, 17820), (1, 6505, 6505)), 500):
        previous_nodes=len(allocated)
        deliver(0x1278350,*peer_locomotion(uid,(100000,200000,start_z),(100000,200000,end_z),
            sequence,5*(start_z-end_z),0,sequence,sequence+4,action=wire_action,airborne=True))
        node=allocated[-1]+8
        actual_z=struct.unpack('<f',uc.mem_read(node+8,4))[0]
        if actual_z!=end_z:
            raise ValueError(f'Wrong vertical waypoint: {actual_z}')
        queued_action=struct.unpack('<f',uc.mem_read(allocated[previous_nodes]+8+0x74,4))[0]
        if queued_action!=wire_action:
            raise ValueError(f'Wrong queued descent action: {queued_action}')
        codec.invoke(0x12ce930,motion,[int(queued_action)])
    if actions!=[0] or aircraft_exits!=[actor]:
        raise ValueError(f'Original descent actions differ: {actions}; exit receivers={aircraft_exits}')
    put(actor+0xa70,3)
    codec.invoke(0x12ce930,motion,[24])
    if aircraft_exits!=[actor]:
        raise ValueError('Original exit action tried to bind an actor already using a glider')
    put(actor+0xa70,0)

    def replay_descent_actions(*, endpoint):
        codec.invoke(0x13353c0,timeline,[])
        put(timeline,motion)
        uc.mem_write(clock,bytes(0x98))
        sync_clock(800)
        actions.clear()
        aircraft_exits.clear()
        previous_tick=800
        previous=(100000,200000,20000)
        for frame in range(210):
            if frame%12==0 and frame<180:
                tick=800+frame//3+1
                point=(100000+frame,200000,20000-frame*50)
                action={0:24,120:1}.get(frame,0)
                first_tick=previous_tick+1 if endpoint else previous_tick
                tick=max(tick,first_tick+1)
                deliver(0x1278350,*peer_locomotion(uid,previous,point,801+frame,900,0,
                    first_tick,tick,action=0 if endpoint else action,
                    end_action=action if endpoint else 0,airborne=True))
                previous_tick,previous=tick,point
            codec.invoke(0xd54ef0,clock,[frame_time])
            codec.invoke(0x13358d0,timeline,[])
            codec.invoke(0x1335e40,timeline,[frame_time])
        return actions.copy()

    old_descent=replay_descent_actions(endpoint=False)
    played_descent=replay_descent_actions(endpoint=True)
    if played_descent!=[0] or aircraft_exits!=[actor]:
        raise ValueError(f'Original timeline did not play all descent transitions: {played_descent}; old={old_descent}')

    open_properties=[]
    property_sink=0x10bff000
    uc.mem_write(property_sink,b'\xc2\x04\x00')
    codec.external_hooks.add(property_sink)
    put(model_vtable+0x1e0,property_sink)

    def open_property(uc,*_):
        open_properties.append(codec.read32(uc.reg_read(UC_X86_REG_ESP)+4))

    uc.hook_add(UC_HOOK_CODE,open_property,begin=property_sink,end=property_sink)
    expected_open=codec.read32(0x2ef0420+0x1b*4)
    put(actor+0x104,0)
    deliver(0x1279fe0,*peer_glider_open(uid))
    if open_properties:
        raise ValueError('An unloaded peer incorrectly received the model cue')
    put(actor+0x104,model)
    deliver(0x1279fe0,*peer_glider_open(uid))
    if not expected_open or open_properties!=[expected_open]:
        raise ValueError(f'Original remote glider cue differs: {open_properties}')
    put(actor+0x2f8,0x403)
    deliver(0x1279fe0,*peer_glider_open(uid))
    if open_properties!=[expected_open]:
        raise ValueError('Open cue incorrectly touched the local model')

    # Exercise the real glider creation path through the original factory
    # boundary, with a peer whose glider has never been allocated.
    inner_vtable, vehicle_map = 0x1090b000, 0x1090c000
    glider_uid = 0x5000000001100
    factory_calls = []
    position_method, identity_method = 0x10bff010, 0x10bff020
    put(actor+0x2f8,0x402)
    put(actor+0x10,inner_vtable)
    put(inner_vtable+0x64,position_method)
    put(inner_vtable+0x54,identity_method)
    put(0x2eedb58,world)
    put(world+0x28,vehicle_map)
    uc.mem_write(position_method,b'\xc2\x04\x00')
    uc.mem_write(identity_method,b'\xc3')
    codec.external_hooks.update((position_method,identity_method))

    def glider_dependency(uc,address,*_):
        sp=uc.reg_read(UC_X86_REG_ESP)
        if address==position_method:
            output=codec.read32(sp+4)
            uc.mem_write(output,struct.pack('<3f',1,0,0))
            uc.reg_write(UC_X86_REG_EAX,output)
        elif address in (identity_method,0xf070e0):
            value=uid if address==identity_method else glider_uid
            uc.reg_write(UC_X86_REG_EAX,value&0xffffffff)
            uc.reg_write(UC_X86_REG_EDX,value>>32)
            if address==0xf070e0:
                uc.reg_write(UC_X86_REG_ESP,sp+4)
                uc.reg_write(UC_X86_REG_EIP,codec.read32(sp))
        elif address==0x1390c20:
            output,key=struct.unpack('<II',uc.mem_read(sp+4,8))
            if struct.unpack('<Q',uc.mem_read(key,8))[0]!=uid:
                raise ValueError('Original glider lookup used the wrong peer UID')
            put(output,vehicle_map+0x128)
            uc.reg_write(UC_X86_REG_EAX,output)
            uc.reg_write(UC_X86_REG_ESP,sp+12)
            uc.reg_write(UC_X86_REG_EIP,codec.read32(sp))
        else:
            vehicle,_,config=struct.unpack('<QII',uc.mem_read(sp+4,16))
            factory_calls.append((vehicle,config))
            uc.reg_write(UC_X86_REG_EIP,codec.RETURN)

    for address in (position_method,identity_method,0xf070e0,0x1390c20,0x10999d0):
        uc.hook_add(UC_HOOK_CODE,glider_dependency,begin=address,end=address)
    check_glider_factory=True
    codec.invoke(0x12ce930,motion,[24])
    if factory_calls!=[(glider_uid,3)]:
        raise ValueError(f'Original aircraft exit did not create a config 3 glider: {factory_calls}')

    report=dict(passed=True,waypoints=points,facing=facing,stationary_aim_facing=turned[0],walking_parameters=walking_parameters,
                idle_parameters=idle_parameters,steady_walking_frames=steady_frames[BotAI.WALK_SPEED],
                steady_running_frames=steady_frames[BotAI.RUN_SPEED],buffered_running_frames=buffered_frames,
                running_speed=BotAI.RUN_SPEED,
                tick_ms=PEER_TICK_MS,stance_actions=stance_actions,remote_glider_cue=True,
                remote_aircraft_exit=True,native_glider_config=factory_calls[0][1],
                timeline_old_descent=old_descent,timeline_descent=played_descent,
                position_only_queue_reset=True,
                limitation='Synthetic peer lookup, timeline, allocator, property cache and model interface; no live renderer')
    (ROOT/'private/typed-gameplay/peer-locomotion-validation.json').write_text(
        json.dumps(report,indent=2),encoding='utf8')
    print(json.dumps(report))


if __name__=='__main__':
    main()
