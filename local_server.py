"""Experimental loopback TPDU handshake, not a playable game server."""
import argparse
from collections import deque
from contextlib import ExitStack
import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import random
import select
import socket
import struct
import subprocess
import sys
from threading import Event, Thread
import time
import traceback
import webbrowser
from tpdu import FrameReader, FrameWriter, auth_info, decrypt, encrypt, frame
from thai_profile import LocalCharacter, empty_world, save_submission, scene_with_vitals, world_record
from offline_environment import (EnvironmentSchedule, MatchWeather, NATIVE_WEATHER_IDS,
                                 WeatherDelivery, WeatherSchedule, environment_clock,
                                 environment_weather, synchronize_lobby_clock)
from offline_gameplay import OfflineGameplay,ACTOR_UID,JEEP_UID,TYPED_ACTOR_UID,TYPED_VEHICLE_UID
from offline_control import ControlHub, ControlServer, PRE_MATCH_CONTROLS
from control_actions import ControlSession
from ingame_bridge import IngameMailbox, IngameInstallation
from ingame_overlay import OverlayProcess
from offline_motion import actor_motion, aircraft_scene_at_origin, aircraft_spawn_heading, random_aircraft_route
from offline_population import WorldPopulation
from offline_bots import BotRoster
from offline_hit_reports import character_hit
from offline_combat import BotCombat
from offline_bullet_cover import BulletCover
from offline_bot_ai import BotAI
from offline_bot_parcels import BotParcels,WorldParcels
from offline_supply_drops import SupplyDrops,supply_crate
from offline_vehicles import LAND_VEHICLES
from offline_blast import BlastCombat
from offline_visibility import StaticVisibility
from offline_zone_schedule import ZonePlan,ZoneSchedule
from offline_match_status import SurvivorStatus,actor_kill_count,room_kill_broadcast,survivor_count
from offline_posture import posture_speed_delta,CROUCH_CM_PER_SECOND,PRONE_CM_PER_SECOND,DOWNED_CM_PER_SECOND
from self_position import PositionInstallation,recover_previous
from service_pacing import LandingTraffic, ServiceCadence
from service_log import ServiceLog, CaptureFile
from service_position import BufferedPositionFeed, ClientExitStatus
from service_mailbox import BufferedMailbox
from offline_lobby import MATCH_CANCELLED, NativeLobby, world_with_wardrobe


WORLD_SEND_BATCH = 8


