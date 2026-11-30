"""Native overlay's bounded client for the per-session command mailbox."""
from pathlib import Path
import re
import json
import math
import time

from offline_control import PRE_MATCH_CONTROLS, validate_command


def nearby_hint(state,key,title):
    """Describe known spawn coordinates without implying rendered visibility."""
    if key not in state:
        return title+'：等待位置信息'
    try:
        origin=tuple(map(int,state.get('position','').split(',')))
        entries=json.loads(state[key])
        if len(origin)!=3 or not isinstance(entries,list) or len(entries)>16:
            raise ValueError('Invalid location list')
        candidates=[]
        for row in entries:
            point=row['position']
            if len(point)!=3 or any(type(v) is not int or abs(v)>=2000000 for v in point):
                raise ValueError('Invalid location')
            candidates.append((math.dist(origin[:2],point[:2]),point))
        if not candidates:
            return title+'：本轮尚未生成'
        distance,point=min(candidates)
        unit='辆' if key=='vehicles' else '个'
        return f'{title}：{len(candidates)} {unit}，最近约 {distance/100:.0f} 米\n坐标 X {point[0]/100:.1f}，Y {point[1]/100:.1f}'
    except (TypeError,ValueError,KeyError):
        return title+'：位置暂不可用'


def bot_hint(state):
    if state.get('bots_enabled')!='1':return '当前入口未启用机器人'
    phases={'descending':'空中下降','preparing':'准备','waiting':'等待','target':'静止靶','patrol':'步行巡逻','patrol_run':'跑步巡逻',
            'search':'搜索','investigate':'查看枪声','zone_run':'跑向安全区',
            'aim':'瞄准','chase':'追击','cooldown':'射击间隔','reload':'换弹','empty':'弹尽','dead':'已死亡',
            'loot':'搜补物资','heal':'使用药品','seek_cover':'寻找掩体',
            'follow_squad':'跟随队伍','squad_search':'配合队友搜索','zone_hold':'安全区内等待队伍',
            'downed':'已击倒，等待救援','rescue_squad':'靠近倒地队友','reviving':'正在扶起队友'}
    modes={'target':'静止练习靶','patrol':'巡逻（不反击）','combat':'对战'}
    result='当前模式：'+modes.get(state.get('bot_mode'),'等待同步')
    try:
        total=int(state.get('bots_total',0)); alive=int(state.get('bots_alive',0))
        if 0<=alive<=total<=63 and total:
            result+=f'\n机器人存活 {alive}/{total}'
        rows=json.loads(state.get('peers','[]'))
        if not isinstance(rows,list) or len(rows)>4:raise ValueError('Invalid peers')
        if not rows:return result+'\n等待落地并找到可站立的出生点'
        for row in rows:
            p=row['position'];hp=row['hp']
            if len(p)!=3 or any(type(v) is not int or abs(v)>=2000000 for v in p) or type(hp) is not int or not 0<=hp<=1000:
                raise ValueError('Invalid bot status')
            label='队友 ' if row.get('teammate') else ''
            result+=f'\n{label}{str(row["name"])[:32]}  HP {hp}  '+phases.get(row.get('phase'),'准备')
            result+=f'\nX {p[0]/100:.1f}，Y {p[1]/100:.1f}'
        return result
    except (TypeError,KeyError,ValueError):return result+'\n状态暂不可用'


class MailboxClient:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.sequence = 0
        self.pending = None
        self.token = None

    def state(self):
        path = self.directory / 'status.txt'
        for attempt in range(3):
            try:
                with path.open('rb') as source:
                    body = source.read(8193)
                break
            except PermissionError:
                # Windows can briefly lock the destination during atomic replacement.
                if attempt == 2:
                    raise
                time.sleep(.01)
        if len(body) > 8192:
            raise ValueError('状态文件大小无效')
        state = dict(line.split('=', 1) for line in body.decode('utf-8').splitlines() if '=' in line)
        token = state.get('token', '')
        if not re.fullmatch('[0-9a-f]{32}', token):
            raise ValueError('会话标识无效')
        if self.token is not None and self.token != token:
            raise ValueError('会话已经更换，请重新启动菜单')
        self.token = token
        acknowledged = int(state.get('seq', '0'))
        self.sequence = max(self.sequence, acknowledged)
        if self.pending is not None and acknowledged >= self.pending:
            self.pending = None
        return state

    def send(self, command):
        command = validate_command(command)
        state = self.state()
        action = command['action']
        if action in PRE_MATCH_CONTROLS:
            if state.get('connected') != '1' and state.get('ready') != '1':
                raise RuntimeError('等待游戏连接后再操作')
        elif state.get('ready') != '1':
            raise RuntimeError('等待角色进入地图后再操作')
        if self.pending is not None:
            raise RuntimeError('上一条操作正在等待服务回执')
        path = self.directory / 'commands.tsv'
        if path.stat().st_size > 260000:
            raise RuntimeError('本轮指令文件已满，请重新启动本轮服务')
        # A reopened overlay must not reuse a sequence already written but not
        # acknowledged. Only one overlay owns a session (Windows named mutex).
        for raw in path.read_text(encoding='ascii').splitlines():
            fields = raw.split('\t')
            if len(fields) == 7 and fields[0] == self.token:
                self.sequence = max(self.sequence, int(fields[1]))
        sequence = self.sequence + 1
        action = command['action']
        if action == 'weather':
            values = command['weather_id'], command['transition'], 0, 0
        elif action == 'weapon':
            values = command['template'], command['ammo'], command['distance'], command['count']
        elif action=='item':
            values=command['template'],0,command['distance'],command['count']
        elif action=='bots':
            values=command['mode'],0,0,0
        elif action=='bot_settings':
            # Zero in either optional field keeps that setting for older clients.
            pursuit=2-command['zone_pursuit'] if 'zone_pursuit' in command else 0
            rival_damage=command.get('rival_damage',-1)+1
            values=command['damage'],command['accuracy'],pursuit,rival_damage
        elif action=='time':
            values=command['hour'],0,0,0
        else:
            values = command['config'], 0, command['distance'], 0
        line = '\t'.join(map(str, (self.token, sequence, action, *values))) + '\n'
        with path.open('a', encoding='ascii', newline='') as output:
            output.write(line)
        self.sequence = self.pending = sequence
        return sequence
