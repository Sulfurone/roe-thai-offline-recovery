"""Window-lifecycle regression checks without opening a real desktop window."""
from contextlib import ExitStack
import ctypes
from types import SimpleNamespace,ModuleType
from unittest.mock import MagicMock,mock_open,patch
import queue
import os
import subprocess
import unittest
from ingame_overlay import Hotkey,Overlay,OverlayProcess,RawKeyboardPacket,VK_F6,Windows
from ingame_client import MailboxClient


class Variable:
    def __init__(self,value=None):self.value=value
    def get(self):return self.value
    def set(self,value):self.value=value
    def trace_add(self,*args):pass


def menu(preview=False,collapsed=False,hud_only=False):
    root=MagicMock()
    root.state.return_value='withdrawn'
    root.winfo_reqheight.return_value=600
    win=MagicMock()
    win.game_window.return_value=123
    win.active.return_value=True
    win.bounds.return_value=(100,100,1920,1080)
    win.user.IsIconic.return_value=False
    hotkey=SimpleNamespace(registered=True,raw_registered=False,events=queue.SimpleQueue())
    args=SimpleNamespace(preview=preview,collapsed=collapsed,session=None,parent_pid=None,game_pid=None,hud_only=hud_only)
    tk,ttk=ModuleType('tkinter'),ModuleType('tkinter.ttk')
    tk.Tk=lambda:root;tk.StringVar=tk.IntVar=Variable
    tk.Toplevel=MagicMock()
    entry_state={'value':'withdrawn'}
    entry=tk.Toplevel.return_value
    entry.state.side_effect=lambda:entry_state['value']
    entry.withdraw.side_effect=lambda:entry_state.update(value='withdrawn')
    entry.deiconify.side_effect=lambda:entry_state.update(value='normal')
    tk.TclError=type('TclError',(Exception,),{});tk.ttk=ttk
    for name in ('Style','Frame','Notebook','Label','Button','Combobox','Spinbox','Separator'):
        setattr(ttk,name,MagicMock())
    with ExitStack() as stack:
        stack.enter_context(patch('ingame_overlay.Windows',return_value=win))
        stack.enter_context(patch('ingame_overlay.Hotkey',return_value=hotkey))
        stack.enter_context(patch.dict('sys.modules',{'tkinter':tk,'tkinter.ttk':ttk}))
        overlay=Overlay(args)
    overlay.dropdown_open=lambda:False
    overlay.client=SimpleNamespace(state=lambda:{'ready':'0'},pending=None)
    return overlay