def watch_launcher_input(stop_requested):
    try:
        while os.read(sys.stdin.fileno(), 1):
            pass
    except OSError:
        pass
    finally:
        stop_requested.set()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-position-observer',action='store_true',
                        help='Opt-in reversible self-read coordinate DLL; requires a local build and closed game')
    parser.add_argument('--seconds', type=int, default=75)
    parser.add_argument('--trace-transport', action='store_true',
                        help='Capture raw packets and per-packet diagnostics when launching the game')
    parser.add_argument('--port', type=int, default=8001,
                        help='Loopback port for this experiment (old clients use 8001)')
    parser.add_argument('--launch', action='store_true')
    parser.add_argument('--single-session',action='store_true',
                        help='Exit after the authenticated client disconnects, releasing the local port')
    parser.add_argument('--stop-on-stdin-close',action='store_true',
                        help='Stop and release session resources when the desktop launcher exits')
    parser.add_argument('--native-lobby', action='store_true',
                        help='Original lobby mode/wardrobe; defer the team push chain until explicit Start')
    parser.add_argument('--lobby-profile-file', type=Path,
                        help='Native lobby mode/clothing profile for --native-lobby or --world-wardrobe')
    parser.add_argument('--world-wardrobe', action='store_true',
                        help='Carry the selected native lobby outfit into the Thai match')
    parser.add_argument('--control-ui-port', type=int, metavar='PORT',
                        help='Enable the local weather/weapon/vehicle control panel (e.g. 8765)')
    parser.add_argument('--ingame-control', action='store_true',
                        help='Prepare the experimental native Lua menu and a local file mailbox')
    parser.add_argument('--ingame-overlay', action='store_true',
                        help='Show the native Windows F6 menu over the game window; no HTTP or client files')
    parser.add_argument('--launcher-control', action='store_true',
                        help='Expose the local command mailbox to the desktop launcher and keep only the match HUD')
    parser.add_argument('--ingame-menu-collapsed', action='store_true',
                        help='Start the overlay compact, keeping keyboard focus in the aircraft/game')
    parser.add_argument('--aircraft-align-heading', action='store_true',
                        help='Align the config-4 spawn quaternion with the horizontal route')
    parser.add_argument('--gameplay-motion-ack', action='store_true',
                        help='Reply to complete Thai movement DTOs with the native self receipt word')
    parser.add_argument('--control-open', action='store_true', help='Open the local control panel in a browser')
    parser.add_argument('--control-vehicle-template', type=Path,
                        help='Locally generated original-codec-validated config 101 Jeep spawn body')
    parser.add_argument('--environment-hour', type=int, choices=range(24), metavar='0..23',
                        help='Initialize the native day/weather clock (12 is noon)')
    parser.add_argument('--world-time-tail-bytes', type=int, choices=(10, 18),
                        help='Stamp the original-codec-verified 0x02EF server-time tail (10 canonical, 18 historical padded)')
    parser.add_argument('--environment-trigger',choices=('player-ready','load'),default='player-ready',
                        help='Safe default waits for the first valid player position; load preserves the old A/B probe')
    parser.add_argument('--environment-ready-delay',type=float,default=1.0,metavar='SECONDS',
                        help='Delay after the first valid player position before the one-shot clock (0..30)')
    parser.add_argument('--environment-weather',type=int,choices=sorted(NATIVE_WEATHER_IDS),
                        metavar='WEATHER_ID',
                        help='Select a native Thai weather preset after the player is ready (2 is clear)')
    parser.add_argument('--environment-weather-transition',type=int,default=30,metavar='SECONDS',
                        help='Native renderer transition duration for --environment-weather (0..600)')
    parser.add_argument('--environment-weather-ready-delay',type=float,default=2.0,metavar='SECONDS',
                        help='Delay after the first valid player position before weather delivery (0..30)')
    parser.add_argument('--environment-once', action='store_true',
                        help='Legacy load-trigger probe: send only on the second load notification')
    parser.add_argument('--gameplay-prototype', action='store_true',
                        help='Opt in to unverified Thai ammo and vehicle interaction handlers')
    parser.add_argument('--gameplay-doors', action='store_true',
                        help='Opt in to experimental Thai reversible-object state replies')
    parser.add_argument('--world-populate', action='store_true',
                        help='Generate finite random ground weapons/ammo and Jeeps as the player explores')
    parser.add_argument('--world-terrain', type=Path,
                        help='Own-client Thai collision REPX used for random ground placement')
    parser.add_argument('--world-client-ground', action='store_true',
                        help='Use small ground patches from actual walking reports instead of an unverified heightfield')
    parser.add_argument('--world-client-map', type=Path,
                        help='Privately extracted Thai QSHM, road mask and scene catalogues for indoor/roadside placement')
    parser.add_argument('--world-seed', type=int,
                        help='Population seed, 0..4294967295; default chooses a fresh seed per run')
    parser.add_argument('--world-loot-clusters',type=int,default=16,
                        help='Weapon/ammo pairs attempted per exploration region, 1..16 (default 8)')
    parser.add_argument('--world-vehicle-clusters',type=int,default=3,
                        help='Roadside cars attempted per exploration region, 1..4 (default 3)')
    parser.add_argument('--world-extra-items',action='store_true',
                        help='Experimental residential bags, throwables, attachments and mixed land vehicles')
    parser.add_argument('--control-client-boarding',action='store_true',
                        help='Single-player: trust local selection of loaded generated vehicles for boarding')
    parser.add_argument('--world-bots', type=int, default=0,
                        help='Local bot count, 0..63; passive unless --world-bot-ai')
    parser.add_argument('--world-bot-start-delay', type=int, default=0,
                        help='Seconds after the opening landing before bots first appear')
    parser.add_argument('--world-bot-profile', type=Path,
                        help='Locally prepared original-codec-validated basic peer profile')
    parser.add_argument('--gameplay-arsenal',action='store_true',
                        help='Seed recovered firearms/ammunition in a fresh ground-loot world')
    parser.add_argument('--gameplay-scatter-loot',action='store_true',
                        help='Spawn a weapon/ammo cluster every 600m of reported ground travel')
    parser.add_argument('--gameplay-auto-seat', action='store_true',
                        help='Diagnostic: board the test Jeep after its first physics report')
    parser.add_argument('--gameplay-auto-board-delay',type=float,default=0,
                        help='Wait this many seconds after vehicle spawn before automatic boarding (0..30)')
    parser.add_argument('--gameplay-vehicle-config',type=int,choices=[3,4,101],default=101,
                        help='Original Thai test vehicle: glider=3, helicopter=4, Jeep=101')
    parser.add_argument('--gameplay-typed-uids',action='store_true',
                        help='Candidate entity UID type bits; requires matching typed fixture set')
    parser.add_argument('--gameplay-vitals',action='store_true',help='Initialize original HP once and handle timed medicine-use candidates')
    parser.add_argument('--gameplay-reload-seconds',type=float,default=0,
                        help='Local reload wait before ammo transfer; 0 retains the protocol baseline')
    parser.add_argument('--gameplay-original-reload',action='store_true',
                        help='Use recovered per-gun base reload time and ReloadType duration formula')
    parser.add_argument('--world-bot-combat',action='store_true',
                        help='Experimental consumed-shot/collision damage against local peers; no combat AI')
    parser.add_argument('--world-survivor-status',action='store_true',
                        help='Experimental original HUD event for the active local roster; no victory or round result')
    parser.add_argument('--world-round-result',action='store_true',
                        help='Experimental local last-survivor outcome in the overlay; not the original result screen')
    parser.add_argument('--world-native-result',action='store_true',
                        help='Send the original Thai outcome messages with the local match result')
    parser.add_argument('--world-bot-ai',action='store_true',
                        help='Experimental local perception/chase/fire; requires explicit combat and static bounds')
    parser.add_argument('--world-bot-squads',action='store_true',
                        help='Use the native lobby selection for solo or four-person bot teams')
    parser.add_argument('--world-bot-mode',choices=('target','patrol','combat'),default='combat',
                        help='Initial local bot mode; the native overlay can change it in-session')
    parser.add_argument('--world-throwable-combat',action='store_true',
                        help='Experimental native-range frag blast damage with terrain/static screening')
    parser.add_argument('--world-bot-occlusion',type=Path,
                        help='Thai static scene XML; defaults to the selected client map scene')
    parser.add_argument('--world-collision-archives',type=Path,
                        help='Owned Thai SFC directory for source static primitives; unknown models use bounds')
    parser.add_argument('--gameplay-throwables',action='store_true',help='Acknowledge native throws, consume one item and complete original effects')
    parser.add_argument('--world-zone-plan',type=Path,
                        help='Experimental local circle-stage JSON; requires prototype and population terrain, not original match rules')
    parser.add_argument('--world-random-zones',action='store_true',
                        help='Generate safe-zone centers per match, using the configured stage sizes and times')
    parser.add_argument('--world-supply-drops',action='store_true',
                        help='Schedule searchable supply drops inside the next safe zone')
    parser.add_argument('--world-zone-damage',action='store_true',
                        help='Experimental local circle damage; requires a zone plan and vitals')
    parser.add_argument('--gameplay-posture-speeds',action='store_true',
                        help='Sparse local crouch/prone tuning after player readiness; standing stays unchanged')
    parser.add_argument('--gameplay-initialize-vehicle',action='store_true',
                        help='Diagnostic health/status and oil initialization before boarding')
    parser.add_argument('--gameplay-auto-exit-seconds',type=float,default=0,
                        help='Diagnostic only: force exit after this many seconds seated; zero disables')
    parser.add_argument('--gameplay-aircraft-route-speed',type=int,choices=range(0,5001),default=0,
                        metavar='CM_PER_SECOND',help='Diagnostic helicopter route speed; zero disables')
    parser.add_argument('--gameplay-random-aircraft-route',action='store_true',
                        help='Generate a new Thai cross-map route for the native opening aircraft')
    parser.add_argument('--gameplay-empty-start',action='store_true',
                        help='Start a fresh offline inventory with empty hands and no carried items')
    parser.add_argument('--gameplay-starting-magazine',type=int,choices=range(31),default=30,
                        metavar='0..30',help='Initial M4A1 magazine for the opt-in offline loadout')
    parser.add_argument('--gameplay-inventory',action='store_true',
                        help='Enable verified own-inventory transfers/splits for the offline loadout')
    parser.add_argument('--gameplay-state-file',type=Path,
                        help='Opt-in local inventory/ammunition profile, written atomically')
    parser.add_argument('--gameplay-inventory-selftest',action='store_true',
                        help='Diagnostic: split ammo and move the gun between primary slots once')
    parser.add_argument('--gameplay-ground-loot',action='store_true',
                        help='Fresh ground test: finite 5.56 stack, pickup and ammunition drop')
    parser.add_argument('--gameplay-world-file',type=Path,
                        help='Atomic combined inventory and finite ground-loot profile')
    parser.add_argument('--gameplay-opening-airdrop',action='store_true',
                        help='Opening aircraft route: native jump prompt after 3 seconds and exit at route end')
    parser.add_argument('--gameplay-opening-glider-file',type=Path,
                        help='Original config-3 spawn body: unfold a separate glider after aircraft exit')
    parser.add_argument('--gameplay-landing-terrain',type=Path,
                        help='Original RigidTerrain.repx for near-ground glider release')
    parser.add_argument('--gameplay-aircraft-route-end',type=int,nargs=3,metavar=('X','Y','Z'),
                        help='Optional finite aircraft endpoint in original world centimetres')
    parser.add_argument('--game-client-dir', type=Path,
                        help='Directory containing the original Thai client for this local session')
    parser.add_argument('--client-arg', action='append', default=[],
                        help='Extra argument passed to the launched client (repeatable)')
    parser.add_argument('--probe-auth-response', action='store_true',
                        help='Try an explicitly unverified default-field 0x02F1 response')
    parser.add_argument('--probe-world-response', action='store_true',
                        help='Try an empty/default-field 0x02EF character roster response')
    parser.add_argument('--roster-file', type=Path,
                        help='Send this captured compact 0x02EF frame unchanged (experimental)')
    parser.add_argument('--world-body-file', type=Path,
                        help='Send this exact 0x02EF body behind a compact >IHI header (experimental)')
    parser.add_argument('--character-profile-file', type=Path,
                        help='Show original character creation on first login and save its result locally')
    parser.add_argument('--enter-body-file', type=Path,
                        help='Send this exact 0x032B body after native ENTER_GAME (experimental)')
    parser.add_argument('--team-body-file', type=Path,
                        help='Send this exact 0x7030 body after TEAM_MSGID_PULL_INFO_REQ (experimental)')
    parser.add_argument('--ready-body-file', type=Path,
                        help='Send this exact 0x7038 body after TEAM_MSGID_READY_REQ 0x7037 (experimental)')
    parser.add_argument('--match-body-file', type=Path,
                        help='Send this exact 0x6E2A body after MATCH_MSGID_START_REQ 0x6E29 (experimental)')
    parser.add_argument('--team-sync-file', type=Path,
                        help='Push this exact 0x7025 body right after each 0x7038 ready reply (experimental)')
    parser.add_argument('--match-push-file', type=Path,
                        help='Push this exact 0x6E2A body right after the 0x7030 team reply (experimental)')
    parser.add_argument('--room-start-file', type=Path,
                        help='Push this 0x6F02 after match start or ROOM_START_REQ 0x6EFB (experimental)')
    parser.add_argument('--match-sync-file', type=Path,
                        help='Push this exact 0x6E2D body right before --room-start-file on every ready/team trigger (experimental)')
    parser.add_argument('--push-after-team', action='append', default=[], metavar='MSGID:FILE',
                        help='After the 0x7030 team reply, push MSGID (hex) with body FILE, in order (repeatable)')
    parser.add_argument('--push-after-load-success', action='append', default=[], metavar='MSGID:FILE',
                        help='Once per connection after Thai CLIENT_LOAD_SUCCESS 0x0DCD, push these candidate bodies')
    parser.add_argument('--push-after-map-load', action='append', default=[], metavar='MSGID:FILE',
                        help='Once after the second 0x0DCD (map load, before the first actor MOVE_1), push these bodies')
    parser.add_argument('--push-after-player-ready',action='append',default=[],metavar='MSGID:FILE',
                        help='Once after map-load notification and the first actor MOVE_1, push these bodies')
    parser.add_argument('--push-delay', type=float, default=1.0,
                        help='Seconds between --push-after-team packets')
    parser.add_argument('--compact-responses', action='store_true',
                        help='Use the compact server envelope documented by community research')
    parser.add_argument('--probe-create-response', action='store_true',
                        help='Try a Thai create-character reply; schema remains experimental')
    parser.add_argument('--create-body-file', type=Path,
                        help='0x0303 body sent verbatim behind a compact >IHI header')
    parser.add_argument('--create-response-mode', default='zeros',
                        choices=['zeros', 'zeros64', 'zeros64-uid4', 'zeros64-uid12',
                                 'echo', 'ret-echo', 'ret-uid-echo',
                                 'ret1-echo', 'ret1-uid', 'ret1-uid-echo'],
                        help='Experimental 0x0303 body shape derived from the received request')
    parser.add_argument('--create-mode-file', type=Path,
                        help='Re-read this file before every 0x02F9; its content overrides '
                             '--create-response-mode ("file:<path>" sends that file raw)')
    parser.add_argument('--create-sweep-dir', type=Path,
                        help='Send every *.bin in this directory as a 0x0303 body in order')
    parser.add_argument('--create-sweep-delay', type=float, default=2.0,
                        help='Seconds between sweep bodies')
    parser.add_argument('--create-zeros', type=int, default=0,
                        help='Send this many zero bytes as the 0x0303 body')
    parser.add_argument('--loose-scripts', action='store_true',
                        help='Test the native -useallfiles switch for a temporary ScriptCustom diagnostic')
    parser.add_argument('--key-hex', default='00' * 16,
                        help='Test session key; not yet established for this client')
    args = parser.parse_args()
    stop_requested = Event()
    if args.stop_on_stdin_close:
        Thread(target=watch_launcher_input,args=(stop_requested,),
               name='launcher-input',daemon=True).start()
    if (not 0<=args.gameplay_reload_seconds<=60 or (args.gameplay_reload_seconds or args.gameplay_original_reload) and
            not (args.gameplay_prototype and args.gameplay_inventory)):
        parser.error('Timed reload needs prototype/inventory and a finite duration in 0..60 seconds')
    if args.gameplay_original_reload and args.gameplay_reload_seconds:
        parser.error('Choose recovered gun durations or a fixed reload duration, not both')
    if args.ingame_menu_collapsed and not args.ingame_overlay:
        parser.error('--ingame-menu-collapsed requires --ingame-overlay')
    if args.aircraft_align_heading and not (args.gameplay_aircraft_route_end or args.gameplay_random_aircraft_route):
        parser.error('--aircraft-align-heading requires a route endpoint')
    if args.gameplay_random_aircraft_route and (not args.world_client_map or not args.world_populate
            or not args.gameplay_prototype or args.gameplay_vehicle_config!=4 or not args.gameplay_auto_seat
            or not args.gameplay_aircraft_route_speed or args.gameplay_aircraft_route_end
            or args.gameplay_opening_airdrop or args.gameplay_auto_exit_seconds):
        parser.error('A random aircraft route requires the native opening aircraft and Thai client map without a fixed route or exit timer')
    if args.world_time_tail_bytes is not None and args.world_body_file is None:
        parser.error('--world-time-tail-bytes requires --world-body-file')
    if args.environment_hour is not None and args.world_body_file is not None and args.world_time_tail_bytes is None:
        parser.error('Daytime needs a matching lobby epoch: verify and specify --world-time-tail-bytes')
    if args.world_time_tail_bytes is not None:
        try:
            synchronize_lobby_clock(args.world_body_file.read_bytes(), args.world_time_tail_bytes, 0)
        except (OSError, ValueError) as error:
            parser.error(f'Cannot synchronize lobby clock: {error}')
    if args.control_ui_port is not None and not 0 <= args.control_ui_port <= 65535:
        parser.error('--control-ui-port must be from 0 to 65535')
    local_menu = args.ingame_control or args.ingame_overlay or args.launcher_control
    if sum((args.ingame_control, args.ingame_overlay, args.launcher_control)) > 1:
        parser.error('Choose one local menu')
    if (args.control_ui_port is not None or local_menu) and not args.gameplay_prototype:
        parser.error('Control options require --gameplay-prototype')
    if args.control_open and args.control_ui_port is None:
        parser.error('--control-open requires --control-ui-port')
    if args.control_vehicle_template and args.control_ui_port is None and not local_menu:
        parser.error('Control vehicle requires a control interface')
    control_vehicle_body = None
    if args.control_vehicle_template:
        try:
            if args.control_vehicle_template.stat().st_size > 65536:
                raise ValueError('Vehicle sample exceeds wire bound')
            control_vehicle_body = args.control_vehicle_template.read_bytes()
            ControlSession(vehicle_template=control_vehicle_body)
        except (OSError, ValueError) as error:
            parser.error(f'Cannot prepare control vehicle: {error}')
    if not 0 <= args.environment_ready_delay <= 30:
        parser.error('--environment-ready-delay must be from 0 to 30 seconds')
    if not 0 <= args.environment_weather_ready_delay <= 30:
        parser.error('--environment-weather-ready-delay must be from 0 to 30 seconds')
    if not 0 <= args.environment_weather_transition <= 600:
        parser.error('--environment-weather-transition must be from 0 to 600 seconds')
    if args.environment_once and args.environment_trigger != 'load':
        parser.error('--environment-once is only valid with --environment-trigger load')
    opening_glider_body=None
    zone_plan=None
    if args.world_random_zones and not (args.world_zone_plan and args.world_client_map):
        parser.error('--world-random-zones requires --world-zone-plan and --world-client-map')
    if args.world_supply_drops and not (args.world_zone_plan and args.world_client_map):
        parser.error('--world-supply-drops requires a zone plan and Thai map')
    if args.world_zone_damage and (args.world_zone_plan is None or not args.gameplay_vitals):
        parser.error('--world-zone-damage requires --world-zone-plan and --gameplay-vitals')
    if args.world_zone_plan is not None:
        if not (args.gameplay_prototype and args.world_populate):
            parser.error('--world-zone-plan requires --gameplay-prototype and --world-populate')
        try:zone_plan=ZonePlan.read(args.world_zone_plan)
        except (OSError,ValueError,TypeError) as error:parser.error(f'Cannot prepare local circle plan: {error}')
    population_surface=None
    bot_profile=None
    if args.world_bot_start_delay < 0:
        parser.error('--world-bot-start-delay must be nonnegative')
    if args.world_bot_squads and (not args.world_bot_ai or args.world_bots<3 or (args.world_bots-3)%4):
        parser.error('--world-bot-squads requires bot AI, three allies and complete enemy squads of four')
    if args.world_survivor_status and not (args.gameplay_prototype and args.gameplay_vitals and args.world_bots):
        parser.error('--world-survivor-status requires prototype, vitals and an explicit local bot roster')
    if args.world_round_result and not (args.gameplay_prototype and args.gameplay_vitals and args.world_bots):
        parser.error('--world-round-result requires prototype, vitals and an explicit local bot roster')
    if args.world_bots:
        if not args.world_populate or args.world_bot_profile is None:
            parser.error('Experimental peers require population and a local basic profile')
        try:
            bot_profile=args.world_bot_profile.read_bytes()
            BotRoster(bot_profile,args.world_bots)
        except (OSError,ValueError,TypeError) as error:
            parser.error(f'Cannot prepare experimental peers: {error}')
    if args.gameplay_doors and not args.gameplay_prototype:
        parser.error('Door replies require --gameplay-prototype')
    if stop_requested.is_set():
        return
    if args.world_populate:
        if not (args.gameplay_prototype and args.gameplay_ground_loot and (args.world_terrain or args.world_client_ground or args.world_client_map)
                and args.control_vehicle_template) or args.gameplay_world_file:
            parser.error('Population requires prototype, ground loot, terrain, Jeep template and a nonpersistent world')
        if args.world_seed is not None and not 0 <= args.world_seed < 2**32:
            parser.error('World seed must be 0..4294967295')
        if not 1<=args.world_loot_clusters<=16:
            parser.error('Loot density must be 1..16 pairs per region')
        if not 1<=args.world_vehicle_clusters<=4:
            parser.error('Vehicle density must be 1..4 per region')
        if sum(bool(value) for value in (args.world_client_ground,args.world_terrain,args.world_client_map)) != 1:
            parser.error('Choose exactly one population ground source')
        if args.world_client_map:
            from offline_client_map import ThaiClientMap
            try:
                population_surface=ThaiClientMap.from_folder(args.world_client_map)
            except (OSError,ValueError,TypeError) as error:
                parser.error(f'Cannot prepare client map placement: {error}')
        elif args.world_client_ground:
            if args.world_terrain is not None:
                parser.error('Choose either client walking survey or verified terrain, not both')
            from offline_ground_survey import GroundSurvey
            population_surface=GroundSurvey()
        else:
            from offline_terrain import TerrainSurface
            try:
                population_surface=TerrainSurface.from_repx(args.world_terrain)
            except (OSError,ValueError,TypeError) as error:
                parser.error(f'Cannot read population terrain: {error}')
    elif args.world_terrain is not None or args.world_client_ground or args.world_client_map:
        parser.error('World terrain requires --world-populate')
    if stop_requested.is_set():
        return
    bot_visibility=None
    if args.world_bot_ai or args.world_throwable_combat:
        if args.world_bot_ai and not args.world_bot_combat:
            parser.error('--world-bot-ai requires --world-bot-combat')
        if args.world_throwable_combat and not (args.gameplay_throwables and args.gameplay_vitals):
            parser.error('--world-throwable-combat requires --gameplay-throwables and --gameplay-vitals')
        occlusion=args.world_bot_occlusion or (args.world_client_map/'RIGIDSTATICINPXSCENE.XML' if args.world_client_map else None)
        if occlusion is None or population_surface is None:
            parser.error('Local combat needs a Thai static scene and population terrain')
        try:
            bot_visibility=StaticVisibility.from_scene(population_surface,occlusion,args.world_collision_archives)
            if args.world_client_map and bot_visibility.assets is not None:
                from offline_indoor_loot import IndoorFloors
                population_surface.indoor_floors=IndoorFloors(bot_visibility,background=True)
        except (OSError,ValueError,TypeError) as error:
            parser.error(f'Cannot prepare local combat visibility: {error}')
    elif args.world_bot_occlusion is not None:
        parser.error('--world-bot-occlusion requires --world-bot-ai or --world-throwable-combat')
    if args.world_collision_archives is not None and bot_visibility is None:
        parser.error('--world-collision-archives requires local bot AI or throwable combat')
    landing_height=None
    if args.gameplay_opening_glider_file is not None:
        if not args.gameplay_opening_airdrop or args.gameplay_landing_terrain is None:
            parser.error('Opening glider requires opening-airdrop and landing-terrain')
        from offline_terrain import TerrainSurface
        try:
            if args.gameplay_opening_glider_file.stat().st_size>65536:
                raise ValueError('Glider spawn exceeds the wire size bound')
            opening_glider_body=args.gameplay_opening_glider_file.read_bytes()
            landing_height=TerrainSurface.from_repx(args.gameplay_landing_terrain).height_at
            OfflineGameplay(vehicle_config=4,auto_board=True,opening_airdrop=True,
                            aircraft_route_speed=2000,auto_exit_after=40,
                            opening_glider_body=opening_glider_body)
        except (OSError,ValueError,TypeError) as error:
            parser.error(f'Cannot prepare opening glider: {error}')
    elif args.gameplay_landing_terrain is not None:
        parser.error('Landing terrain requires the opening glider option')
    if args.gameplay_state_file and not (args.gameplay_prototype and args.gameplay_inventory):
        parser.error('--gameplay-state-file requires --gameplay-prototype and --gameplay-inventory')
    if args.gameplay_inventory_selftest and (not args.gameplay_prototype or not args.gameplay_inventory or args.gameplay_state_file):
        parser.error('Inventory self-test requires the prototype/inventory options and no state file')
    if args.gameplay_arsenal and not args.gameplay_ground_loot:
        parser.error('--gameplay-arsenal requires --gameplay-ground-loot')
    if args.gameplay_scatter_loot and not args.gameplay_ground_loot:
        parser.error('--gameplay-scatter-loot requires --gameplay-ground-loot')
    if args.gameplay_vitals and not args.gameplay_prototype:
        parser.error('--gameplay-vitals requires --gameplay-prototype')
    if args.world_bot_combat and not (args.world_bots and args.gameplay_inventory and args.gameplay_vitals):
        parser.error('--world-bot-combat requires experimental peers, inventory and vitals')
    if args.gameplay_throwables and not (args.gameplay_prototype and args.gameplay_inventory):
        parser.error('--gameplay-throwables requires --gameplay-prototype and --gameplay-inventory')
    if args.gameplay_posture_speeds and not args.gameplay_prototype:
        parser.error('--gameplay-posture-speeds requires --gameplay-prototype')
    if args.self_position_observer and not args.gameplay_prototype:
        parser.error('--self-position-observer requires --gameplay-prototype')
    if args.gameplay_ground_loot and (not args.gameplay_prototype or not args.gameplay_inventory
            or args.gameplay_state_file):
        parser.error('Ground loot requires the prototype/inventory options without an inventory-only profile')
    if args.gameplay_world_file and (not args.gameplay_ground_loot or args.gameplay_state_file or args.gameplay_inventory_selftest):
        parser.error('World persistence requires ground loot and a separate combined profile')
    if args.gameplay_aircraft_route_end and any(abs(x)>=2000000 for x in args.gameplay_aircraft_route_end):
        parser.error('Aircraft route endpoint is outside the validated coordinate bound')
    maximum_speed=5000 if args.gameplay_aircraft_route_end is not None else 2500
    maximum_duration=180 if args.gameplay_aircraft_route_end is not None else 40
    if args.gameplay_opening_airdrop and (not args.gameplay_prototype or args.gameplay_vehicle_config!=4
            or not args.gameplay_auto_seat or not 0<args.gameplay_aircraft_route_speed<=maximum_speed
            or not 3<args.gameplay_auto_exit_seconds<=maximum_duration):
        parser.error('Opening airdrop requires aircraft auto-seat and a bounded route/speed/duration')
    if args.gameplay_state_file:
        try:
            OfflineGameplay(inventory_enabled=True,state_file=args.gameplay_state_file)
        except (OSError,ValueError) as error:
            parser.error(f'Offline inventory profile was preserved; cannot load it: {error}')
    if args.gameplay_world_file:
        try:
            OfflineGameplay(inventory_enabled=True,ground_loot_enabled=True,world_file=args.gameplay_world_file)
        except (OSError,ValueError) as error:
            parser.error(f'Offline world profile was preserved; cannot load it: {error}')
    if args.roster_file and args.world_body_file:
        parser.error('use either --roster-file or --world-body-file, not both')
    world_body = None
    enter_body = args.enter_body_file.read_bytes() if args.enter_body_file else None
    team_body = args.team_body_file.read_bytes() if args.team_body_file else None
    if args.lobby_profile_file and not (args.native_lobby or args.world_wardrobe):
        parser.error('--lobby-profile-file requires --native-lobby or --world-wardrobe')
    if args.native_lobby or args.world_wardrobe:
        try:
            if team_body is None:
                raise ValueError('A native team template is required')
            NativeLobby(team_body, args.lobby_profile_file)
        except (OSError, ValueError, TypeError) as error:
            parser.error(f'Cannot prepare native lobby or wardrobe (profile preserved): {error}')
    ready_body = args.ready_body_file.read_bytes() if args.ready_body_file else None
    match_body = args.match_body_file.read_bytes() if args.match_body_file else None
    team_sync_body = args.team_sync_file.read_bytes() if args.team_sync_file else None
    match_push_body = args.match_push_file.read_bytes() if args.match_push_file else None
    room_start_body = args.room_start_file.read_bytes() if args.room_start_file else None
    native_result_room = native_result_name = None
    if args.world_native_result:
        if not (args.world_round_result and args.native_lobby and room_start_body and len(room_start_body) == 16):
            parser.error('--world-native-result requires the native lobby, round result and Thai room-start template')
        native_result_room = struct.unpack_from('>Q', room_start_body)[0]
        name_size = struct.unpack_from('>I', team_body, 40)[0]
        native_result_name = team_body[44:44 + name_size]
        if not native_result_room:
            parser.error('Native result needs a nonzero match room id')
    match_sync_body = args.match_sync_file.read_bytes() if args.match_sync_file else None
    if args.world_body_file:
        world_body = args.world_body_file.read_bytes()
        if len(world_body) < 26:
            parser.error('world body file is too short for an application envelope')
    character = None
    character_tail = args.world_time_tail_bytes or 18
    if args.character_profile_file is not None:
        if not (args.native_lobby and world_body and args.compact_responses
                and not (args.probe_create_response or args.create_sweep_dir)):
            parser.error('--character-profile-file needs the native lobby, its roster template and compact replies')
        try:
            world_record(world_body, character_tail)
            if struct.unpack_from('>I', team_body, 28)[0] != 1:
                raise ValueError('Expected a one-member local team')
            character = LocalCharacter.load(args.character_profile_file)
        except (OSError, ValueError) as error:
            parser.error(f'Cannot load local character (profile preserved): {error}')
    if args.world_wardrobe:
        if not (args.gameplay_prototype and args.gameplay_inventory and world_body):
            parser.error('--world-wardrobe requires a world body and gameplay inventory')
        try:
            world_with_wardrobe(world_body, ())
        except ValueError as error:
            parser.error(str(error))
    roster = None
    if args.roster_file:
        roster = args.roster_file.read_bytes()
        # Canonical compact frame: BE32 stamp | BE16 0x02EF | BE32 tag whose low
        # half is 0x02EF. Files that are not in this exact form must be passed as
        # a bare body through --world-body-file; rewriting headers was shown to
        # corrupt the body (lobby-default-0.bin is already a compact frame).
        if len(roster) < 10 or roster[4:6] != b'\x02\xef' or roster[8:10] != b'\x02\xef':
            parser.error('roster file is not a compact 0x02EF frame; '
                         'pass the bare body via --world-body-file instead')
    key = bytes.fromhex(args.key_hex)
    if len(key) != 16:
        parser.error('key must contain 16 bytes')
    push_specs = []
    for spec in args.push_after_team:
        message, separator, path = spec.partition(':')
        if not separator or not path:
            parser.error(f'--push-after-team expects MSGID:FILE, got {spec!r}')
        try:
            push_specs.append((int(message, 16), Path(path)))
        except ValueError:
            parser.error(f'--push-after-team message id is not hexadecimal: {spec!r}')
    loaded_push_specs = []
    for spec in args.push_after_load_success:
        message, separator, path = spec.partition(':')
        if not separator or not path:
            parser.error(f'--push-after-load-success expects MSGID:FILE, got {spec!r}')
        try:
            message_id = int(message, 16)
            if not 0 <= message_id <= 0xffff:
                raise ValueError('message id out of range')
        except ValueError:
            parser.error(f'invalid --push-after-load-success message id: {spec!r}')
        loaded_push_specs.append((message_id, Path(path)))
    map_push_specs = []
    for spec in args.push_after_map_load:
        message, separator, path = spec.partition(':')
        if not separator or not path:
            parser.error(f'--push-after-map-load expects MSGID:FILE: {spec!r}')
        try:
            message_id = int(message, 16)
        except ValueError:
            parser.error(f'invalid --push-after-map-load message id: {spec!r}')
        map_push_specs.append((message_id, Path(path)))
    if args.gameplay_random_aircraft_route and not any(mid==0x654b for mid,_ in map_push_specs):
        parser.error('A random aircraft route requires the map-load aircraft spawn')
    glass_panes={}
    door_catalogue={}
    destructible_catalogue={}
    if bot_visibility is not None and bot_visibility.doors is not None:
        door_catalogue={door.entity:door for door,_ in bot_visibility.doors.items}
    if bot_visibility is not None and bot_visibility.glass is not None:
        glass_panes={pane.entity:pane.instance.position for pane,_ in bot_visibility.glass.items}
    if args.world_client_map:
        scene_entities=args.world_client_map/'ENTITYSTATUSINPXSCENE.XML'
        if scene_entities.is_file():
            from offline_glass import read_glass
            glass_panes=read_glass(scene_entities)
            if args.gameplay_doors:
                from offline_dynamic_doors import read_destructibles,read_doors
                door_catalogue={door.entity:door for door in read_doors(scene_entities)}
                destructible_catalogue=read_destructibles(scene_entities)
    elif bot_visibility is not None and bot_visibility.destructibles is not None and args.gameplay_doors:
        destructible_catalogue={item.entity:item for item,_ in bot_visibility.destructibles.items}
    supply_template = None
    if args.world_supply_drops:
        try:
            for mid,path in map_push_specs:
                if mid!=0x654b:
                    continue
                candidate=path.read_bytes()
                if len(candidate)<16 or len(candidate)>65536:
                    continue
                try:
                    supply_crate(candidate,TYPED_VEHICLE_UID,(0,0,0))
                except ValueError:
                    continue
                supply_template=candidate
                break
            if supply_template is None:
                raise ValueError('Expected a config-4 aircraft spawn fixture')
        except (OSError,ValueError) as error:
            parser.error(f'Cannot prepare supply crate: {error}')
    player_push_specs = []
    for spec in args.push_after_player_ready:
        message, separator, path = spec.partition(':')
        try:
            message_id = int(message,16)
            if not separator or not path or not 0<=message_id<=0xffff:
                raise ValueError('invalid spec')
        except ValueError:
            parser.error(f'--push-after-player-ready expects MSGID:FILE: {spec!r}')
        player_push_specs.append((message_id,Path(path)))
    if args.create_body_file and args.create_zeros:
        parser.error('use either --create-body-file or --create-zeros, not both')
    create_body = None
    if args.create_body_file:
        create_body = args.create_body_file.read_bytes()
    elif args.create_zeros:
        create_body = bytes(args.create_zeros)
    root = Path(__file__).resolve().parent.parent
    game_client = args.game_client_dir.resolve() if args.game_client_dir is not None else root / '32838'
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    folder = root / 'recovery' / 'logs' / ('handshake-' + stamp)
    folder.mkdir(parents=True)
    trace_transport=args.trace_transport or not args.launch
    log = ServiceLog(folder / 'server.jsonl', verbose_console=trace_transport)
    def emit(event, **fields):
        record = {'time': datetime.datetime.now().astimezone().isoformat(), 'event': event, **fields}
        log.emit(record)

    def send(writer, command, extension=b'', body=b''):
        packet = frame(command, extension, body)
        writer.write(packet)
        if trace_transport or command!=0:
            emit('sent', command=command, bytes=len(packet))

    def send_application_batch(writer, replies, key):
        packets = [frame(0,body=encrypt(struct.pack('>IHI',1,mid,mid)+body,key)) for mid,body in replies]
        if packets:
            writer.write(b''.join(packets))
            if trace_transport:
                for packet in packets:
                    emit('sent', command=0, bytes=len(packet))

    deadline = time.monotonic() + args.seconds
    with socket.socket() as listener, ExitStack() as resources:
        resources.callback(log.close)
        if args.world_client_map and population_surface is not None:
            population_surface.enable_background_roads()
            resources.callback(population_surface.close)
        if getattr(population_surface,'indoor_floors',None) is not None:
            resources.callback(population_surface.indoor_floors.close)
        if stop_requested.is_set():
            return
        listener.bind(('127.0.0.1', args.port))
        listener.listen(4)
        listener.settimeout(1)
        emit('listening', address=f'127.0.0.1:{args.port}',
             key_status='Unverified test session key')
        observer=client_process=None
        if args.self_position_observer:
            recover_previous(game_client,root/'recovery/private/self-position')
            observer=resources.enter_context(PositionInstallation(game_client,
                root/'recovery/private/self-position'/('session-'+stamp)))
            observer.feed = BufferedPositionFeed(observer.feed)
            resources.callback(observer.feed.close)
            if args.launch and os.name=='nt':
                client_process=ClientExitStatus()
                resources.callback(client_process.close)
            emit('self_position_observer_prepared',output=str(observer.output),
                 scope='Local self-memory reads only; original DataEngine exports forwarded')
        control = ControlHub() if args.control_ui_port is not None or local_menu else None
        mailbox = None
        if local_menu:
            mailbox = IngameMailbox(root / 'recovery/private/ingame-control')
            mailbox.publish(control.snapshot())
        if args.launcher_control:
            resources.enter_context(OverlayProcess(mailbox.directory, hud_only=True))
            emit('launcher_control_started', directory=str(mailbox.directory))
        if args.ingame_overlay:
            resources.enter_context(OverlayProcess(mailbox.directory, start_collapsed=args.ingame_menu_collapsed))
            emit('ingame_overlay_started', directory=str(mailbox.directory), hotkey='F6',
                 scope='Separate Windows overlay attached to the game window; no engine injection')
        if args.ingame_control:
            resources.enter_context(IngameInstallation(game_client, mailbox))
            emit('ingame_menu_prepared', directory=str(mailbox.directory),
                 fallback_command='/lua assert(loadstring(assert(io.open("ROE_OfflineMenu.lua")):read("*a")))()',
                 scope='Loader candidate prepared; native loading/visibility require live evidence')
        if args.control_ui_port is not None:
            panel = resources.enter_context(ControlServer(control, args.control_ui_port))
            emit('control_panel_listening', url=panel.url)
            if args.control_open:
                webbrowser.open(panel.url)
        if args.launch:
            if stop_requested.is_set():
                return
            executable = str(game_client / 'Europa_Client.exe')
            arguments = ['-garena', '-uid=1', '-language=en',
                         f'-server=127.0.0.1:{args.port}']
            arguments.extend(args.client_arg)
            if args.loose_scripts:
                arguments.append('-useallfiles')
            os.startfile(executable, arguments=subprocess.list2cmdline(arguments),
                         cwd=str(game_client))
            emit('shell_launch_requested', arguments=arguments)
        if mailbox is not None:
            mailbox = BufferedMailbox(mailbox, control)
            resources.callback(mailbox.close)
        number = 0
        bot_settings = None
        preferred_hour = args.environment_hour
        while time.monotonic() < deadline and not stop_requested.is_set():
            try:
                connection, _ = listener.accept()
            except socket.timeout:
                continue
            number += 1
            with connection, CaptureFile(folder / f'{number}-received.bin', enabled=trace_transport) as received_raw, \
                    CaptureFile(folder / f'{number}-application.bin', enabled=trace_transport) as application_raw:
                connection.setblocking(False)
                read_timeout=min(45,max(1,deadline-time.monotonic()))
                last_read_progress_at=time.monotonic()
                connection.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
                connection.setsockopt(socket.SOL_SOCKET,socket.SO_SNDBUF,16*1024)
                reader = FrameReader(connection)
                writer = FrameWriter(connection)
                work_counts=dict(packets=0,population=0,control=0,position=0,ai_packets=0)
                max_ai_batch=max_world_batch=0
                last_message_id=None
                mailbox_error=None
                work_started=time.monotonic()
                max_loop_seconds=max_background_seconds=max_dispatch_seconds=0.
                phase_max=dict(position=0.,control=0.,population=0.,landing_loot=0.,world_send=0.,ai=0.,ai_send=0.)
                pending_world = deque()
                pending_landing_loot = deque()
                world_batch_total = 0
                landing_traffic = None
                landing_priority = False
                challenge = os.urandom(16)
                state = 'await_auth'
                loaded_pushes_sent = map_pushes_sent = player_pushes_sent = False
                map_load_count = 0
                cadence = None
                profile = (NativeLobby(team_body, args.lobby_profile_file)
                           if args.native_lobby or args.world_wardrobe else None)
                lobby = profile if args.native_lobby else None
                wardrobe = profile.inventory if args.world_wardrobe else None
                awaiting_character = False
                if character is not None:
                    lobby.set_player_name(character.name)
                lobby_pushes = []
                native_scene = lobby is not None and any(mid == 0x0dcf for mid, _ in push_specs)
                lobby_load_notice = None
                match_scene_sent = False
                aircraft_origin = aircraft_end = None
                gameplay = control_session = bots = combat = population = None
                ai = parcels = blast = zones = match_weather = glass = destructibles = supplies = None
                zone_damage = survivors = round_result = environment = weather = weather_delivery = None
                control_ready_after = None
                posture_delta_sent = False
                player_kills = 0

                def reset_round():
                    nonlocal aircraft_origin, aircraft_end, gameplay, control_session
                    nonlocal bots, combat, population, ai, parcels, blast, zones
                    nonlocal match_weather, glass, destructibles, supplies, zone_damage, survivors, round_result
                    nonlocal environment, weather, weather_delivery
                    nonlocal control_ready_after, posture_delta_sent, player_kills
                    nonlocal loaded_pushes_sent, map_load_count, map_pushes_sent, player_pushes_sent
                    nonlocal cadence, world_batch_total, match_scene_sent
                    nonlocal landing_traffic, landing_priority
                    loaded_pushes_sent = map_pushes_sent = player_pushes_sent = False
                    match_scene_sent = False
                    map_load_count = world_batch_total = 0
                    pending_world.clear()
                    pending_landing_loot.clear()
                    lobby_pushes.clear()
                    cadence = ServiceCadence()
                    landing_traffic = LandingTraffic()
                    landing_priority = False
                    if observer is not None:
                        observer.feed.take()  # Discard the old map's last position.

                    world_seed=args.world_seed if args.world_seed is not None else int.from_bytes(os.urandom(4),'big')
                    aircraft_origin=None
                    aircraft_end=tuple(args.gameplay_aircraft_route_end) if args.gameplay_aircraft_route_end else None
                    aircraft_exit_after=args.gameplay_auto_exit_seconds
                    if args.gameplay_random_aircraft_route:
                        rng=random.Random(f'{world_seed}:aircraft')
                        aircraft_origin,aircraft_end,last_jump=random_aircraft_route(rng,population_surface)
                        aircraft_exit_after=math.dist(aircraft_origin,aircraft_end)*last_jump/args.gameplay_aircraft_route_speed
                        emit('aircraft_route_selected',seed=world_seed,origin=aircraft_origin,endpoint=aircraft_end,
                             exit_after_seconds=round(aircraft_exit_after,2))

                    match_zones=zone_plan
                    if args.world_random_zones:
                        match_zones=zone_plan.randomize(random.Random(f'{world_seed}:zones'),population_surface)
                        emit('zone_plan_selected',seed=world_seed,
                             targets=[dict(x=stage.target.x,y=stage.target.y,radius=stage.target.radius)
                                      for stage in match_zones.stages])
                    environment = (EnvironmentSchedule(preferred_hour,args.environment_ready_delay)
                                   if preferred_hour is not None
                                   and args.environment_trigger == 'player-ready' else None)
                    weather = (WeatherSchedule(args.environment_weather,
                                               args.environment_weather_transition,
                                               args.environment_weather_ready_delay)
                               if args.environment_weather is not None else None)
                    weather_delivery = WeatherDelivery()
                    gameplay = OfflineGameplay(reload_original=args.gameplay_original_reload,reload_seconds=args.gameplay_reload_seconds,vitals_enabled=args.gameplay_vitals,throwables_enabled=args.gameplay_throwables,auto_board=args.gameplay_auto_seat,
                        auto_board_delay=args.gameplay_auto_board_delay,
                        magazine=args.gameplay_starting_magazine,
                        empty_start=args.gameplay_empty_start,
                        inventory_enabled=args.gameplay_inventory,state_file=args.gameplay_state_file,
                        inventory_selftest=args.gameplay_inventory_selftest,
                        ground_loot_enabled=args.gameplay_ground_loot,
                        arsenal_enabled=args.gameplay_arsenal,
                        scatter_loot=args.gameplay_scatter_loot,
                        door_interactions=args.gameplay_doors,
                        world_file=args.gameplay_world_file,
                        opening_airdrop=args.gameplay_opening_airdrop,
                        opening_glider_body=opening_glider_body,landing_height=landing_height,
                        aircraft_route_end=aircraft_end,aircraft_continue_route=args.gameplay_random_aircraft_route,
                        vehicle_config=args.gameplay_vehicle_config,
                        actor_uid=TYPED_ACTOR_UID if args.gameplay_typed_uids else ACTOR_UID,
                        vehicle_uid=TYPED_VEHICLE_UID if args.gameplay_typed_uids else JEEP_UID,
                        initialize_vehicle=args.gameplay_initialize_vehicle,
                        aircraft_route_speed=args.gameplay_aircraft_route_speed,
                        auto_exit_after=aircraft_exit_after) if args.gameplay_prototype else None
                    control_session = ControlSession(gameplay, control_vehicle_body,
                        client_boarding=args.control_client_boarding,
                        exit_visibility=bot_visibility,
                        clock_enabled=args.world_body_file is None or args.world_time_tail_bytes is not None,
                        initial_hour=preferred_hour
                        ) if control or args.world_populate else None
                    squad_mode = args.world_bot_squads and (lobby is None or lobby.in_team)
                    auto_fill = lobby is None or lobby.auto_fill
                    bot_count = args.world_bots
                    if squad_mode and not auto_fill:
                        # Empty player slots leave the enemy four-player teams intact.
                        bot_count = max(4, bot_count - 3)
                    bots=BotRoster(bot_profile,bot_count) if bot_profile is not None else None
                    if squad_mode:
                        from offline_bot_squads import BotSquads
                        squads=BotSquads(gameplay,bots,auto_fill=auto_fill)
                        squads.external_recovery=True
                        if character is not None:squads.player_name=character.name
                        elif native_result_name is not None:squads.player_name=native_result_name
                        elif team_body is not None:
                            length=struct.unpack_from('>I',team_body,40)[0]
                            squads.player_name=team_body[44:44+length]
                        emit('bot_squads_ready',teams=len(set(squads.teams.values())),
                             allies=list(squads.members(gameplay.actor_uid))[1:])
                    combat=BotCombat(gameplay,bots,bot_visibility) if args.world_bot_combat else None
                    population = WorldPopulation(control_session,population_surface,world_seed,bots=bots,
                        clusters=args.world_loot_clusters,vehicle_clusters=args.world_vehicle_clusters,
                        extra_items=args.world_extra_items,bot_start_delay=args.world_bot_start_delay) if args.world_populate else None
                    if population is not None and population.insertion is not None:
                        population.insertion.staged=observer is not None
                    ai=BotAI(gameplay,bots,population,bot_visibility,mode=args.world_bot_mode) if args.world_bot_ai else None
                    parcels = (BotParcels(gameplay,bots,ai) if ai is not None else
                               WorldParcels(gameplay) if supply_template is not None else None)
                    if ai is not None:
                        bots.death_parcel = parcels.drop
                        if bot_settings is not None:
                            ai.bullet_damage,ai.rival_damage,ai.accuracy=bot_settings
                    if control_session is not None:control_session.bot_ai=ai
                    if control_session is not None and combat is not None:
                        from offline_vehicle_impacts import VehicleImpacts
                        control_session.vehicle_impacts=VehicleImpacts(gameplay,bots,bot_visibility)
                    blast=BlastCombat(gameplay,bots,bot_visibility) if args.world_throwable_combat else None
                    zones=ZoneSchedule(gameplay,population_surface,match_zones) if match_zones is not None else None
                    match_weather=MatchWeather(world_seed,args.environment_weather or 2) if args.world_random_zones else None
                    if glass_panes:
                        from offline_glass import GlassState
                        glass=GlassState(glass_panes)
                    else:glass=None
                    supplies = (SupplyDrops(gameplay,zones,parcels,supply_template,world_seed,bot_visibility)
                                if supply_template is not None else None)
                    if combat is not None:
                        combat.bullet_cover=BulletCover(gameplay,control_session,supplies)
                        if ai is not None:ai.bullet_cover=combat.bullet_cover
                    if control_session is not None:
                        control_session.zones=zones
                        control_session.supplies=supplies
                    if bots is not None:bots.zones=zones
                    player_kills=0
                    if bots is not None and native_result_name is not None:
                        def native_bot_death(uid,killer,weapon,headshot):
                            nonlocal player_kills
                            if weapon is None:return []
                            if killer == gameplay.actor_uid:
                                killer_name = (character.name if character is not None else native_result_name).rstrip(b'\0')
                            elif killer in bots.actors:
                                killer_name = bots.name_for(killer).encode('ascii')
                            else:
                                killer_name = b''
                            notices=[room_kill_broadcast(killer or 0,killer_name,uid,bots.name_for(uid).encode('ascii'),
                                                         weapon,survivor_count(gameplay,bots),headshot=headshot,
                                                         vehicle_impact=weapon in LAND_VEHICLES)]
                            if killer==gameplay.actor_uid:
                                player_kills+=1
                                notices.append(actor_kill_count(gameplay.actor_uid,player_kills))
                            return notices
                        bots.death_notice=native_bot_death
                    if args.world_zone_damage:
                        from offline_zone_damage import ZoneDamage
                        zone_damage=ZoneDamage(zones,bots,control_session)
                    else:zone_damage=None
                    survivors=SurvivorStatus(gameplay,bots) if args.world_survivor_status else None
                    if args.world_round_result:
                        from offline_round_result import LocalRoundResult
                        round_result=LocalRoundResult(gameplay,bots)
                        if control_session is not None and not args.world_native_result:
                            control_session.round_result=round_result
                    else:round_result=None
                    if gameplay is not None:
                        gameplay.doors.catalogue=door_catalogue
                    if bot_visibility is not None and bot_visibility.doors is not None:
                        bot_visibility.doors.states=gameplay.doors.states
                        bot_visibility.doors.health=gameplay.doors.health
                        bot_visibility.doors.destroyed=gameplay.doors.destroyed
                        emit('world_door_collision_ready',doors=len(bot_visibility.doors.items),
                             unmatched=bot_visibility.doors.fallback,destructible=sum(bool(d.parts) for d in door_catalogue.values()))
                    if bot_visibility is not None and bot_visibility.glass is not None and glass is not None:
                        bot_visibility.glass.destroyed=glass.broken
                    if destructible_catalogue:
                        from offline_doors import SceneDamageState
                        destructibles=SceneDamageState(destructible_catalogue)
                        if bot_visibility is not None and bot_visibility.destructibles is not None:
                            bot_visibility.destructibles.health=destructibles.health
                            bot_visibility.destructibles.destroyed=destructibles.destroyed
                            emit('world_destructible_collision_ready',objects=len(bot_visibility.destructibles.items),
                                 unmatched=bot_visibility.destructibles.fallback)
                    if (args.gameplay_doors and combat is not None and bot_visibility is not None
                            and (bot_visibility.doors is not None or bot_visibility.glass is not None
                                 or bot_visibility.destructibles is not None)):
                        from offline_glass import SceneShotDamage
                        combat.scene_damage=SceneShotDamage(bot_visibility,gameplay.doors,glass,destructibles)
                    if bot_visibility is not None and bot_visibility.assets is not None:
                        emit('world_collision_ready',**bot_visibility.assets.summary,
                             scope='Owned source primitives; unmatched static shapes use conservative bounds')
                    if population is not None:
                        emit('world_population_ready',seed=world_seed,door_replies=args.gameplay_doors,
                             experimental_peers=args.world_bots,scope='Synthetic finite scenario, not original AI/collision')
                    control_ready_after = None
                    posture_delta_sent=False
                    if control is not None:
                        control.disconnect()
                    if gameplay is not None and gameplay.inventory is not None:
                        emit('gameplay_inventory_ready',magazine=gameplay.magazine,reserve=gameplay.reserve,
                             weapon_slot=gameplay.inventory.weapon_slot(),entries=len(gameplay.inventory.items),
                             restored=bool((args.gameplay_world_file and args.gameplay_world_file.exists())
                                           or (args.gameplay_state_file and args.gameplay_state_file.exists())),
                             world_profile=str(args.gameplay_world_file) if args.gameplay_world_file else None,
                             ground_stacks=len(gameplay.ground_loot.stacks) if gameplay.ground_loot else None)
                reset_round()

                def scene_push_body(message_id, path):
                    body = path.read_bytes()
                    if message_id == 0x6ef7 and character is not None:
                        body = character.room_body(body, struct.unpack_from('>Q', world_body, 12)[0])
                    if message_id == 0x0dcf:
                        if aircraft_origin is not None:
                            body = aircraft_scene_at_origin(body, aircraft_origin)
                            emit('aircraft_scene_origin_sent',position=aircraft_origin)
                        if character is not None:
                            body = character.scene_body(body, struct.unpack_from('>Q', world_body, 12)[0])
                        if gameplay is not None and gameplay.vitals_enabled:
                            body = scene_with_vitals(body,gameplay.actor_uid,current=gameplay.vitals.current,
                                                     maximum=gameplay.vitals.maximum)
                    return body

                def send_gameplay_timers():
                    was_seated=gameplay.seated
                    replies=gameplay.tick()
                    if control is not None and gameplay.seated!=was_seated:
                        control.update(seated=gameplay.seated)
                    send_application_batch(writer,replies,key)
                    for response_id,response_body in replies:
                        emit('gameplay_timer_response_sent',message_id=response_id,
                             body_bytes=len(response_body),seated=gameplay.seated,
                             diagnostic=('initial life state' if response_id==0x1069
                                         else 'inventory self-test' if response_id in (0x3e82,0x3e81,0x4a0)
                                         else 'aircraft route update' if response_id==0x6563
                                         else 'opening route notice' if response_id==0x4a6
                                         else 'automatic boarding' if response_id==0x6542
                                         else 'jump enabled' if response_id==0x6565
                                         else 'glider spawn' if response_id==0x654b else 'automatic exit'),
                             vehicle_position=gameplay.vehicle_position,
                             inventory_stage=gameplay.inventory_test_stage,
                             deployment_phase=gameplay.deployment_phase)
                def send_weather(packet):
                    outgoing = weather_delivery.request(packet, time.monotonic())
                    if outgoing is not None:
                        send_application_batch(writer, [outgoing], key)
                        if outgoing != packet:
                            _, preset, _, _ = struct.unpack('>4I', packet[1])
                            emit('weather_audio_reset', target_weather_id=preset)

                def send_environment_timers():
                    if lobby is not None and not loaded_pushes_sent:return
                    if environment is None:
                        packet=None
                    else:
                        packet=environment.take()
                    if packet is not None:
                        clock_id,clock_body=packet
                        response=struct.pack('>IHI',1,clock_id,clock_id)+clock_body
                        send(writer,0,body=encrypt(response,key))
                        if control_session is not None:
                            control_session.hour=environment.hour
                            control_session.clock_synced=True
                        emit('environment_clock_sent',message_id=clock_id,
                             hour=environment.hour,trigger='player-ready',
                             ready_delay=args.environment_ready_delay,
                             position_reports=environment.position_reports,
                             timestamp=struct.unpack_from('>I',clock_body,4)[0])
                        if (weather is None and match_weather is not None
                                and (control_session is None or control_session.weather_id is None)):
                            w_id, w_body = environment_weather(match_weather.current, 0)
                            send_weather((w_id, w_body))
                            if control_session is not None:
                                control_session.weather_id = match_weather.current
                            emit('environment_weather_sent', message_id=w_id,
                                 weather_id=match_weather.current, transition_seconds=0, mode=0,
                                 trigger='clock-sync', ready_delay=args.environment_ready_delay,
                                 position_reports=environment.position_reports)
                    if weather is None:
                        weather_packet=None
                    else:
                        weather_packet=weather.take()
                    if weather_packet is not None:
                        weather_id,weather_body=weather_packet
                        send_weather(weather_packet)
                        _,preset,transition,mode=struct.unpack('>4I',weather_body)
                        emit('environment_weather_sent',message_id=weather_id,
                             weather_id=preset,transition_seconds=transition,mode=mode,
                             trigger='player-ready',
                             ready_delay=args.environment_weather_ready_delay,
                             position_reports=weather.position_reports)
                def send_control_commands():
                    nonlocal bot_settings, preferred_hour, mailbox_error
                    if control is None:
                        return
                    snapshot = control_session.snapshot()
                    snapshot['connected'] = state == 'transport_ready'
                    snapshot['ready'] = bool(snapshot['connected'] and snapshot['ready']
                                             and control_ready_after is not None
                                             and time.monotonic() >= control_ready_after)
                    control.update(**snapshot)
                    if mailbox is not None:
                        error = mailbox.status_error()
                        if error != mailbox_error:
                            if error is None:
                                emit('control_mailbox_recovered')
                            else:
                                emit('control_mailbox_error',reason=error)
                            mailbox_error = error
                    if not snapshot['connected']:
                        if mailbox is not None:
                            mailbox.publish(control.snapshot())
                        return
                    for _ in range(4):
                        item = control.take()
                        if item is None:
                            break
                        if not snapshot['ready'] and item['action'] not in PRE_MATCH_CONTROLS:
                            control.finish(item['id'], 'failed', '等待游戏进入地图后再操作')
                            emit('control_command_failed', action=item['action'], reason='等待游戏进入地图后再操作')
                            continue
                        try:
                            replies, description = control_session.execute(item)
                            for response_id, response_body in replies:
                                if response_id == 0x4817:
                                    send_weather((response_id, response_body))
                                    continue
                                response = struct.pack('>IHI', 1, response_id, response_id) + response_body
                                send(writer, 0, body=encrypt(response, key))
                            if item['action'] == 'weather' and weather is not None:
                                weather.sent = True
                            if item['action'] == 'time':
                                preferred_hour = item['hour']
                                if replies:
                                    if environment is not None:environment.sent = True
                                    _, clock_body = replies[0]
                                    hour,timestamp=struct.unpack('>II',clock_body)
                                    emit('environment_clock_sent',message_id=0x4816,hour=hour,
                                         timestamp=timestamp,trigger='control')
                                    if (weather is None and match_weather is not None
                                            and control_session.weather_id is None):
                                        w_id, w_body = environment_weather(match_weather.current, 0)
                                        send_weather((w_id, w_body))
                                        control_session.weather_id = match_weather.current
                                        emit('environment_weather_sent', message_id=w_id,
                                             weather_id=match_weather.current, transition_seconds=0, mode=0,
                                             trigger='clock-sync')
                                elif environment is not None and not environment.sent:
                                    environment.hour = item['hour']
                            if item['action'] == 'bot_settings':
                                bot_settings=ai.bullet_damage,ai.rival_damage,ai.accuracy
                            if item['action']=='weather' and match_weather is not None:
                                match_weather.manual(time.monotonic(),item['weather_id'],item['transition'])
                            control.finish(item['id'], 'sent', description)
                            emit('control_command_sent', action=item['action'], replies=len(replies),
                                 actor_position=gameplay.player_position)
                        except (ValueError, OSError) as error:
                            control.finish(item['id'], 'failed', str(error))
                            emit('control_command_failed', action=item['action'], reason=str(error))
                    updated = control_session.snapshot()
                    updated['connected'] = snapshot['connected']
                    updated['ready'] = bool(snapshot['connected'] and updated['ready']
                                            and control_ready_after is not None
                                            and time.monotonic() >= control_ready_after)
                    control.update(**updated)
                    if mailbox is not None:
                        mailbox.publish(control.snapshot())
                try:
                    while time.monotonic() < deadline and not stop_requested.is_set():
                        writer.flush()
                        if state == 'transport_ready' and lobby_pushes and time.monotonic() >= lobby_pushes[0][0]:
                            _, push_id, push_path = lobby_pushes.pop(0)
                            push_body = scene_push_body(push_id,push_path)
                            if len(push_body) > 65536:
                                raise ValueError('Lobby start push exceeds the wire bound')
                            response = struct.pack('>IHI', 1, push_id, push_id) + push_body
                            send(writer, 0, body=encrypt(response, key))
                            if push_id == 0x6ef7 and len(push_body) >= 8:
                                lobby.room_id = struct.unpack_from('>Q', push_body)[0]
                            if push_id == 0x0dcf:
                                match_scene_sent = True
                            emit('lobby_start_push_sent', message_id=push_id, body_bytes=len(push_body), source=str(push_path))
                        loop_started=time.monotonic()
                        loop_measured=time.perf_counter()
                        background_deadline=loop_measured+ServiceCadence.BACKGROUND_SECONDS
                        world_turn = True
                        if loaded_pushes_sent and (population is not None or ai is not None):
                            incoming = reader.pending or bool(select.select([connection], [], [], 0)[0])
                            world_turn = cadence.background_ready(incoming, loop_started)
                        if cadence.due('statistics'):
                            if client_process is not None and (exited:=client_process.take()) is not None:
                                emit('client_process_exit',**exited)
                            emit('service_loop_statistics',elapsed_seconds=round(loop_started-work_started,3),
                                 max_loop_ms=round(max_loop_seconds*1000,3),
                                 max_background_ms=round(max_background_seconds*1000,3),
                                 max_dispatch_ms=round(max_dispatch_seconds*1000,3),
                                 pending_send_bytes=writer.size,
                                 max_ai_batch=max_ai_batch,max_world_batch=max_world_batch,
                                 dropped_diagnostics=log.dropped,
                                 dropped_capture_blocks=received_raw.dropped+application_raw.dropped,
                                 phases_ms={k:round(v*1000,3) for k,v in phase_max.items()},**work_counts)
                            max_loop_seconds=max_background_seconds=max_dispatch_seconds=0.
                            max_ai_batch=max_world_batch=0
                            phase_max=dict.fromkeys(phase_max,0.)
                        if (observer is not None and gameplay is not None and loaded_pushes_sent
                                and cadence.due('position')):
                            work_counts['position']+=1
                            phase_started=time.monotonic()
                            gameplay.require_self_position_for_drop=True
                            current_position=observer.feed.take()
                            if current_position is not None and gameplay.accept_self_position(current_position):
                                if client_process is not None:
                                    client_process.attach(observer.feed.pid)
                                if time.monotonic()-getattr(observer,'last_report',0)>=1:
                                    emit('self_position_updated',position=current_position,
                                         sequence=observer.feed.sequence,client_pid=observer.feed.pid)
                                    observer.last_report=time.monotonic()
                            phase_max['position']=max(phase_max['position'],time.monotonic()-phase_started)
                        defer_distant = False
                        if population is not None and loaded_pushes_sent:
                            now = time.monotonic()
                            previous_touchdown = landing_traffic.touched_at
                            priority = landing_traffic.update(gameplay,population.terrain,now)
                            if previous_touchdown is None and landing_traffic.touched_at is not None:
                                emit('landing_touchdown',position=gameplay.self_position)
                            if priority != landing_priority:
                                landing_priority = priority
                                emit('landing_traffic',prioritized=priority,position=gameplay.player_position)
                            if population.insertion is not None and population.insertion.staged:
                                defer_distant = landing_traffic.defer_distant(now,gameplay.aircraft_exit_at)
                                population.insertion.defer_distant = defer_distant
                        settling_landing = defer_distant and landing_traffic.touched_at is not None
                        pace_landing_world = landing_priority or settling_landing
                        sent_landing_loot = False
                        if (landing_priority and landing_traffic.loot_position is not None
                                and world_turn and not pending_landing_loot and not writer.pending
                                and cadence.background_due('landing_loot',background_deadline)):
                            phase_started=time.perf_counter()
                            pending_landing_loot.extend(population.landing_loot(
                                landing_traffic.loot_position,time.monotonic()))
                            phase_max['landing_loot']=max(phase_max['landing_loot'],time.perf_counter()-phase_started)
                        if (pending_landing_loot and world_turn and not writer.pending
                                and cadence.background_due('world_send',background_deadline)
                                and select.select([], [connection], [], 0)[1]):
                            loot_batch = [pending_landing_loot.popleft()
                                          for _ in range(min(LandingTraffic.NEAR_LOOT_BATCH,len(pending_landing_loot)))]
                            send_application_batch(writer,loot_batch,key)
                            sent_landing_loot = True
                            emit('landing_loot_sent',messages=len(loot_batch))
                        if cadence.due('control'):
                            work_counts['control']+=1
                            phase_started=time.monotonic()
                            send_control_commands()
                            phase_max['control']=max(phase_max['control'],time.monotonic()-phase_started)
                        if (zones is not None and state=='transport_ready' and loaded_pushes_sent
                                and cadence.due('zones')):
                            zone_replies = zones.tick()
                            send_application_batch(writer,zone_replies,key)
                            for response_id,_ in zone_replies:
                                emit('local_zone_state_sent',message_id=response_id,**zones.last_event)
                            if match_weather is not None and gameplay.vitals.current:
                                change=match_weather.tick(time.monotonic(),zones.started)
                                if change is not None:
                                    send_weather(change)
                                    if control_session is not None:
                                        control_session.weather_id=match_weather.current
                                    emit('match_weather_changed',weather_id=match_weather.current,
                                         transition_seconds=match_weather.TRANSITION)
                            if zone_damage is not None:
                                send_application_batch(writer,zone_damage.tick(),key)
                                for event in zone_damage.events:
                                    emit('local_zone_damage',**event)
                            if supplies is not None:
                                send_application_batch(writer,supplies.tick(time.monotonic()),key)
                                if supplies.last_event is not None:
                                    emit('local_supply_drop',**supplies.last_event)
                        if combat is not None and state=='transport_ready' and loaded_pushes_sent and cadence.due('combat'):
                            send_application_batch(writer,combat.tick(),key)
                            for event in combat.tick_events:
                                emit('bot_combat',**event)
                        if (bots is not None and bots.squads is not None and state=='transport_ready'
                                and loaded_pushes_sent and cadence.due('recovery')):
                            send_application_batch(writer,bots.squads.recovery_tick(time.monotonic()),key)
                            for event in bots.squads.recovery_events:
                                emit('squad_recovery',**event)
                        if (ai is not None and state=='transport_ready' and loaded_pushes_sent and world_turn
                                and not sent_landing_loot
                                and not writer.pending
                                and cadence.background_due('ai',background_deadline,
                                                           interval=.22 if pace_landing_world else None)
                                and select.select([], [connection], [], 0)[1]):
                            phase_started=time.perf_counter()
                            now=time.monotonic()
                            clock_packet=ai.sync_motion_clock(now)
                            replies=[clock_packet] if clock_packet is not None else []
                            events = []
                            if not pending_world:
                                replies.extend(ai.tick(now,quiet=landing_priority or defer_distant,
                                                       settling=pace_landing_world))
                                events = ai.events
                            phase_max['ai']=max(phase_max['ai'],time.perf_counter()-phase_started)
                            phase_started=time.perf_counter()
                            send_application_batch(writer,replies,key)
                            work_counts['ai_packets']+=len(replies)
                            max_ai_batch=max(max_ai_batch,len(replies))
                            if trace_transport:
                                for response_id,response_body in replies:
                                    emit('bot_ai_response_sent',message_id=response_id,body_bytes=len(response_body))
                            for event in events:
                                emit('bot_ai',**event)
                            phase_max['ai_send']=max(phase_max['ai_send'],time.perf_counter()-phase_started)
                        if (population is not None and state == 'transport_ready' and loaded_pushes_sent
                                and world_turn and not pending_world and not writer.pending
                                and cadence.background_due('population',background_deadline)):
                            work_counts['population']+=1
                            phase_started=time.perf_counter()
                            if landing_priority:
                                packets=population.tick_landing_peers(time.monotonic())
                            elif settling_landing:
                                packets=population.tick(settling=True)
                            else:
                                packets=population.tick()
                            pending_world.extend(packets)
                            world_batch_total = len(pending_world)
                            phase_max['population']=max(phase_max['population'],time.perf_counter()-phase_started)
                        if (pending_world and world_turn and not writer.pending
                                and cadence.background_due('world_send',background_deadline,
                                                           interval=LandingTraffic.INTERVAL if pace_landing_world else None)
                                and select.select([], [connection], [], 0)[1]):
                            phase_started=time.perf_counter()
                            if pace_landing_world:
                                replies = landing_traffic.world_batch(pending_world,gameplay.ground_loot.stacks,
                                                                      gameplay.self_position or gameplay.player_position)
                            else:
                                replies = [pending_world.popleft() for _ in range(min(WORLD_SEND_BATCH,len(pending_world)))]
                            send_application_batch(writer,replies,key)
                            max_world_batch=max(max_world_batch,len(replies))
                            if not pending_world and world_batch_total:
                                emit('world_population_sent',messages=world_batch_total,
                                     actor_position=gameplay.player_position,cells=len(population.visited),
                                     ground_items=len(gameplay.ground_loot.stacks),vehicles=population.auto_vehicles,
                                     peers=len(bots.actors) if bots is not None else 0,
                                     active_peers=sum(1 for _ in bots.active_actors()) if bots is not None else 0)
                            phase_max['world_send']=max(phase_max['world_send'],time.perf_counter()-phase_started)
                        if survivors is not None and state=='transport_ready' and loaded_pushes_sent and not pending_world:
                            for response_id,response_body in survivors.tick():
                                response=struct.pack('>IHI',1,response_id,response_id)+response_body
                                send(writer,0,body=encrypt(response,key))
                                emit('local_survivor_status_sent',count=survivors.last_count,
                                     scope='Local player and surviving bots, including those outside client interest')
                        if (round_result is not None and state=='transport_ready'
                                and loaded_pushes_sent and round_result.tick()):
                            if args.world_native_result:
                                killer = next((event['shooter_uid'] for event in ai.events
                                               if event.get('action') == 'player_hit' and event.get('current') == 0), 0) if ai else 0
                                killer_name = b''
                                if killer in bots.actors:
                                    profile = bots.profile_for(killer)
                                    name_size = struct.unpack_from('>I', profile, 16)[0]
                                    killer_name = profile[20:20 + name_size - 1]
                                for response_id, response_body in round_result.native_messages(
                                        native_result_room, character.name if character is not None else native_result_name,
                                        kills=player_kills,
                                        killer_uid=killer, killer_name=killer_name):
                                    response = struct.pack('>IHI',1,response_id,response_id)+response_body
                                    send(writer,0,body=encrypt(response,key))
                                    emit('native_round_result_sent',message_id=response_id,body_bytes=len(response_body))
                            emit('local_round_result',result=round_result.state,
                                 placement=round_result.placement,participants=round_result.size,kills=player_kills,
                                 scope='Native Thai outcome' if args.world_native_result else 'Local overlay')
                            send_control_commands()
                        # Advance timers even when the client is continuously
                        # sending; boarding/jump/reload must not wait for quiet.
                        # Poll only complete frames. A split TCP packet cannot
                        # hold up subsequent game timers while its tail arrives.
                        gameplay_timers=(gameplay is not None and loaded_pushes_sent
                                         and state=='transport_ready')
                        if gameplay_timers:
                            send_gameplay_timers()
                        if (gameplay_timers and args.gameplay_posture_speeds
                                and gameplay.actor_ready and not posture_delta_sent):
                            payload=posture_speed_delta()
                            response=struct.pack('>IHI',1,0x516,0x516)+payload
                            send(writer,0,body=encrypt(response,key))
                            posture_delta_sent=True
                            emit('posture_speed_delta_sent',crouch_cm_per_second=CROUCH_CM_PER_SECOND,
                                 prone_cm_per_second=PRONE_CM_PER_SECOND,
                                 downed_cm_per_second=DOWNED_CM_PER_SECOND,
                                 records=struct.unpack_from('>H',payload)[0],
                                 scope='Offline posture calibration; not recovered server defaults')
                        environment_schedules=tuple(schedule for schedule in (environment,weather)
                                                    if schedule is not None
                                                    and schedule.armed_at is not None
                                                    and not schedule.sent)
                        environment_timer=bool(environment_schedules and state=='transport_ready')
                        if state == 'transport_ready' and weather_delivery.due_at is not None:
                            deferred_weather = weather_delivery.take(time.monotonic())
                            if deferred_weather is not None:
                                send_application_batch(writer, [deferred_weather], key)
                                _, preset, transition, _ = struct.unpack('>4I', deferred_weather[1])
                                emit('weather_after_audio_reset', weather_id=preset,
                                     transition_seconds=transition)
                        max_background_seconds=max(max_background_seconds,time.perf_counter()-loop_measured)
                        if not reader.pending:
                            if ((reader.partial or state!='transport_ready')
                                    and time.monotonic()-last_read_progress_at>=read_timeout):
                                raise TimeoutError('Client did not finish sending a TPDU frame')
                            wait=min(.25,max(0,deadline-time.monotonic()))
                            if pending_world or pending_landing_loot:
                                wait=min(wait,ServiceCadence.INTERVALS['world_send'])
                            elif ai is not None and loaded_pushes_sent and not writer.pending:
                                wait=min(wait,ServiceCadence.INTERVALS['ai'])
                            if combat is not None and combat.has_pending_shot():
                                wait=min(wait,ServiceCadence.INTERVALS['combat'])
                            if environment_timer:
                                wait=min(wait,max(0,min(schedule.armed_at
                                                      for schedule in environment_schedules)
                                                   - time.monotonic()))
                            if weather_delivery.due_at is not None:
                                wait=min(wait,max(0,weather_delivery.due_at-time.monotonic()))
                            readable,writable,_=select.select([connection],[connection] if writer.pending else [],[],wait)
                            if stop_requested.is_set():
                                break
                            if not readable:
                                if writable:
                                    continue
                                if gameplay_timers:
                                    send_gameplay_timers()
                                send_environment_timers()
                                continue
                        progress=reader.progress
                        incoming_frame=reader.poll()
                        if reader.progress!=progress or incoming_frame is not None:
                            last_read_progress_at=time.monotonic()
                        if incoming_frame is None:
                            continue
                        command, extension, body, encrypted_length, packet = incoming_frame
                        dispatch_started=time.perf_counter()
                        received_raw.write(packet)
                        work_counts['packets']+=1
                        if trace_transport or command!=0:
                            emit('received', connection=number, command=command, bytes=len(packet), state=state)
                        if command == 3 and state == 'await_auth':
                            info = auth_info(extension)
                            emit('auth_header', **info)
                            if info['uid'] != 1 or info['encryption_method'] != 3:
                                raise ValueError('Only the synthetic uid=1 AES test client is accepted')
                            payload = encrypt(challenge, key)
                            send(writer, 8, bytes([len(payload)]) + payload)
                            state = 'await_synack'
                        elif command == 9 and state == 'await_synack':
                            if not extension or extension[0] != len(extension) - 1:
                                raise ValueError('Invalid SYNACK length')
                            returned = decrypt(extension[1:], key)
                            if returned != challenge:
                                raise ValueError('SYNACK challenge mismatch')
                            emit('handshake_challenge_verified')
                            identity = encrypt(struct.pack('>I', 1) + bytes(16), key)
                            send(writer, 4, struct.pack('>I', len(identity)) + identity)
                            new_key = bytes(16)
                            wrapped = encrypt(new_key, key)
                            send(writer, 1, struct.pack('>HH', 0, len(wrapped)) + wrapped)
                            key = new_key
                            state = 'transport_ready'
                            send_control_commands()
                        elif command == 0 and state == 'transport_ready':
                            plain = decrypt(body, key)
                            if len(plain) < encrypted_length:
                                raise ValueError('Decrypted body is shorter than its header')
                            application = plain[encrypted_length:]
                            application_raw.write(application)
                            message_id = struct.unpack_from('>H', application, 4)[0] if len(application) >= 6 else None
                            last_message_id=message_id
                            request_body = application[26:]
                            if trace_transport or message_id not in (0x29,0x2a,0x2f,0x3783,0x6549):
                                emit('application_message', bytes=len(application), message_id=message_id)
                            if args.character_profile_file is not None:
                                if message_id == 0x02f9:
                                    if awaiting_character and character is None:
                                        template = (world_with_wardrobe(world_body, wardrobe.worn_clothes())
                                                    if wardrobe is not None else world_body)
                                        try:
                                            submitted = LocalCharacter.from_submission(application)
                                            record = submitted.actor_record(template, character_tail)
                                            submitted.save(args.character_profile_file)
                                        except (OSError, ValueError) as error:
                                            record = world_record(template, character_tail)[0]
                                            send_application_batch(writer, [(0x0303, struct.pack('>I', 1) + record + bytes(8))], key)
                                            emit('local_character_creation_rejected', reason=str(error))
                                        else:
                                            character = submitted
                                            awaiting_character = False
                                            lobby.set_player_name(character.name)
                                            send_application_batch(writer, [(0x0303, bytes(4) + record + bytes(8))], key)
                                            emit('local_character_saved')
                                            # The initial roster was deliberately empty so the client
                                            # would show creation. Refresh it now, otherwise the
                                            # client keeps the default male avatar for this session.
                                            character_world = character.world_body(template, character_tail)
                                            if args.world_time_tail_bytes is not None:
                                                character_world = synchronize_lobby_clock(
                                                    character_world, args.world_time_tail_bytes)
                                            send_application_batch(writer, [(0x02EF, character_world)], key)
                                            emit('world_body_response_sent',
                                                 body_bytes=len(character_world),
                                                 body_sha256=hashlib.sha256(character_world).hexdigest(),
                                                 source='local character creation')
                                    continue
                                if character is None and message_id not in (0x02e4, 0x02f0):
                                    continue
                            # Both observed quit-to-lobby flows send 02DD with
                            # the return flag 2. Closing the client uses 0.
                            active_exit = (message_id == 0x02dd and
                                           request_body == struct.pack('>QII', 2, 0, 0))
                            result_exit = (message_id == 0x702f and len(request_body) == 1
                                           and round_result is not None and round_result.state in ('won', 'lost'))
                            if lobby is not None and lobby.start_requested and (active_exit or result_exit):
                                reset_round()
                                lobby.return_to_lobby()
                                emit('native_lobby_round_reset', reason='leave_match' if active_exit else 'result_closed')
                            if (lobby is not None and message_id == 0x6e2b and len(request_body) == 1
                                    and not loaded_pushes_sent and not match_scene_sent):
                                if lobby.start_requested:
                                    reset_round()
                                    lobby.return_to_lobby()
                                lobby_replies = [MATCH_CANCELLED]
                            else:
                                lobby_replies = lobby.handle(message_id, request_body) if lobby is not None else None
                            if (native_scene and message_id == 0x0dcd and len(request_body) == 4
                                    and lobby_load_notice is None and lobby.team_panel_sent
                                    and lobby.in_team and not lobby.start_requested):
                                # The first team query precedes the local avatar's
                                # scene. Refresh the panel once its leader can be
                                # identified, enabling the native fill checkbox.
                                lobby_replies = [(0x7025, lobby.team_body()[4:])]
                            if lobby_replies is not None:
                                for response_id, response_body in lobby_replies:
                                    response = struct.pack('>IHI', 1, response_id, response_id) + response_body
                                    send(writer, 0, body=encrypt(response, key))
                                    emit('native_lobby_response_sent', request_id=message_id, message_id=response_id,
                                         body_bytes=len(response_body), mode=lobby.mode)
                            if lobby is not None:
                                match_mode = lobby.request_start(message_id, application[26:])
                                if match_mode is not None:
                                    # Mode is selected in the original lobby.
                                    # Build this match from that selection, not
                                    # the mode saved when the connection opened.
                                    if args.world_bot_squads:reset_round()
                                    started = time.monotonic()
                                    lobby_pushes = [(started + index * args.push_delay, mid, path)
                                                    for index, (mid, path) in enumerate(push_specs)]
                                    emit('native_lobby_start_requested', mode=lobby.mode, trigger=message_id,
                                         match_mode=match_mode, pushes=len(lobby_pushes))
                            if gameplay is not None and message_id==0x11e9 and combat is None:
                                hit=character_hit(application[26:])
                                if hit is None:
                                    emit('character_hit_report_rejected',body_bytes=len(application[26:]))
                                else:
                                    emit('character_hit_report',sequence=hit.sequence,
                                         target_uid=hit.target_uid,impact=hit.impact,
                                         ray_origin=hit.shooter_position,muzzle=hit.muzzle_position,
                                         shot_serial=hit.shot_serial,part=hit.part,
                                         damage_applied=False)
                            if args.gameplay_motion_ack and gameplay is not None and loaded_pushes_sent and message_id == 0x002a:
                                motion = actor_motion(application[26:])
                                if motion is not None and motion[1] is not None:
                                    position, sequence = motion
                                    response = struct.pack('>IHI', 1, 0x0036, 0x0036) + struct.pack('>I', sequence)
                                    send(writer, 0, body=encrypt(response, key))
                                    emit('actor_motion_ack_sent', sequence=sequence, position=position)
                            if message_id == 0x002a and loaded_pushes_sent and not player_pushes_sent:
                                player_pushes_sent = True
                                for push_id,push_path in player_push_specs:
                                    push_body=push_path.read_bytes()
                                    if gameplay is not None and gameplay.inventory is not None and push_id==0x05fb:
                                        clothes = wardrobe.worn_clothes() if wardrobe is not None else ()
                                        push_body=gameplay.inventory.full_body(clothes)
                                        if wardrobe is not None:
                                            emit('world_wardrobe_sent', slots={slot:item.template for (_,slot),item in clothes})
                                    if gameplay is not None and push_id==0x04a0:
                                        push_body=gameplay.ammo_sync()[1]
                                    if len(push_body)>65536:
                                        raise ValueError('Player candidate exceeds validated wire bound')
                                    response=struct.pack('>IHI',1,push_id,push_id)+push_body
                                    send(writer,0,body=encrypt(response,key))
                                    if gameplay is not None:
                                        gameplay.observe_spawn(push_id,push_body)
                                    emit('player_ready_push_sent',message_id=push_id,
                                         body_bytes=len(push_body),
                                         body_sha256=hashlib.sha256(push_body).hexdigest(),source=str(push_path),
                                         generated_from=('offline inventory state' if gameplay is not None
                                                         and gameplay.inventory is not None
                                                         and push_id in (0x05fb,0x04a0) else 'file'))
                            if gameplay is not None and loaded_pushes_sent and lobby_replies is None:
                                previous_saves=gameplay.state_save_count
                                previous_magazine=gameplay.magazine
                                was_seated=gameplay.seated
                                bot_replies=bots.handle(message_id,application[26:]) if bots is not None else None
                                if ai is not None and bot_replies is not None:
                                    for reply_id,reply_body in list(bot_replies):
                                        if reply_id==0xbe7:
                                            uid=struct.unpack_from('>Q',reply_body,8)[0]
                                            equipped=ai.equipment(uid)
                                            if equipped is not None and bots.vitals[uid].current:
                                                bot_replies.append(equipped)
                                control_replies=bot_replies
                                if control_replies is None and bots is not None and bots.squads is not None:
                                    control_replies=bots.squads.handle(message_id,application[26:],time.monotonic())
                                if control_replies is None and parcels is not None:
                                    control_replies=parcels.handle(message_id,application[26:])
                                if control_replies is None and control_session is not None:
                                    control_replies=control_session.handle(message_id,application[26:])
                                    if control_session.last_board_event is not None:
                                        emit('vehicle_board_request',**control_session.last_board_event)
                                    if control_session.last_exit_event is not None:
                                        emit('vehicle_exit_request',**control_session.last_exit_event)
                                duplicate_scene_hit=(message_id==0x6f59 and combat is not None
                                                     and combat.suppress_duplicate_scene_hit(application[26:]))
                                gameplay_replies=[]
                                if not duplicate_scene_hit:
                                    gameplay_replies=(gameplay.handle(message_id,application[26:])
                                                      if control_replies is None else control_replies)
                                    if (message_id==0x6f59 and glass is not None and gameplay.actor_ready
                                            and gameplay.vitals.current):
                                        gameplay_replies.extend(glass.handle(application[26:],gameplay.actor_uid))
                                    if (message_id==0x6f59 and destructibles is not None and gameplay.actor_ready
                                            and gameplay.vitals.current):
                                        gameplay_replies.extend(destructibles.damage(application[26:],gameplay.actor_uid))
                                if control is not None and gameplay.seated!=was_seated:
                                    control.update(seated=gameplay.seated)
                                if (message_id==0x3e80 and application[26:27]==b'\1'
                                        and gameplay.inventory is not None and gameplay.inventory.last_transfer_event):
                                    emit('inventory_transfer',**gameplay.inventory.last_transfer_event)
                                if message_id==0x1007 and (blast is not None or ai is not None):
                                    completion=gameplay.throws.take_completion()
                                    if ai is not None:ai.record_player_smoke(completion)
                                    if blast is not None:
                                        gameplay_replies.extend(blast.complete(completion))
                                        for event in blast.events:emit('throwable_combat',**event)
                                if message_id==0x2a and gameplay.last_medicine_cancel:
                                    emit('medicine_cancelled',source='native_movement_action',action=20)
                                if combat is not None and message_id==0x002f:
                                    combat.record_facing(application[26:])
                                if combat is not None and message_id==0x11d3:
                                    if combat.record_shot(application[26:],previous_magazine) and ai is not None:
                                        shot=combat.shots[-1]
                                        ai.hear_shot(shot.origin,shot.time)
                                    if combat.shot_check is not None:
                                        emit('bot_shot_check',**combat.shot_check)
                                if combat is not None and message_id==0x11e9:
                                    gameplay_replies.extend(combat.handle(application[26:]))
                                    if combat.last_event is not None:
                                        emit('bot_combat',**combat.last_event)
                                if (message_id==0x3b63 and gameplay.ground_loot is not None
                                        and gameplay.ground_loot.last_rejection is not None):
                                    emit('pickup_rejected',**gameplay.ground_loot.last_rejection)
                                if message_id==0x3e80 and gameplay.last_drop_event:
                                    emit('ground_drop_created' if gameplay.last_drop_event.get('accepted',True)
                                         else 'ground_drop_rejected',**gameplay.last_drop_event)
                                if (control is not None and control_ready_after is None
                                        and gameplay.actor_ready):
                                    control_ready_after = time.monotonic() + 2
                                if gameplay.world_file is not None and gameplay.state_save_count!=previous_saves:
                                    emit('gameplay_world_committed',request_id=message_id,
                                         path=str(gameplay.world_file),magazine=gameplay.magazine,
                                         reserve=gameplay.reserve,ground_stacks=len(gameplay.ground_loot.stacks))
                                send_application_batch(writer,gameplay_replies,key)
                                for response_id, response_body in gameplay_replies:
                                    emit('gameplay_response_sent', request_id=message_id,
                                         message_id=response_id, body_bytes=len(response_body),
                                         magazine=gameplay.magazine, reserve=gameplay.reserve,
                                         seated=gameplay.seated,deployment_phase=gameplay.deployment_phase,
                                         ground_stacks=len(gameplay.ground_loot.stacks) if gameplay.ground_loot else None,
                                         vehicle_position=gameplay.vehicle_position)
                                if population is not None:
                                    population.observe(message_id,application[26:])
                                send_gameplay_timers()
                                try:
                                    if gameplay.save_state():
                                        emit('gameplay_state_saved',path=str(gameplay.world_file or gameplay.state_file),
                                             magazine=gameplay.magazine,reserve=gameplay.reserve)
                                except OSError as error:
                                    emit('gameplay_state_save_error',error=str(error))
                            if (environment is not None and (lobby is None or loaded_pushes_sent)
                                    and environment.observe(message_id,application[26:])):
                                emit('environment_clock_armed',hour=environment.hour,
                                     trigger='player-ready',ready_delay=args.environment_ready_delay,
                                     position_reports=environment.position_reports)
                            if (weather is not None and (lobby is None or loaded_pushes_sent)
                                    and weather.observe(message_id,application[26:])):
                                emit('environment_weather_armed',weather_id=args.environment_weather,
                                     transition_seconds=args.environment_weather_transition,
                                     trigger='player-ready',
                                     ready_delay=args.environment_weather_ready_delay,
                                     position_reports=weather.position_reports)
                            # Legacy A/B path only. Real-client evidence showed
                            # that even the second-DCD-only clock can stop the
                            # game loop after one MOVE_1, so normal launchers use
                            # the player-ready scheduler above.
                            load_notice = (message_id == 0x0DCD and (lobby is None or lobby.start_requested))
                            map_load_trigger = 2
                            if native_scene:
                                load_notice = False
                                map_load_trigger = 1
                                if message_id == 0x0DCD and len(request_body) == 4:
                                    if not lobby.start_requested:
                                        lobby_load_notice = request_body
                                    # A lobby DCD can arrive again during the
                                    # transition. Only the match DCD loads the plane.
                                    load_notice = match_scene_sent and request_body != lobby_load_notice
                            if load_notice:
                                map_load_count += 1
                            clock_due = (preferred_hour is not None
                                and args.environment_trigger == 'load' and (
                                    not args.environment_once or map_load_count >= 2))
                            if load_notice and clock_due:
                                clock_id, clock_body = environment_clock(preferred_hour)
                                response = struct.pack('>IHI', 1, clock_id, clock_id) + clock_body
                                send(writer, 0, body=encrypt(response, key))
                                if control_session is not None:
                                    control_session.hour=preferred_hour
                                    control_session.clock_synced=True
                                emit('environment_clock_sent', message_id=clock_id,
                                     hour=preferred_hour,
                                     trigger='load',
                                     load_notification=map_load_count,
                                     timestamp=struct.unpack_from('>I', clock_body, 4)[0])
                            if load_notice and map_load_count == map_load_trigger and not map_pushes_sent:
                                map_pushes_sent = True
                                for push_id, push_path in map_push_specs:
                                    push_body = push_path.read_bytes()
                                    if push_id == 0x654b and (args.aircraft_align_heading or aircraft_origin is not None):
                                        push_body = aircraft_spawn_heading(push_body,aircraft_end,origin=aircraft_origin)
                                    if len(push_body) > 65536:
                                        raise ValueError('Map-load candidate exceeds validated wire bound')
                                    response = struct.pack('>IHI', 1, push_id, push_id) + push_body
                                    send(writer, 0, body=encrypt(response, key))
                                    if gameplay is not None:
                                        gameplay.observe_spawn(push_id, push_body)
                                    emit('map_loaded_push_sent', message_id=push_id,
                                         body_bytes=len(push_body),
                                         body_sha256=hashlib.sha256(push_body).hexdigest(),
                                         source=str(push_path), load_notification=map_load_count)
                            if load_notice and not loaded_pushes_sent:
                                loaded_pushes_sent = True
                                for push_id, push_path in loaded_push_specs:
                                    push_body = scene_push_body(push_id,push_path)
                                    if len(push_body) > 65536:
                                        raise ValueError('Scene candidate exceeds the validated wire bound')
                                    response = struct.pack('>IHI', 1, push_id, push_id) + push_body
                                    send(writer, 0, body=encrypt(response, key))
                                    if gameplay is not None:
                                        gameplay.observe_spawn(push_id,push_body)
                                    emit('scene_loaded_push_sent', message_id=push_id,
                                         body_bytes=len(push_body),
                                         body_sha256=hashlib.sha256(push_body).hexdigest(),
                                         source=str(push_path))
                            if enter_body is not None and message_id == 0x0320:
                                response = struct.pack('>IHI', 1, 0x032B, 0x032B) + enter_body
                                send(writer, 0, body=encrypt(response, key))
                                emit('enter_body_response_sent', body_bytes=len(enter_body),
                                     body_sha256=hashlib.sha256(enter_body).hexdigest(),
                                     source=str(args.enter_body_file))
                            if team_body is not None and message_id == 0x702F and lobby is None:
                                response = struct.pack('>IHI', 1, 0x7030, 0x7030) + team_body
                                send(writer, 0, body=encrypt(response, key))
                                emit('team_body_response_sent', body_bytes=len(team_body),
                                     body_sha256=hashlib.sha256(team_body).hexdigest(),
                                     source=str(args.team_body_file))
                                for push_id, push_path in push_specs:
                                    push_body = scene_push_body(push_id,push_path)
                                    response = struct.pack('>IHI', 1, push_id, push_id) + push_body
                                    send(writer, 0, body=encrypt(response, key))
                                    emit('team_chain_push_sent', message_id=push_id,
                                         body_bytes=len(push_body),
                                         body_sha256=hashlib.sha256(push_body).hexdigest(),
                                         source=str(push_path))
                                    time.sleep(args.push_delay)
                            if room_start_body is not None and message_id == 0x6EFB:
                                # 0x6EFC is an error report: even code 0 opens an
                                # error dialog. Successful start uses 0x6F02.
                                room_start_body = args.room_start_file.read_bytes()
                                response = struct.pack('>IHI', 1, 0x6F02, 0x6F02) + room_start_body
                                send(writer, 0, body=encrypt(response, key))
                                emit('room_start_requested_push_sent', body_bytes=len(room_start_body),
                                     body_sha256=hashlib.sha256(room_start_body).hexdigest(),
                                     source=str(args.room_start_file))
                            if ready_body is not None and message_id == 0x7037:
                                ready_body = args.ready_body_file.read_bytes()
                                response = struct.pack('>IHI', 1, 0x7038, 0x7038) + ready_body
                                send(writer, 0, body=encrypt(response, key))
                                emit('ready_body_response_sent', body_bytes=len(ready_body),
                                     body_sha256=hashlib.sha256(ready_body).hexdigest(),
                                     source=str(args.ready_body_file))
                                if team_sync_body is not None:
                                    team_sync_body = args.team_sync_file.read_bytes()
                                    response = struct.pack('>IHI', 1, 0x7025, 0x7025) + team_sync_body
                                    send(writer, 0, body=encrypt(response, key))
                                    emit('team_sync_push_sent', body_bytes=len(team_sync_body),
                                         body_sha256=hashlib.sha256(team_sync_body).hexdigest(),
                                         source=str(args.team_sync_file))
                            if match_body is not None and message_id == 0x6E29 and lobby is None:
                                match_body = args.match_body_file.read_bytes()
                                response = struct.pack('>IHI', 1, 0x6E2A, 0x6E2A) + match_body
                                send(writer, 0, body=encrypt(response, key))
                                emit('match_body_response_sent', body_bytes=len(match_body),
                                     body_sha256=hashlib.sha256(match_body).hexdigest(),
                                     source=str(args.match_body_file))
                                if match_sync_body is not None:
                                    match_sync_body = args.match_sync_file.read_bytes()
                                    response = struct.pack('>IHI', 1, 0x6E2D, 0x6E2D) + match_sync_body
                                    send(writer, 0, body=encrypt(response, key))
                                    emit('match_sync_push_sent', body_bytes=len(match_sync_body),
                                         body_sha256=hashlib.sha256(match_sync_body).hexdigest(),
                                         source=str(args.match_sync_file))
                                if room_start_body is not None:
                                    room_start_body = args.room_start_file.read_bytes()
                                    response = struct.pack('>IHI', 1, 0x6F02, 0x6F02) + room_start_body
                                    send(writer, 0, body=encrypt(response, key))
                                    emit('room_start_push_sent', body_bytes=len(room_start_body),
                                         body_sha256=hashlib.sha256(room_start_body).hexdigest(),
                                         source=str(args.room_start_file))
                            if message_id == 0x02F9:
                                submission = save_submission(application, root / 'recovery' / 'profiles')
                                emit('thai_character_submission_saved', request_sha256=submission['request_sha256'],
                                     appearance_bytes=submission['appearance_bytes'])
                                if args.create_sweep_dir:
                                    files = sorted(Path(args.create_sweep_dir).glob('*.bin'))
                                    emit('create_sweep_begin', files=[p.name for p in files],
                                         delay=args.create_sweep_delay)
                                    sent = 0
                                    for index, path in enumerate(files):
                                        sweep_body = path.read_bytes()
                                        packet = (struct.pack('>IHI', 1, 0x0303, 0x0303)
                                                  + sweep_body)
                                        try:
                                            send(writer, 0, body=encrypt(packet, key))
                                        except OSError as error:
                                            emit('create_sweep_aborted', index=index,
                                                 error=str(error))
                                            break
                                        sent += 1
                                        emit('experimental_create_response_sent',
                                             message_id=0x0303, actor_uid=1, mode='sweep',
                                             index=index, source=path.name,
                                             body_bytes=len(sweep_body),
                                             body_sha256=hashlib.sha256(sweep_body).hexdigest())
                                        time.sleep(args.create_sweep_delay)
                                    emit('create_sweep_end', sent=sent)
                                elif args.probe_create_response:
                                    if args.create_body_file:
                                        body = args.create_body_file.read_bytes()
                                        mode = 'body-file'
                                    elif create_body is not None:
                                        body = create_body
                                        mode = f'zeros:{args.create_zeros}'
                                    else:
                                        request_body = application[26:]
                                        mode = args.create_response_mode
                                        if args.create_mode_file:
                                            try:
                                                override = args.create_mode_file.read_text(encoding='utf-8').strip()
                                            except OSError:
                                                override = ''
                                            if override:
                                                mode = override
                                        if mode.startswith('file:'):
                                            body = Path(mode[5:].strip()).read_bytes()
                                        elif mode == 'echo':
                                            body = request_body
                                        elif mode == 'zeros64':
                                            body = bytes(64)
                                        elif mode == 'zeros64-uid4':
                                            body = struct.pack('>IQ', 0, 1) + bytes(52)
                                        elif mode == 'zeros64-uid12':
                                            body = (struct.pack('>I', 0) + bytes(8)
                                                    + struct.pack('>Q', 1) + bytes(44))
                                        elif mode == 'ret-echo':
                                            body = struct.pack('>I', 0) + request_body
                                        elif mode == 'ret-uid-echo':
                                            body = struct.pack('>IQ', 0, 1) + request_body
                                        elif mode == 'ret1-echo':
                                            body = struct.pack('>I', 1) + request_body
                                        elif mode == 'ret1-uid':
                                            body = struct.pack('>IQ', 1, 1)
                                        elif mode == 'ret1-uid-echo':
                                            body = struct.pack('>IQ', 1, 1) + request_body
                                        else:
                                            body = struct.pack('>I', 0) + bytes(2048)
                                    packet = struct.pack('>IHI', 1, 0x0303, 0x0303) + body
                                    (folder / 'create-response-body.bin').write_bytes(body)
                                    send(writer, 0, body=encrypt(packet, key))
                                    emit('experimental_create_response_sent', message_id=0x0303, actor_uid=1,
                                         mode=mode,
                                         body_bytes=len(body),
                                         body_sha256=hashlib.sha256(body).hexdigest())
                            if world_body is not None and message_id == 0x02E4:
                                if args.character_profile_file is not None and character is None:
                                    awaiting_character = True
                                    reply_world_body = empty_world(world_body, character_tail)
                                else:
                                    reply_world_body = (world_with_wardrobe(world_body, wardrobe.worn_clothes())
                                                        if wardrobe is not None else world_body)
                                    if character is not None:
                                        reply_world_body = character.world_body(reply_world_body, character_tail)
                                if args.world_time_tail_bytes is not None:
                                    reply_world_body = synchronize_lobby_clock(reply_world_body, args.world_time_tail_bytes)
                                    emit('world_time_synchronized',
                                         timestamp=struct.unpack_from('>I', reply_world_body, len(reply_world_body) - args.world_time_tail_bytes)[0],
                                         field_offset=len(reply_world_body) - args.world_time_tail_bytes)
                                packet = struct.pack('>IHI', 1, 0x02EF, 0x02EF) + reply_world_body
                                send(writer, 0, body=encrypt(packet, key))
                                emit('world_body_response_sent', body_bytes=len(reply_world_body),
                                     body_sha256=hashlib.sha256(reply_world_body).hexdigest(),
                                     source=str(args.world_body_file))
                                # No clothing message is transmitted. The Thai
                                # 0.2.15.5 client registers 433 message ids in
                                # private/runtime-diag-1/packet-registrations.json;
                                # the 2022 reference project's avatar ids
                                # (0x73AA / 0x73A1 / 0x73B0) are NOT among them, and
                                # 0x05FB is this build's item inventory, not clothing.
                                # Sending garment rows on 0x05FB would corrupt the
                                # inventory, so nothing is sent until the real
                                # appearance message is identified.
                            elif roster is not None and message_id == 0x02E4:
                                send(writer, 0, body=encrypt(roster, key))
                                emit('roster_capture_response_sent', bytes=len(roster),
                                     source=str(args.roster_file))
                            if (args.probe_auth_response and message_id == 0x02F0) or (
                                    args.probe_world_response and message_id == 0x02E4
                                    and world_body is None and roster is None):
                                if len(application) < 26 or application[4:6] != application[24:26]:
                                    raise ValueError('Unexpected user authentication envelope')
                                # A bounded schema-discovery experiment, NOT a verified
                                # successful login response. Keep disabled by default.
                                response_id = 0x02F1 if message_id == 0x02F0 else 0x02EF
                                if args.compact_responses:
                                    response = struct.pack('>IHI', 1, response_id, response_id) + bytes(64)
                                else:
                                    response = bytearray(application[:26] + bytes(64))
                                    struct.pack_into('>I', response, 0, len(response))
                                    struct.pack_into('>H', response, 4, response_id)
                                    struct.pack_into('>H', response, 24, response_id)
                                send(writer, 0, body=encrypt(bytes(response), key))
                                emit('default_field_response_probe_sent', message_id=response_id)
                            send_environment_timers()
                            # Game-specific application replies are not implemented yet.
                        elif command == 13:
                            emit('client_closed')
                            break
                        else:
                            emit('unhandled_command', command=command)
                        measured=time.perf_counter()
                        max_loop_seconds=max(max_loop_seconds,measured-loop_measured)
                        max_dispatch_seconds=max(max_dispatch_seconds,measured-dispatch_started)
                except (EOFError, OSError, ValueError) as error:
                    emit('connection_ended', state=state, reason=str(error),error_type=type(error).__name__,
                         windows_error=getattr(error,'winerror',None),last_message_id=last_message_id)
                    if client_process is not None and (exited:=client_process.take(500)) is not None:
                        emit('client_process_exit',**exited)
                except Exception as error:
                    emit('service_error',state=state,reason=str(error),last_message_id=last_message_id,
                         traceback=traceback.format_exc())
                    raise
                if control is not None:
                    control.disconnect()
                    if mailbox is not None:
                        mailbox.publish(control.snapshot())
                if args.single_session and state=='transport_ready':
                    break
        emit('finished',connections=number,launcher_stop_requested=stop_requested.is_set())


if __name__ == '__main__':
    main()
