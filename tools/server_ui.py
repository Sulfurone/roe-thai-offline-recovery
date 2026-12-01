"""Desktop controls for the portable Ring of Elysium server."""

from datetime import datetime
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import subprocess
import sys
from threading import Thread
import tkinter as tk
from tkinter import messagebox, ttk


ROOT = Path(__file__).resolve().parent
LOGS = ROOT / 'recovery' / 'logs'
PYTHON = ROOT / 'runtime' / 'python' / 'python.exe'
DISCLAIMER = ROOT / 'DISCLAIMER.txt'
sys.path.insert(0,str(ROOT / 'recovery' if (ROOT / 'recovery').is_dir() else ROOT.parent))
from ingame_client import MailboxClient
from offline_bot_ai import BotAI
from offline_control import (AMMO_NAMES, CONTROL_CAPABILITIES, MAX_BOT_ACCURACY, MAX_BOT_DAMAGE,
                             PRE_MATCH_CONTROLS, SEATED_CONTROLS, WEATHER_NAMES, WEAPON_NAMES, validate_command)
from offline_items import SPAWNABLE_EXTRA_ITEMS
from offline_vehicles import SPAWNABLE_LAND_VEHICLES
from offline_weapons import WEAPONS
SERVER_EVENTS = {
    'listening': ('本地服务已开始监听', 'The local server is listening.'),
    'shell_launch_requested': ('已启动游戏客户端，等待连接', 'Game client launched. Waiting for a connection.'),
    'handshake_challenge_verified': ('游戏客户端已连接', 'The game client connected.'),
    'native_lobby_start_requested': ('已收到开局请求', 'Match start requested.'),
    'client_closed': ('游戏客户端已断开', 'The game client disconnected.'),
}
COPY = {
    'title': ('无限法则 · 泰服离线服务端', 'Ring of Elysium · Thai Offline Server'),
    'setup_title': ('首次使用', 'First-time setup'),
    'setup_hint': (
        '把原版泰服 32838 文件夹放在 EXE 旁边。32838 内应直接包含 Europa_Client.exe 和 SFC。放好后点击「校验文件」。',
        'Place the original Thai 32838 folder beside this EXE. Europa_Client.exe and SFC should be inside 32838. Then click Verify files.',
    ),
    'status_title': ('服务状态', 'Server status'),
    'address_title': ('本机地址', 'Local address'),
    'address_unknown': ('配置待校验', 'Verify configuration'),
    'start': ('启动服务和游戏', 'Start server and game'),
    'stop': ('停止服务', 'Stop server'),
    'check': ('校验文件', 'Verify files'),
    'logs': ('打开日志目录', 'Open log folder'),
    'log_title': ('运行日志', 'Server log'),
    'notice_title': ('免责声明', 'Disclaimer'),
    'notice_error': ('无法读取免责声明。请重新解压便携包。', 'Unable to read the disclaimer. Extract the portable package again.'),
    'ready': ('可先校验文件，或直接启动服务和游戏。', 'Verify files or start the server and game.'),
    'idle': ('未启动', 'Idle'),
    'starting': ('正在启动', 'Starting'),
    'checking': ('正在校验', 'Verifying'),
    'launch_error': ('无法启动', 'Could not launch'),
    'checking_files': ('开始校验便携包和游戏文件。', 'Verifying the portable package and game files.'),
    'preloading': ('正在准备地图和碰撞数据，请稍候。', 'Preparing map and collision data.'),
    'verified_log': ('校验通过，便携运行环境和游戏资源完整。', 'Verification passed for the portable runtime and checked game files.'),
    'waiting': ('等待游戏连接', 'Waiting for game'),
    'connected': ('游戏已连接', 'Game connected'),
    'disconnected': ('游戏已断开', 'Game disconnected'),
    'connection_ended': ('游戏连接已结束 · {reason}', 'Game connection ended · {reason}'),
    'client_exit_code': ('游戏客户端退出 · {code}', 'Game client exited · {code}'),
    'stopping': ('正在停止', 'Stopping'),
    'stop_requested': ('已请求停止服务。若游戏窗口仍开着，请在游戏中退出。', 'Stop requested. If the game is still open, exit from its window.'),
    'check_failed': ('校验失败', 'Verification failed'),
    'server_failed': ('服务异常退出', 'Server exited with an error'),
    'exit_code': ('退出代码 {code}。', 'Exit code {code}.'),
    'verified': ('校验通过', 'Files verified'),
    'stopped': ('已停止', 'Stopped'),
    'stopped_log': ('服务已停止。', 'The server stopped.'),
    'log_error': ('无法打开日志目录', 'Could not open the log folder'),
    'offline_controls': ('离线控制', 'Offline controls'),
}