class IngameOverlayTests(unittest.TestCase):
    def test_launcher_hud_has_no_menu_entry_or_hotkey(self):
        overlay=menu(hud_only=True)
        overlay.show_match_hud=MagicMock()
        self.assertIsNone(overlay.hotkey)
        self.assertFalse(hasattr(overlay,'entry'))
        overlay.client.state=lambda:{'ready':'1','zone_countdown':'0,15','supply_drop':'incoming,200,300,4'}
        overlay.tick_hud()
        self.assertEqual([call.args[0] for call in overlay.show_match_hud.call_args_list],['circle','supply'])
        overlay.root.deiconify.assert_not_called()
        overlay.root.bind.assert_not_called()

    def test_raw_input_only_queues_f6_down_edges_in_game(self):
        hotkey = Hotkey.__new__(Hotkey)
        hotkey.windows = MagicMock()
        hotkey.events = queue.SimpleQueue()
        hotkey.active = MagicMock(return_value=False)
        hotkey.raw_pressed = set()
        hotkey.packet = RawKeyboardPacket()
        read = hotkey.windows.user.GetRawInputData
        read.return_value = ctypes.sizeof(hotkey.packet)
        hotkey.packet.header.type = 1
        hotkey.packet.header.device = 123

        hotkey.packet.key = VK_F6
        hotkey.receive_raw_f6(10)
        hotkey.active.return_value = True
        hotkey.receive_raw_f6(11)
        self.assertTrue(hotkey.events.empty())

        hotkey.packet.flags = 1
        hotkey.receive_raw_f6(12)
        hotkey.packet.flags = 0
        hotkey.packet.key = ord('A')
        hotkey.receive_raw_f6(13)
        self.assertTrue(hotkey.events.empty())

        hotkey.packet.key = VK_F6
        hotkey.receive_raw_f6(14)
        hotkey.receive_raw_f6(15)
        self.assertEqual(hotkey.events.get_nowait(), 'raw-input')
        self.assertTrue(hotkey.events.empty())
        hotkey.packet.flags = 1
        hotkey.receive_raw_f6(16)
        hotkey.packet.flags = 0
        hotkey.receive_raw_f6(17)
        self.assertEqual(hotkey.events.get_nowait(), 'raw-input')

    def test_raw_f6_opens_and_closes_once_without_polling_legacy_key_state(self):
        overlay = menu()
        overlay.tick()
        overlay.hotkey.raw_registered = True
        overlay.hotkey.events.put('raw-input')
        overlay.poll_f6()
        self.assertTrue(overlay.expanded)
        overlay.hotkey.events.put('raw-input')
        overlay.poll_f6()
        self.assertFalse(overlay.expanded)
        overlay.win.user.GetAsyncKeyState.assert_not_called()

    def test_overlay_process_does_not_inherit_server_lifetime_pipe(self):
        with patch('ingame_overlay.sys.platform', 'win32'), \
                patch.object(subprocess, 'CREATE_NO_WINDOW', 0x08000000, create=True), \
                patch('pathlib.Path.open', mock_open()), \
                patch('ingame_overlay.subprocess.Popen') as popen:
            popen.return_value.poll.return_value = 0
            with OverlayProcess('.'):
                self.assertEqual(popen.call_args.kwargs['stdin'], subprocess.DEVNULL)

    def test_mailbox_retries_a_windows_replace_collision(self):
        client=MailboxClient('.')
        opened=mock_open(read_data=b'token='+b'a'*32+b'\nready=1\n')
        with patch('pathlib.Path.open',side_effect=[PermissionError,opened.return_value]) as read:
            self.assertEqual(client.state()['ready'],'1')
        self.assertEqual(read.call_count,2)

    def test_match_hud_places_shrink_countdown_without_opening_menu(self):
        overlay=menu()
        overlay.show_match_hud=MagicMock()
        overlay.client.state=lambda:{'ready':'1','zone_countdown':'2,65'}
        overlay.tick()
        overlay.show_match_hud.assert_any_call('circle','缩圈结束  01:05','158x30+1838+842')
        overlay.client.state=lambda:{'ready':'1','zone_countdown':'3,0'}
        overlay.tick()
        overlay.show_match_hud.assert_any_call('circle','安全区已闭合','158x30+1838+842')
        overlay.root.focus_force.assert_not_called()
        self.assertFalse(overlay.expanded)
        overlay.win.active.return_value=False
        overlay.tick()
        overlay.show_match_hud.assert_any_call('circle','',None)

    def test_supply_hud_shows_countdown_and_coordinates_without_stealing_focus(self):
        overlay=menu()
        overlay.show_match_hud=MagicMock()
        overlay.client.state=lambda:{'ready':'1','supply_drop':'incoming,330200,147800,11'}
        overlay.tick()
        geometry='278x30+1718+807'
        overlay.show_match_hud.assert_any_call('supply','空投 11 秒后落地　X 3302　Y 1478',geometry)
        overlay.client.state=lambda:{'ready':'1','supply_drop':'landed,330200,147800,0'}
        overlay.tick()
        overlay.show_match_hud.assert_any_call('supply','空投已落地　X 3302　Y 1478',geometry)
        overlay.win.active.return_value=False
        overlay.tick()
        overlay.show_match_hud.assert_any_call('supply','',None)
        overlay.root.focus_force.assert_not_called()
    def test_gameplay_starts_hidden_in_both_legacy_launch_modes(self):
        for collapsed in (False,True):
            overlay=menu(collapsed=collapsed)
            self.assertFalse(overlay.expanded)
            overlay.root.withdraw.assert_called_once_with()
            overlay.root.deiconify.assert_not_called()
            overlay.root.focus_force.assert_not_called()
        self.assertTrue(menu(preview=True).expanded)

    def test_ground_readiness_and_game_refocus_never_map_a_closed_menu(self):
        overlay=menu()
        for ready in ('0','1','0','1'):
            overlay.client.state=lambda ready=ready:{'ready':ready,'position':'10,20,6501'}
            overlay.tick()
        self.assertTrue(overlay.was_ready)
        overlay.root.deiconify.assert_not_called()
        overlay.root.lift.assert_not_called()
        overlay.root.focus_force.assert_not_called()
        overlay.root.geometry.assert_not_called()
        overlay.win.user.SetForegroundWindow.assert_not_called()
        overlay.win.no_activate.assert_called_once()
        overlay.entry.focus_force.assert_not_called()
        overlay.entry.deiconify.assert_called_once_with()

    def test_mouse_entry_hides_outside_game_and_never_opens_the_panel_on_return(self):
        overlay=menu();overlay.tick()
        self.assertEqual(overlay.entry.state(),'normal')
        overlay.win.active.return_value=False
        overlay.tick()
        self.assertEqual(overlay.entry.state(),'withdrawn')
        overlay.win.active.return_value=True
        overlay.tick()
        self.assertEqual(overlay.entry.state(),'normal')
        overlay.root.deiconify.assert_not_called()
        overlay.root.focus_force.assert_not_called()

    def test_death_displays_rank_in_collapsed_entry_without_taking_focus(self):
        overlay=menu();overlay.tick()
        overlay.client.state=lambda:{'ready':'0','round_state':'lost','round_placement':'64','round_size':'64'}
        overlay.tick()
        result='本地对局结算 · 已淘汰\n第 64 名 / 共 64 人'
        self.assertEqual(overlay.entry_text.get(),result)
        self.assertEqual(overlay.status.get(),result)
        self.assertEqual(overlay.entry.state(),'normal')
        overlay.entry.geometry.assert_called_with('260x64+1736+145')
        self.assertFalse(overlay.expanded)
        overlay.root.deiconify.assert_not_called()
        overlay.root.focus_force.assert_not_called()

    def test_explicit_open_close_hides_window_and_ready_does_not_reopen_it(self):
        overlay=menu();overlay.game=123
        overlay.toggle()
        self.assertTrue(overlay.expanded)
        overlay.root.deiconify.assert_called_once_with()
        overlay.root.focus_force.assert_called_once_with()
        overlay.root.state.return_value='normal'
        overlay.toggle()
        self.assertFalse(overlay.expanded)
        self.assertEqual(overlay.root.withdraw.call_count,2)
        overlay.win.user.SetForegroundWindow.assert_called_once_with(123)
        overlay.root.state.return_value='withdrawn'
        overlay.client.state=lambda:{'ready':'1'}
        overlay.tick()
        self.assertEqual(overlay.root.deiconify.call_count,1)
        self.assertEqual(overlay.root.focus_force.call_count,1)

    def test_f6_fallback_flushes_focus_entry_then_accepts_quick_taps_and_edges(self):
        overlay=menu();overlay.game=123;overlay.request_toggle=MagicMock()
        overlay.win.user.GetAsyncKeyState.side_effect=[1,1,0x8000,0x8000,0,0x8000]
        for _ in range(6):overlay.poll_f6()
        self.assertEqual(overlay.request_toggle.call_count,3)
        overlay.request_toggle.assert_called_with('key-state')

    def test_game_sibling_or_owned_window_is_active_without_accepting_unrelated_apps(self):
        win=Windows.__new__(Windows);win.user=MagicMock()
        win.user.GetForegroundWindow.return_value=124
        win.user.GetAncestor.return_value=124
        ids={123:77,124:77}
        win.user.GetWindowThreadProcessId.side_effect=lambda hwnd,out:setattr(out._obj,'value',ids.get(hwnd,0))
        self.assertTrue(win.active(123))
        ids[124]=os.getpid();self.assertTrue(win.active(123))
        ids[124]=78;self.assertFalse(win.active(123))
        win.user.GetAncestor.return_value=123;self.assertTrue(win.active(123))
        self.assertFalse(win.active(None))

    def test_compact_mouse_entry_uses_no_activate_style_without_foreground_calls(self):
        win=Windows.__new__(Windows);win.user=MagicMock()
        win.user.GetAncestor.return_value=123
        win.user.GetWindowLongW.return_value=0x100
        win.user.SetWindowLongW.return_value=0x100
        win.no_activate(124)
        win.user.SetWindowLongW.assert_called_once_with(123,-20,0x08000180)
        win.user.SetForegroundWindow.assert_not_called()


if __name__=='__main__':unittest.main()