BACKGROUND = '#101614'
PANEL = '#18211d'
BORDER = '#2c3932'
TEXT = '#edf5ef'
MUTED = '#a0b3a8'
GREEN = '#b9f681'
AMBER = '#f3cd75'
RED = '#ffac9f'
FONT = 'Microsoft YaHei UI'


class MatchControls:
    def __init__(self,parent,language,initial_hour=12):
        self.language=language
        self.client=None
        self.snapshot={}
        self.result=None
        self.labels=[]
        self.choices=[]
        self.actions=[]
        header=tk.Frame(parent,bg=PANEL)
        header.pack(fill='x',padx=12,pady=(8,4))
        self.status=tk.Label(header,bg=PANEL,fg=GREEN,font=(FONT,9),anchor='w')
        self.status.pack(fill='x')
        self.tabs=ttk.Notebook(parent,style='Launcher.TNotebook')
        self.tabs.pack(fill='both',expand=True,padx=10)
        weather,weapon,equipment,vehicle,bots=(tk.Frame(self.tabs,bg=PANEL) for _ in range(5))
        self.pages=tuple(zip((weather,weapon,equipment,vehicle,bots),
                             (('天气','Weather'),('武器','Weapons'),('装备','Equipment'),
                              ('载具','Vehicles'),('人机伤害','Bot damage'))))
        for page,_ in self.pages:self.tabs.add(page)

        weather_en=('Default','Clear','Light rain','Heavy rain','Thunderstorm','Lightning','Overcast',
                    'Windy','Cloudy','Humid','Light haze','Fog','Light snow','Heavy snow','Light dust',
                    'Heavy dust','Volcanic','Petals','Dandelions','Eruption','Desert snow','Dust snow',
                    'Typhoon','Meteors')
        weather_choice=self.choice(weather,('天气状态','Weather'),WEATHER_NAMES,weather_en,2)
        transition=self.number(weather,('过渡时间（秒）','Transition (seconds)'),15,0,600)
        self.action(weather,('应用天气','Apply weather'),'weather',
                    lambda:dict(weather_id=weather_choice(),transition=int(transition.get())))
        hour=self.number(weather,('开局时间（整点）','Match start time (hour)'),initial_hour,0,23)
        self.action(weather,('设置开局时间','Set match start time'),'time',lambda:dict(hour=self.start_hour()))

        self.gun=self.choice(weapon,('武器','Weapon'),WEAPON_NAMES,WEAPON_NAMES.values(),10201)
        count=self.number(weapon,('武器数量','Weapons'),1,1,5)
        ammo=self.number(weapon,('配套弹药数量','Ammo rounds'),60,0,999)
        gun_distance=self.number(weapon,('刷新距离（米）','Distance (m)'),3,2,20)
        self.action(weapon,('刷新武器和弹药','Spawn weapon and ammo'),'weapon',
                    lambda:dict(template=self.gun(),count=int(count.get()),ammo=int(ammo.get()),
                                distance=int(gun_distance.get())))

        item_en=('Bandage','First aid kit','Med kit','Level 1 helmet','Level 2 helmet','Level 3 helmet',
                 'Level 1 armor','Level 2 armor','Level 3 armor','Level 1 backpack','Level 2 backpack',
                 'Level 3 backpack','Frag grenade','Smoke grenade','Sniper suppressor','Pistol suppressor',
                 'Angled foregrip','15× scope','8× scope','4× scope','2× scope','Red dot sight',
                 'Extended sniper mag','Extended rifle mag','Extended SMG mag')
        item=self.choice(equipment,('药品、配件和装备','Equipment and attachments'),
                         {i:spec.name for i,spec in SPAWNABLE_EXTRA_ITEMS.items()},item_en,200901)
        self.action(equipment,('刷新装备','Spawn equipment'),'item',
                    lambda:dict(template=item(),count=1,distance=3))

        vehicle_en=('Four-seat jeep','Two-seat jeep','Four-seat sedan','Two-seat sedan','Pickup truck',
                    'Tuk-tuk','Four-seat sedan (107)')
        car=self.choice(vehicle,('车型','Vehicle'),
                        {i:spec.name for i,spec in SPAWNABLE_LAND_VEHICLES.items()},vehicle_en,101)
        car_distance=self.number(vehicle,('刷新距离（米）','Distance (m)'),6,5,20)
        self.action(vehicle,('刷新车辆','Spawn vehicle'),'vehicle',
                    lambda:dict(config=car(),distance=int(car_distance.get())))

        damage=self.number(bots,('对玩家伤害（每发）','Damage to player per hit'),BotAI.DAMAGE,0,MAX_BOT_DAMAGE)
        rival_damage=self.number(bots,('人机互打伤害（每发）','Damage to bots per hit'),
                                 BotAI.RIVAL_DAMAGE,0,MAX_BOT_DAMAGE)
        accuracy=self.number(bots,('瞄准准度（0–100）','Aim accuracy (0–100)'),BotAI.ACCURACY,0,MAX_BOT_ACCURACY)
        self.action(bots,('应用人机设置','Apply bot settings'),'bot_settings',
                    lambda:dict(damage=int(damage.get()),rival_damage=int(rival_damage.get()),
                                accuracy=int(accuracy.get())))
        self.settings_entries={'hour':hour,'bot_damage':damage,'bot_rival_damage':rival_damage,
                               'bot_accuracy':accuracy}
        self.detail=tk.Label(parent,bg=PANEL,fg=MUTED,font=(FONT,9),anchor='w',
                             justify='left',wraplength=375)
        self.detail.pack(fill='x',padx=12,pady=(4,8))

    def word(self,copy):
        return copy[self.language.get()]

    def row(self,parent,label,control):
        text=tk.Label(parent,bg=PANEL,fg=TEXT,font=(FONT,9),anchor='w')
        index=parent.grid_size()[1]
        text.grid(column=0,row=index,sticky='w',padx=(10,4),pady=2)
        control.grid(column=1,row=index,sticky='ew',padx=(2,10),pady=2)
        parent.columnconfigure(1,weight=1)
        self.labels.append((text,label))

    def choice(self,parent,label,values,english,initial):
        combo=ttk.Combobox(parent,state='readonly',values=tuple(values.values()),width=19)
        ids=tuple(values)
        combo.current(ids.index(initial))
        self.row(parent,label,combo)
        self.choices.append((combo,(tuple(values.values()),tuple(english))))
        return lambda:ids[combo.current()]

    def number(self,parent,label,value,low,high):
        entry=ttk.Spinbox(parent,from_=low,to=high,width=7)
        entry.set(value)
        self.row(parent,label,entry)
        return entry

    def action(self,parent,label,action,fields):
        button=ttk.Button(parent,command=lambda:self.send(action,fields),state='disabled')
        button.grid(row=parent.grid_size()[1],column=0,columnspan=2,sticky='ew',padx=10,pady=(6,4))
        self.labels.append((button,label))
        self.actions.append((button,action))

    def apply_language(self):
        for widget,copy in self.labels:widget.configure(text=self.word(copy))
        for page,copy in self.pages:self.tabs.tab(page,text=self.word(copy))
        for combo,copy in self.choices:
            index=combo.current()
            combo.configure(values=self.word(copy))
            combo.current(index)
        self.refresh()

    def attach(self,directory=None):
        self.client=MailboxClient(directory) if directory is not None else None
        self.snapshot={}
        self.result=None
        self.refresh()

    def poll(self):
        if self.client is not None:
            try:
                snapshot=self.client.state()
                for name,entry in self.settings_entries.items():
                    if name in snapshot and snapshot[name]!=self.snapshot.get(name):
                        entry.set(snapshot[name])
                self.snapshot=snapshot
            except (OSError,ValueError):
                self.snapshot={}
        self.refresh()

    def start_hour(self):
        hour=int(self.settings_entries['hour'].get())
        return validate_command(dict(action='time',hour=hour))['hour']

    def send(self,action,fields):
        try:
            values=fields()
        except (ValueError,tk.TclError):
            self.result=self.word(('请输入 0–23 之间的整点。','Enter an hour from 0 to 23.') if action=='time'
                                  else ('请输入有效整数。','Enter a whole number.'))
        else:
            if self.client is not None:
                try:
                    self.client.send(dict(action=action,**values))
                    self.result=None
                except (OSError,RuntimeError,ValueError) as error:
                    self.result=str(error)
            elif action=='time':
                copy=('下次启动使用 {:02d}:00。','Next launch will use {:02d}:00.')
                self.result=self.word(copy).format(values['hour'])
        self.refresh()

    def refresh(self):
        state=self.snapshot
        ready=state.get('ready')=='1'
        connected=state.get('connected')=='1' or ready
        clock_synced=state.get('clock_synced')=='1'
        busy=self.client is not None and self.client.pending is not None
        seated=state.get('seated')=='1'
        point=state.get('position','').split(',')
        status=self.word(('等待游戏连接','Waiting for game connection'))
        if ready:
            status=self.word(('对局已连接','Match connected'))
            if len(point)==3 and all(v.lstrip('-').isdigit() for v in point):
                status+='  ·  X {:.0f} / Y {:.0f} m'.format(*(int(v)/100 for v in point[:2]))
        elif connected:
            status=self.word(('大厅已连接 · 可先设开局时间和人机参数','Lobby connected · Set match time and bot settings'))
        self.status.configure(text=status)
        for button,action in self.actions:
            capability=CONTROL_CAPABILITIES.get(action)
            active=connected if action in PRE_MATCH_CONTROLS else ready
            enabled=(active and not busy and (capability is None or state.get(capability)=='1')
                     and (not seated or action in SEATED_CONTROLS))
            if action=='time' and self.client is None:enabled=True
            button.state(('!disabled',) if enabled else ('disabled',))
        detail=self.result
        if detail is None and busy:detail=self.word(('等待游戏回应…','Waiting for the game…'))
        if detail is None and connected:detail=state.get('message')
        if not detail and seated:detail=self.word(('下车后即可刷新物品。','Exit the vehicle to spawn items.'))
        if not detail and connected:
            page=self.tabs.index(self.tabs.select())
            if page==0:
                if clock_synced:
                    detail=self.word(('本局时钟已同步；现在修改时间会在下一局生效。',
                                      'Match clock already synced; changing time now applies next match.'))
                else:
                    detail=self.word(('可在大厅先设开局时间，进局后生效；天气可在局内随时切换。',
                                      'Set match start time in lobby; weather can be changed anytime in-match.'))
            elif page==1 and ready:
                spec=WEAPONS[self.gun()]
                ammo=AMMO_NAMES[spec.ammunition]
                if self.language.get() and spec.ammunition==30004:ammo='12 gauge'
                detail=self.word(('{} · 默认弹匣 {} 发','{} · {} rounds per magazine')).format(ammo,spec.capacity)
            elif page==3 and ready:
                detail=self.nearby(state,'vehicles',point)
            elif page==4:
                detail=self.word(('准度越高，平时瞄准的偏差越小。','Higher accuracy reduces normal aiming error.'))
        if not detail:detail=self.word(('Alt+Tab 在游戏和启动器之间切换。','Alt+Tab between the game and launcher.'))
        self.detail.configure(text=detail)

    def nearby(self,state,key,point):
        try:
            x,y=map(int,point[:2])
            entries=json.loads(state.get(key,'[]'))
            nearest=min(entries,key=lambda row:(x-row['position'][0])**2+(y-row['position'][1])**2)
            px,py,_=nearest['position']
            distance=(x-px)**2+(y-py)**2
        except (KeyError,TypeError,ValueError):
            return ''
        label=self.word(('最近车辆','Nearest vehicle') if key=='vehicles' else ('最近人机','Nearest bot'))
        detail=f'{label} · {distance**.5/100:.0f} m · X {px/100:.0f} / Y {py/100:.0f}'
        if key=='peers':
            if nearest.get('teammate'):detail+=' · '+self.word(('队友','Teammate'))
            phases={'loot':('搜补物资','Looting'),'heal':('使用药品','Healing'),
                    'seek_cover':('寻找掩体','Seeking cover'),
                    'follow_squad':('跟随队伍','Following squad'),
                    'squad_search':('配合队友搜索','Squad search'),
                    'zone_hold':('安全区内等待队伍','Waiting for squad in safe zone')}
            phase=phases.get(nearest.get('phase'))
            if phase is not None:detail+=' · '+self.word(phase)
        return detail


class ServerWindow:
    def __init__(self, window):
        self.window = window
        self.process = None
        self.operation = None
        self.pending = SimpleQueue()
        self.stopping = False
        self.closing = False
        self.language = tk.IntVar(window, value=0)
        self.status_key = 'idle'
        self.initial_hour = 12
        self.release_version = ''
        try:
            manifest = json.loads((ROOT / 'portable-manifest.json').read_text(encoding='utf-8'))
            self.release_version = manifest.get('release_version', '')
            args = manifest['service_args']
            self.address = f"127.0.0.1:{args[args.index('--port') + 1]}"
            if '--environment-hour' in args:
                self.initial_hour = validate_command(dict(action='time',
                    hour=int(args[args.index('--environment-hour') + 1])))['hour']
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            self.address = None

        try:
            chinese, _, english = DISCLAIMER.read_text(encoding='utf-8').partition('\n---\n')
            self.disclaimer = (chinese.strip(), english.strip())
        except (OSError, UnicodeError):
            self.disclaimer = ('', '')

        window.geometry('1040x760')
        window.minsize(860, 680)
        window.configure(bg=BACKGROUND)
        window.protocol('WM_DELETE_WINDOW', self.close)
        self.build()
        self.set_status('idle')
        self.apply_language()
        self.update_buttons()
        self.write(self.copy('ready'))
        self.window.after(100, self.poll)

    def build(self):
        style = ttk.Style(self.window)
        style.theme_use('clam')
        style.configure('Launcher.TNotebook',background=BACKGROUND,borderwidth=0)
        style.configure('Launcher.TNotebook.Tab',background=PANEL,foreground=MUTED,
                        padding=(9,5),font=(FONT,9))
        style.map('Launcher.TNotebook.Tab',background=[('selected','#2b3d32')],
                  foreground=[('selected',TEXT)])
        for name, fill, foreground, hover in (
            ('Primary', GREEN, '#14200f', '#d0ffac'),
            ('Secondary', '#24332b', TEXT, '#314438'),
        ):
            key = f'{name}.TButton'
            style.configure(key, font=(FONT, 10, 'bold'), padding=(14, 9),
                            background=fill, foreground=foreground, bordercolor=BORDER,
                            lightcolor=fill, darkcolor=fill, focuscolor=BORDER)
            style.map(key, background=[('disabled', '#1c2621'), ('active', hover)],
                      foreground=[('disabled', '#829489')])

        content = tk.Frame(self.window, bg=BACKGROUND)
        content.pack(fill='both', expand=True, padx=28, pady=24)
        header = tk.Frame(content, bg=BACKGROUND)
        header.pack(fill='x', pady=(0, 20))
        title = tk.Label(header, bg=BACKGROUND, fg=TEXT, font=(FONT, 21, 'bold'))
        title.pack(side='left')
        style.configure('Language.TRadiobutton', background=BACKGROUND, foreground=TEXT,
                        font=(FONT, 10), padding=(6, 5))
        style.map('Language.TRadiobutton', background=[('active', PANEL)])
        for index, label in reversed(tuple(enumerate(('中文', 'English')))):
            ttk.Radiobutton(header, text=label, variable=self.language, value=index,
                            style='Language.TRadiobutton', command=self.apply_language).pack(side='right')

        setup = tk.Frame(content, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        setup.pack(fill='x', pady=(0, 16))
        setup_title = tk.Label(setup, bg=PANEL, fg=GREEN, font=(FONT, 11, 'bold'))
        setup_title.pack(anchor='w', padx=16, pady=(9, 0))
        setup_hint = tk.Label(setup, bg=PANEL, fg=TEXT, font=(FONT, 10),
                              justify='left', wraplength=710)
        setup_hint.pack(anchor='w', padx=16, pady=(2, 10))

        main = tk.Frame(content, bg=BACKGROUND)
        main.pack(fill='both', expand=True)
        main.columnconfigure(0, weight=11, uniform='main')
        main.columnconfigure(1, weight=10, uniform='main')
        main.rowconfigure(0, weight=1)
        controls = tk.Frame(main, bg=BACKGROUND)
        controls.grid(row=0, column=0, padx=(0, 16), sticky='nsew')
        notice = tk.Frame(main, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        notice.grid(row=0, column=1, sticky='nsew')

        overview = tk.Frame(controls, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        overview.pack(fill='x')
        overview.columnconfigure(1, weight=1)
        status_title = tk.Label(overview, bg=PANEL, fg=MUTED, font=(FONT, 10))
        status_title.grid(row=0, column=0, sticky='w', padx=16, pady=(11, 0))
        self.status = tk.Label(overview, bg=PANEL, font=(FONT, 14, 'bold'))
        self.status.grid(row=1, column=0, sticky='w', padx=16, pady=(2, 12))
        address_title = tk.Label(overview, bg=PANEL, fg=MUTED, font=(FONT, 10))
        address_title.grid(row=0, column=1, sticky='e', padx=16, pady=(11, 0))
        self.address_label = tk.Label(overview, bg=PANEL, fg=TEXT, font=('Consolas', 12))
        self.address_label.grid(row=1, column=1, sticky='e', padx=16, pady=(2, 12))

        actions = tk.Frame(controls, bg=BACKGROUND)
        actions.pack(fill='x', pady=(14, 16))
        actions.columnconfigure((0, 1), weight=1, uniform='actions')
        self.start_button = ttk.Button(actions, style='Primary.TButton', command=lambda: self.run('start'))
        self.stop_button = ttk.Button(actions, style='Secondary.TButton', command=self.stop)
        self.check_button = ttk.Button(actions, style='Secondary.TButton', command=lambda: self.run('check'))
        logs_button = ttk.Button(actions, style='Secondary.TButton', command=self.open_logs)
        for index, button in enumerate((self.start_button, self.stop_button, self.check_button, logs_button)):
            button.grid(row=index//2, column=index%2, sticky='ew',
                        padx=(0, 8) if index%2 == 0 else 0, pady=(0, 8))

        self.sections=ttk.Notebook(controls,style='Launcher.TNotebook')
        self.sections.pack(fill='both',expand=True)
        log_panel = tk.Frame(self.sections, bg=PANEL)
        match_panel = tk.Frame(self.sections, bg=PANEL)
        self.sections.add(log_panel)
        self.sections.add(match_panel)
        self.match_controls=MatchControls(match_panel,self.language,self.initial_hour)
        scroll = ttk.Scrollbar(log_panel)
        scroll.pack(side='right', fill='y')
        self.output = tk.Text(log_panel, bg='#121a16', fg=TEXT, selectbackground='#375143',
                              font=(FONT, 10), wrap='word', relief='flat', padx=14, pady=11,
                              width=1, height=4, state='disabled', yscrollcommand=scroll.set)
        self.output.pack(side='left', fill='both', expand=True)
        scroll.configure(command=self.output.yview)
        self.output.tag_configure('time', foreground=MUTED)
        self.output.tag_configure('error', foreground=RED)

        notice_title = tk.Label(notice, bg=PANEL, fg=TEXT, font=(FONT, 14, 'bold'))
        notice_title.pack(anchor='w', padx=16, pady=(14, 4))
        notice_scroll = ttk.Scrollbar(notice)
        notice_scroll.pack(side='right', fill='y', padx=(0, 4), pady=(0, 8))
        self.notice = tk.Text(notice, bg=PANEL, fg=TEXT, font=(FONT, 11), wrap='word',
                              relief='flat', padx=16, pady=8, spacing3=3, width=1, height=4,
                              yscrollcommand=notice_scroll.set)
        self.notice.pack(fill='both', expand=True, side='left')
        notice_scroll.configure(command=self.notice.yview)
        self.notice.tag_configure('heading', font=(FONT, 11, 'bold'))
        self.notice.tag_configure('emphasis', font=(FONT, 12, 'bold'), foreground=GREEN)
        self.localized_widgets = {
            'title': title, 'setup_title': setup_title, 'setup_hint': setup_hint,
            'status_title': status_title, 'address_title': address_title,
            'start': self.start_button, 'stop': self.stop_button, 'check': self.check_button,
            'logs': logs_button, 'notice_title': notice_title,
        }

    def copy(self, key, **values):
        text = COPY[key][self.language.get()].format(**values)
        return f'{text} {self.release_version}' if key == 'title' and self.release_version else text

    def apply_language(self):
        self.window.title(self.copy('title'))
        for key, widget in self.localized_widgets.items():
            widget.configure(text=self.copy(key))
        self.address_label.configure(text=self.address or self.copy('address_unknown'))
        self.status.configure(text=self.copy(self.status_key))
        self.sections.tab(0,text=self.copy('log_title'))
        self.sections.tab(1,text=self.copy('offline_controls'))
        self.match_controls.apply_language()
        text = self.disclaimer[self.language.get()]
        self.notice.configure(state='normal')
        self.notice.delete('1.0', 'end')
        if text:
            _, _, sections = text.partition('\n\n')
            for index, section in enumerate(sections.split('\n\n')):
                heading, _, paragraph = section.partition('\n')
                self.notice.insert('end', heading + '\n', 'emphasis' if index == 0 else 'heading')
                self.notice.insert('end', paragraph + '\n\n')
        else:
            self.notice.insert('end', self.copy('notice_error'))
        self.notice.yview_moveto(0)
        self.notice.configure(state='disabled')

    def set_status(self, key, color=MUTED):
        self.status_key = key
        self.status.configure(text=self.copy(key), fg=color)

    def update_buttons(self):
        idle = self.process is None and not self.closing
        self.start_button.configure(state='normal' if idle else 'disabled')
        self.check_button.configure(state='normal' if idle else 'disabled')
        can_stop = self.operation == 'start' and not self.stopping
        self.stop_button.configure(state='normal' if can_stop else 'disabled')

    def write(self, line, error=False):
        follow_tail = self.output.yview()[1] >= .99
        self.output.configure(state='normal')
        self.output.insert('end', datetime.now().strftime('%H:%M:%S') + '   ', 'time')
        self.output.insert('end', line + '\n', 'error' if error else ())
        count = int(self.output.index('end-1c').split('.')[0])
        if count > 401:
            self.output.delete('1.0', f'{count - 400}.0')
        if follow_tail:
            self.output.see('end')
        self.output.configure(state='disabled')

    def run(self, operation):
        is_check = operation == 'check'
        option = '--check' if is_check else '--stop-on-stdin-close'
        command = [str(PYTHON), '-I', '-B', '-X', 'utf8', str(ROOT / 'portable_launcher.py'), option]
        if not is_check:
            try:
                hour=self.match_controls.start_hour()
            except (ValueError,tk.TclError):
                self.sections.select(1)
                self.match_controls.tabs.select(0)
                self.match_controls.send('time',lambda:dict(hour=self.match_controls.start_hour()))
                return
            command.extend(('--launcher-control','--initial-hour',str(hour)))
        try:
            process = subprocess.Popen(command, cwd=ROOT,
                                       stdin=subprocess.DEVNULL if is_check else subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, encoding='utf-8', errors='replace',
                                       creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError as error:
            self.set_status('launch_error', RED)
            self.write(str(error), error=True)
            return
        self.process = process
        self.operation = operation
        self.match_controls.attach()
        self.set_status('checking' if is_check else 'starting', AMBER)
        self.write(self.copy('checking_files' if is_check else 'preloading'))
        self.update_buttons()
        Thread(target=self.read_output, args=(process,), daemon=True).start()

    def read_output(self, process):
        with process.stdout:
            for line in process.stdout:
                self.pending.put(('line', line.rstrip()))
        self.pending.put(('exit', process.wait()))

    def poll(self):
        for _ in range(100):
            try:
                kind, value = self.pending.get_nowait()
            except Empty:
                break
            if kind == 'line':
                self.handle_line(value)
            elif self.finished(value):
                return
        self.match_controls.poll()
        self.window.after(100, self.poll)

    def handle_line(self, line):
        if not line or line.startswith('Loading the Thai map'):
            return
        if line.startswith('PASS:'):
            self.write(self.copy('verified_log'))
            return
        if not line.startswith('{'):
            self.write(line, error=line.startswith(('ROE:', 'Traceback')))
            return
        try:
            entry = json.loads(line)
        except ValueError:
            self.write(line)
            return
        event = entry.get('event', '')
        if event=='launcher_control_started' and self.operation=='start':
            raw=entry.get('directory')
            if isinstance(raw,str):
                directory=Path(raw).resolve()
                parent=(ROOT/'recovery/private/ingame-control').resolve()
                if directory.parent==parent and directory.name.startswith('session-'):
                    self.match_controls.attach(directory)
        message = SERVER_EVENTS.get(event)
        if message:
            self.write(message[self.language.get()])
        if not self.stopping:
            if event == 'shell_launch_requested':
                self.set_status('waiting', AMBER)
            elif event == 'handshake_challenge_verified':
                self.set_status('connected', GREEN)
            elif event in ('client_closed', 'connection_ended'):
                self.set_status('disconnected')
        if event == 'connection_ended':
            self.write(self.copy('connection_ended',reason=entry.get('reason', '')))
        if event == 'client_process_exit' and entry.get('exit_code'):
            self.write(self.copy('client_exit_code',code=entry.get('exit_code_hex', '')), error=True)
        if event.endswith(('_error', '_failed')):
            self.write(f"{event} · {entry.get('reason') or entry.get('error') or ''}", error=True)

    def stop(self):
        self.stopping = True
        self.set_status('stopping', AMBER)
        self.write(self.copy('stop_requested'))
        self.process.stdin.close()
        self.update_buttons()

    def finished(self, code):
        checked = self.operation == 'check'
        if self.process.stdin is not None and not self.process.stdin.closed:
            self.process.stdin.close()
        self.process = self.operation = None
        self.match_controls.attach()
        self.stopping = False
        if code:
            self.set_status('check_failed' if checked else 'server_failed', RED)
            self.write(self.copy('exit_code',code=code), error=True)
        else:
            self.set_status('verified' if checked else 'stopped', GREEN if checked else MUTED)
            if not checked:
                self.write(self.copy('stopped_log'))
        if self.closing:
            self.window.destroy()
            return True
        self.update_buttons()
        return False

    def open_logs(self):
        try:
            LOGS.mkdir(parents=True, exist_ok=True)
            os.startfile(LOGS)
        except OSError as error:
            messagebox.showerror(self.copy('log_error'), str(error), parent=self.window)

    def close(self):
        if self.closing:
            return
        if self.process is None:
            self.window.destroy()
            return
        self.closing = True
        if self.operation == 'start' and not self.stopping:
            self.stop()
        else:
            self.update_buttons()


if __name__ == '__main__':
    window = tk.Tk()
    ServerWindow(window)
    window.mainloop()
