import ctypes
from ctypes import wintypes


# 必须在创建 Tk 窗口及调用任何屏幕坐标 API 前启用 Per-Monitor DPI Aware V2。
# 在该模式下，鼠标坐标统一使用虚拟桌面的物理像素，不再手动乘除缩放率。
try:
    _set_dpi_context = ctypes.windll.user32.SetProcessDpiAwarenessContext
    _set_dpi_context.argtypes = [ctypes.c_void_p]
    _set_dpi_context.restype = wintypes.BOOL
    if not _set_dpi_context(ctypes.c_void_p(-4)):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        raise ctypes.WinError()
except Exception:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

import tkinter as tk
from tkinter import simpledialog, messagebox, ttk
from pynput import mouse, keyboard as pynput_keyboard
from pynput.mouse import Button, Controller as MouseController
from pynput.keyboard import Controller as KeyController, Key
import threading
import time
import os
import keyboard as kb  # 全局热键注册 + 一次性按键捕获（read_hotkey）；需要管理员权限
import pyautogui
from collections import namedtuple
# 职责边界：录制/持续监听用 pynput（跨平台、Listener 回调模型，
# on_click/on_press/on_release 三个独立回调）；全局热键和
# 「请按下新组合键」式一次性捕获用 keyboard（kb.read_hotkey 等）。
# 两者功能有重叠但不要混用同一场景——除非确定收益大于重构成本，不要合并。


mouse_ctrl = MouseController()
key_ctrl = KeyController()


recording = False
playing = False
task_state = "idle"  # idle / recording / stopping_record / playing
state_lock = threading.Lock()
record_start_after_id = None
playback_thread = None
events = []  # 每项: [delay, etype, data]  注意用 list 不是 tuple，方便原地编辑
record_start_time = 0
current_name = None


# 回放状态打包成不可变元组，整体替换引用而非分字段改写，
# 这样 flag_issue 等读取方一次性引用赋值就是天然原子的，
# 不会读到“时间戳对了但动作名对不上”这种半新半旧的组合。
PlayStatus = namedtuple("PlayStatus", ["delay", "action"])
current_play_status = PlayStatus(0.0, "")
play_start_index = 0  # 断点续播：从 events 的第几条开始


# 回放倍速（仅临时生效，不写入 config.txt）。
# 1.0 = 正常速度，>1 加速，<1 减速。只缩放事件之间的等待时间，
# 不动 smooth_move_relative 的轨迹节奏（方案 A：轨迹速度恒定，只调间隔）。
playback_speed = 1.0
MIN_SPEED = 0.1
MAX_SPEED = 100.0
accelerate_drag = False  # 勾选后，拖拽动作本身的时长也随倍速缩放；不勾选时拖拽保持录制时的真实节奏


def compute_move_params(distance):
    """按移动距离决定平滑移动该用多少步、每步多久。
    距离越短，步数和单步延迟都收缩，节省近距离点击所需的时间；
    但设下限避免退化成瞬移（瞬移会破坏录制时要的自然轨迹感）。"""
    if distance < 30:
        steps = 4
    elif distance < 150:
        steps = 8
    elif distance < 500:
        steps = 15
    else:
        steps = 20  # 长距离适当增加步数，避免插值太稀疏显得生硬
    step_delay = max(0.003, min(0.008, distance / 20000))  # 3ms~8ms 之间按距离线性给
    return steps, step_delay

def estimate_move_duration(distance=0.0):
    """估算一次完整点击动作（按距离自适应的平滑移动 + 点击前等待 + click 内部 up/down 间隔）
    最少需要多久，作为高倍速时事件间隔的安全下限，避免下一个点击在
    上一个点击的轨迹还没播完时就被触发，导致动作糊在一起。距离越短，下限越小。"""
    steps, step_delay = compute_move_params(distance)
    return steps * step_delay + 0.05 + 0.02

MIN_INTERVAL_FLOOR = estimate_move_duration(0.0)  # 距离为 0 时的最小安全间隔，作为其他场合（如 drag）的兼底值


mouse_listener = None
key_listener = None


BTN_MAP = {'Button.left': Button.left, 'Button.right': Button.right, 'Button.middle': Button.middle}


RECORD_DIR = "recordings"
os.makedirs(RECORD_DIR, exist_ok=True)
CONFIG_PATH = "config.txt"
FLAG_LOG_PATH = "flags.log"


DEFAULT_HOTKEYS = {
    "record": "alt+7",
    "play": "alt+8",
    "flag": "alt+f",
}


# ===== 配置读写 =====
def load_config():
    alpha = 0.9
    pin = False
    hotkeys = dict(DEFAULT_HOTKEYS)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("ALPHA="):
                        alpha = float(line.split("=", 1)[1])
                    elif line.startswith("PIN="):
                        pin = line.split("=", 1)[1].strip().lower() == "true"
                    elif line.startswith("HOTKEY_RECORD="):
                        hotkeys["record"] = line.split("=", 1)[1]
                    elif line.startswith("HOTKEY_PLAY="):
                        hotkeys["play"] = line.split("=", 1)[1]
                    elif line.startswith("HOTKEY_FLAG="):
                        hotkeys["flag"] = line.split("=", 1)[1]
        except Exception:
            pass
    return alpha, pin, hotkeys

def save_config():
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write(f"ALPHA={ALPHA}\n")
        f.write(f"PIN={PINNED}\n")
        f.write(f"HOTKEY_RECORD={HOTKEYS['record']}\n")
        f.write(f"HOTKEY_PLAY={HOTKEYS['play']}\n")
        f.write(f"HOTKEY_FLAG={HOTKEYS['flag']}\n")

ALPHA, PINNED, HOTKEYS = load_config()


def toggle_pin():
    global PINNED
    PINNED = not PINNED
    root.attributes('-topmost', PINNED)
    save_config()
    menubar.entryconfig(0, label=("📌 取消置顶" if PINNED else "📌 置顶"))

# ===== SendInput 底层鼠标模拟 =====
user32 = ctypes.windll.user32
shcore = ctypes.windll.shcore


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

# MonitorFromPoint + GetDpiForMonitor 每次按坐标查询，不缓存旧比例。
# 坐标始终是物理像素；DPI 数值用于确认目标显示器环境，不再参与坐标乘除。
MONITOR_DEFAULTTONEAREST = 2
MDT_EFFECTIVE_DPI = 0
CURRENT_DPI = (96, 96)


def get_monitor_dpi(x, y):
    global CURRENT_DPI
    try:
        monitor_from_point = user32.MonitorFromPoint
        monitor_from_point.argtypes = [POINT, wintypes.DWORD]
        monitor_from_point.restype = wintypes.HANDLE
        monitor = monitor_from_point(POINT(int(x), int(y)), MONITOR_DEFAULTTONEAREST)
        if not monitor:
            return CURRENT_DPI

        get_dpi = shcore.GetDpiForMonitor
        get_dpi.argtypes = [
            wintypes.HANDLE, ctypes.c_int,
            ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)
        ]
        get_dpi.restype = ctypes.c_long
        dpi_x, dpi_y = wintypes.UINT(), wintypes.UINT()
        result = get_dpi(monitor, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
        if result == 0 and dpi_x.value and dpi_y.value:
            CURRENT_DPI = (dpi_x.value, dpi_y.value)
    except Exception:
        # DPI 查询失败时不做猜测或缩放，仍按物理像素坐标操作。
        pass
    return CURRENT_DPI

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG))]

class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("mi", MOUSEINPUT)]

# DPI-aware 模式下，GetCursorPos / SetCursorPos 使用虚拟桌面的物理像素坐标。
# 使用绝对定位，避免 SendInput 相对移动受到鼠标速度和加速度设置影响。
def set_mouse_position(x, y):
    if not user32.SetCursorPos(int(x), int(y)):
        raise ctypes.WinError()

def send_mouse_click(down_flag, up_flag):
    extra = ctypes.pointer(wintypes.ULONG(0))
    inp_down = INPUT(type=0, mi=MOUSEINPUT(0, 0, 0, down_flag, 0, extra))
    inp_up = INPUT(type=0, mi=MOUSEINPUT(0, 0, 0, up_flag, 0, extra))
    user32.SendInput(1, ctypes.pointer(inp_down), ctypes.sizeof(INPUT))
    time.sleep(0.02)
    user32.SendInput(1, ctypes.pointer(inp_up), ctypes.sizeof(INPUT))

def smooth_move_relative(target_x, target_y, steps=15, step_delay=0.008):
    # 参数名暂时保留以兼容现有调用；目标坐标实际为物理屏幕绝对坐标。
    start_x, start_y = mouse_ctrl.position
    for i in range(1, steps + 1):
        ratio = i / steps
        next_x = round(start_x + (target_x - start_x) * ratio)
        next_y = round(start_y + (target_y - start_y) * ratio)
        set_mouse_position(next_x, next_y)
        time.sleep(step_delay)

# ===== 录制 =====
pending_mouse = None


def on_click(x, y, button, pressed):
    global pending_mouse
    if not recording:
        return
    if button not in (Button.left, Button.middle, Button.right):
        return
    btn_name = 'left' if button == Button.left else ('right' if button == Button.right else 'middle')
    now = time.time()
    if pressed:
        get_monitor_dpi(x, y)  # 记录时实时识别鼠标所在显示器的 DPI
        pending_mouse = (now, x, y, btn_name)
        return
    if pending_mouse is None:
        return
    start_time, x1, y1, start_btn = pending_mouse
    pending_mouse = None
    if start_btn != btn_name:
        return
    distance = ((x - x1) ** 2 + (y - y1) ** 2) ** 0.5
    delay = start_time - record_start_time
    duration = max(0.0, now - start_time)
    if distance > 5:
        events.append([delay, 'drag', (x1, y1, x, y, btn_name, duration)])
        events.sort(key=lambda event: event[0])
    else:
        events.append([delay, 'click', (x1, y1, btn_name)])
        events.sort(key=lambda event: event[0])

def on_press(key):
    if recording:
        now = time.time()
        events.append([now - record_start_time, 'kdown', str(key).replace("'", "")])

def on_release(key):
    if recording:
        now = time.time()
        events.append([now - record_start_time, 'kup', str(key).replace("'", "")])

def toggle_record():
    # 快捷键回调可能来自后台线程，统一把 Tk 操作交给主线程。
    root.after(0, _toggle_record_main)

def _toggle_record_main():
    with state_lock:
        current_state = task_state
    if current_state == "recording":
        do_stop_record(stop_source="hotkey")
    elif current_state == "idle":
        do_start_record()
    else:
        status_label.config(text="状态：请先结束当前回放或录制任务", fg='orange')

def record_button_action():
    """区分鼠标按钮停止与快捷键停止。"""
    with state_lock:
        current_state = task_state
    if current_state == "recording":
        do_stop_record(stop_source="button")
    elif current_state == "idle":
        do_start_record()
    else:
        status_label.config(text="状态：请先结束当前回放或录制任务", fg='orange')

def remove_record_stop_input(stop_source):
    """移除结束录制所用的那次鼠标点击或快捷键按键，不碰其他动作。"""
    if stop_source == "button":
        for i in range(len(events) - 1, -1, -1):
            if events[i][1] == "click":
                events.pop(i)
                break
        return

    if stop_source == "hotkey":
        aliases = {
            "alt": {"Key.alt", "Key.alt_l", "Key.alt_r"},
            "ctrl": {"Key.ctrl", "Key.ctrl_l", "Key.ctrl_r"},
            "shift": {"Key.shift", "Key.shift_l", "Key.shift_r"},
            "win": {"Key.cmd", "Key.cmd_l", "Key.cmd_r"},
        }
        for token in HOTKEYS["record"].lower().split("+"):
            names = aliases.get(token, {token})
            down_index = None
            for i in range(len(events) - 1, -1, -1):
                if events[i][1] == "kdown" and events[i][2].lower() in {n.lower() for n in names}:
                    down_index = i
                    break
            if down_index is None:
                continue
            key_name = events[down_index][2]
            events.pop(down_index)
            for i in range(down_index, len(events)):
                if events[i][1] == "kup" and events[i][2] == key_name:
                    events.pop(i)
                    break

def do_start_record():
    global recording, events, mouse_listener, key_listener, current_name
    global record_start_time, record_start_after_id, task_state

    with state_lock:
        if task_state != "idle":
            status_label.config(text="状态：已有录制或回放任务正在运行", fg='orange')
            return False
        task_state = "recording"
        recording = False
        events = []
        current_name = None
        record_start_after_id = None

    save_btn.pack_forget()
    record_btn.config(text=f"停止录制 ({HOTKEYS['record']})")
    update_ui_state()
    status_label.config(text="状态：准备录制...", fg='orange')

    def begin():
        global recording, record_start_time, record_start_after_id
        with state_lock:
            if task_state != "recording":
                return
            recording = True
            record_start_time = time.time()
            record_start_after_id = None
        status_label.config(text="状态：录制中...", fg='orange')

    try:
        mouse_listener = mouse.Listener(on_click=on_click)
        key_listener = pynput_keyboard.Listener(on_press=on_press, on_release=on_release)
        mouse_listener.start()
        key_listener.start()
        record_start_after_id = root.after(300, begin)
        return True
    except Exception as exc:
        recording = False
        for listener in (mouse_listener, key_listener):
            if listener:
                try:
                    listener.stop()
                except Exception:
                    pass
        with state_lock:
            mouse_listener = None
            key_listener = None
            task_state = "idle"
        record_btn.config(text=f"开始录制 ({HOTKEYS['record']})")
        status_label.config(text=f"状态：无法启动录制：{exc}", fg='red')
        update_ui_state()
        return False

def do_stop_record(stop_source="hotkey"):
    global recording, mouse_listener, key_listener, record_start_after_id, task_state

    with state_lock:
        if task_state != "recording":
            return
        task_state = "stopping_record"
        recording = False
        pending_after = record_start_after_id
        record_start_after_id = None
        listeners = (mouse_listener, key_listener)

    if pending_after is not None:
        try:
            root.after_cancel(pending_after)
        except Exception:
            pass

    for listener in listeners:
        if listener:
            try:
                listener.stop()
            except Exception:
                pass
    for listener in listeners:
        if listener and listener.ident is not None and listener.ident != threading.get_ident():
            try:
                listener.join()
            except Exception:
                pass

    remove_record_stop_input(stop_source)

    with state_lock:
        mouse_listener = None
        key_listener = None
        task_state = "idle"

    record_btn.config(text=f"开始录制 ({HOTKEYS['record']})")
    if events:
        save_btn.pack(pady=(5, 5), fill='x', padx=20, after=record_btn)
    status_label.config(text=f"状态：已录制 {len(events)} 个动作", fg='blue')
    update_ui_state()

# ===== 回放 =====
def resolve_key(k):
    """将录制或插入时保存的按键名称解析为 pynput 可识别的键对象/字符。"""
    if not isinstance(k, str) or not k.strip():
        raise ValueError(f"无效按键名称: {k!r}")

    token = k.strip().lower()

    # keyboard.read_hotkey 常返回 ctrl/shift/alt 等短名称；
    # 将修饰键和常见特殊键统一映射到 pynput.keyboard.Key。
    aliases = {
        "ctrl": "ctrl_l",
        "control": "ctrl_l",
        "shift": "shift_l",
        "alt": "alt_l",
        "win": "cmd",
        "windows": "cmd",
        "space": "space",
        "enter": "enter",
        "return": "enter",
        "esc": "esc",
        "escape": "esc",
        "tab": "tab",
        "backspace": "backspace",
        "delete": "delete",
        "insert": "insert",
        "home": "home",
        "end": "end",
        "page_up": "page_up",
        "page_down": "page_down",
        "up": "up",
        "down": "down",
        "left": "left",
        "right": "right",
    }

    if token.startswith("key."):
        attr = token.split(".", 1)[1]
    else:
        attr = aliases.get(token, token)

    # 只有 Key 中确实存在的名称才转成特殊键；普通字符仍作为字符串交给 Controller。
    if hasattr(Key, attr):
        return getattr(Key, attr)

    if token.startswith("key.") or token in aliases:
        raise ValueError(f"未知特殊键: {k}")

    if len(token) == 1:
        return token
    raise ValueError(f"未知按键名称: {k}")

def update_play_status():
    status = current_play_status  # 单次引用读取，天然原子
    play_status_label.config(text=f"{status.delay:.2f}s")
    play_action_label.config(text=status.action)
    if playing:
        root.after(100, update_play_status)

def update_ui_state():
    """统一管理空闲、录制、回放三种状态下的主界面控件。"""
    with state_lock:
        current_state = task_state

    is_playing = current_state == "playing"
    is_recording = current_state in ("recording", "stopping_record")
    show_save = bool(events) and current_name is None and not is_playing and not is_recording

    # 先隐藏所有由状态管理的控件，再按状态统一恢复，避免 pack 顺序错乱。
    managed_widgets = (
        record_btn, save_btn, play_btn, flag_btn,
        loop_label, loop_entry, speed_label, speed_row, saved_label, record_combo,
        preview_label, btn_frame, play_status_label, play_action_label, status_label
    )
    for widget in managed_widgets:
        widget.pack_forget()

    if not is_playing:
        record_btn.pack(pady=5, fill='x', padx=20)
    if show_save:
        save_btn.pack(pady=5, fill='x', padx=20)
    if not is_recording:
        play_btn.pack(pady=5, fill='x', padx=20)

    if is_playing:
        speed_label.pack()
        speed_row.pack()
        flag_btn.pack(pady=5, fill='x', padx=20)
        play_status_label.pack(pady=(10, 0))
        play_action_label.pack(pady=(0, 0))
    else:
        loop_label.pack()
        loop_entry.pack()
        speed_label.pack()
        speed_row.pack()
        saved_label.pack(pady=(10, 0))
        record_combo.pack(fill='x', padx=20)
        preview_label.pack(fill='x', padx=20, pady=(2, 0))
        btn_frame.pack(pady=5, fill='x', padx=20)

    status_label.pack(pady=15)

def play_once():
    """从 play_start_index 开始执行 events；WAIT/FAST 已在保存前压平进时间戳。
    返回本次回放中被跳过的特殊键列表 [(delay, key_name), ...]，由调用方汇总提示。"""
    global playing, current_play_status
    skipped_keys = []
    last_t = events[play_start_index][0] if play_start_index < len(events) else 0
    for delay, etype, data in events[play_start_index:]:
        if not playing:
            break

        raw_interval = max(0.0, delay - last_t)
        is_key_event = etype in ('kdown', 'kup')

        if raw_interval == 0:
            scaled_interval = 0
        elif is_key_event:
            # 键盘事件保留原始细粒度间隔，避免组合键按下/释放被鼠标安全间隔拉长。
            scaled_interval = raw_interval / playback_speed
        else:
            # 鼠标动作（click/drag）的安全下限按这次实际移动距离动态算，
            # 距离越短下限越小，近距离点击能被压得更快，而不是统一套用长距离的保守值。
            if etype == 'click':
                target_x, target_y = data[0], data[1]
            elif etype == 'drag':
                target_x, target_y = data[0], data[1]  # 拖拽先移动到起点，下限按起点距离算
            else:
                target_x, target_y = None, None
            if target_x is not None:
                cur_x, cur_y = mouse_ctrl.position
                distance = ((target_x - cur_x) ** 2 + (target_y - cur_y) ** 2) ** 0.5
                min_interval = estimate_move_duration(distance)
            else:
                min_interval = MIN_INTERVAL_FLOOR
            scaled_interval = max(min_interval, raw_interval / playback_speed)

        wait_until = time.monotonic() + scaled_interval
        while playing and time.monotonic() < wait_until:
            time.sleep(min(0.05, max(0, wait_until - time.monotonic())))
        if not playing:
            break
        last_t = delay

        if etype == 'click':
            x, y, btn = data
            current_play_status = PlayStatus(delay, f"click ({x},{y},{btn})")
            get_monitor_dpi(x, y)  # 刷新目标所在显示器的 DPI；坐标本身保持物理像素
            cur_x, cur_y = mouse_ctrl.position
            click_distance = ((x - cur_x) ** 2 + (y - cur_y) ** 2) ** 0.5
            click_steps, click_step_delay = compute_move_params(click_distance)
            smooth_move_relative(x, y, steps=click_steps, step_delay=click_step_delay)
            time.sleep(0.05)
            if not playing:
                break
            mouse_ctrl.click(BTN_MAP.get(f'Button.{btn}', Button.left))
        elif etype == 'drag':
            x1, y1, x2, y2, btn, duration = data
            current_play_status = PlayStatus(delay, f"drag ({x1},{y1}) -> ({x2},{y2},{btn})")
            get_monitor_dpi(x1, y1)
            get_monitor_dpi(x2, y2)
            start_x, start_y = int(x1), int(y1)
            end_x, end_y = int(x2), int(y2)
            mouse_button = BTN_MAP.get(f'Button.{btn}', Button.left)
            cur_x, cur_y = mouse_ctrl.position
            approach_distance = ((start_x - cur_x) ** 2 + (start_y - cur_y) ** 2) ** 0.5
            approach_steps, approach_step_delay = compute_move_params(approach_distance)
            smooth_move_relative(start_x, start_y, steps=approach_steps, step_delay=approach_step_delay)
            if not playing:
                break
            mouse_ctrl.press(mouse_button)
            try:
                # 默认拖拽速度按录制时的 duration 反算，保留拖拽动作的真实节奏；
                # 勾选「加速拖拽」后 duration 也除以倍速，跟着一起变快。
                effective_duration = duration / playback_speed if accelerate_drag else duration
                drag_steps = max(5, min(60, int(effective_duration * 30) or 5))
                drag_step_delay = max(0.001, min(0.02, effective_duration / drag_steps))
                smooth_move_relative(end_x, end_y, steps=drag_steps, step_delay=drag_step_delay)
            finally:
                mouse_ctrl.release(mouse_button)
        elif etype == 'kdown':
            current_play_status = PlayStatus(delay, f"kdown {data}")
            try:
                key_ctrl.press(resolve_key(data))
            except Exception:
                skipped_keys.append((delay, data))
        elif etype == 'kup':
            current_play_status = PlayStatus(delay, f"kup {data}")
            try:
                key_ctrl.release(resolve_key(data))
            except Exception:
                skipped_keys.append((delay, data))
    return skipped_keys

def _play_ui_started():
    play_btn.config(text=f"停止回放 ({HOTKEYS['play']})")
    status_label.config(text="状态：回放中...", fg='green')
    update_ui_state()
    update_play_status()

def _play_ui_finished():
    play_btn.config(text=f"开始回放 ({HOTKEYS['play']})")
    status_label.config(text="状态：回放结束", fg='black')
    update_ui_state()

def play_loop(max_loops):
    global playing, task_state, playback_thread
    all_skipped = []
    try:
        root.after(0, _play_ui_started)
        loop_count = 0
        while playing and (max_loops == 0 or loop_count < max_loops):
            all_skipped.extend(play_once())
            loop_count += 1
    except Exception as exc:
        root.after(0, lambda err=str(exc): status_label.config(text=f"状态：回放异常：{err}", fg='red'))
    finally:
        with state_lock:
            playing = False
            if task_state == "playing":
                task_state = "idle"
            playback_thread = None
        root.after(0, _play_ui_finished)
        if all_skipped:
            lines = "\n".join(f"{d:.2f}s: {k}" for d, k in all_skipped)
            root.after(0, lambda msg=lines: messagebox.showwarning(
                "部分按键未能回放",
                f"以下特殊键在当前环境下无法解析/回放，已跳过：\n\n{msg}"
            ))

def start_playback_from_index(index):
    """所有回放入口必须经过这里；同一时刻只允许一个录制/回放任务。"""
    global playing, play_start_index, playback_thread, task_state

    if not events:
        status_label.config(text="状态：还没有录制内容", fg='red')
        return False

    try:
        max_loops = int(loop_entry.get() or 1)
        if max_loops < 0:
            raise ValueError
    except (TypeError, ValueError):
        status_label.config(text="状态：循环次数必须是非负整数", fg='red')
        return False

    with state_lock:
        if task_state != "idle":
            status_label.config(text="状态：已有录制或回放任务正在运行", fg='orange')
            return False
        if not 0 <= index < len(events):
            status_label.config(text="状态：回放起点无效", fg='red')
            return False
        task_state = "playing"
        playing = True
        play_start_index = index

    try:
        worker = threading.Thread(target=play_loop, args=(max_loops,), daemon=True)
        playback_thread = worker
        worker.start()
        return True
    except Exception as exc:
        with state_lock:
            playing = False
            task_state = "idle"
            playback_thread = None
        status_label.config(text=f"状态：无法启动回放：{exc}", fg='red')
        update_ui_state()
        return False

def _toggle_play_main():
    with state_lock:
        current_state = task_state
    if current_state == "playing":
        do_stop_play()
    elif current_state == "idle":
        do_start_play()
    else:
        status_label.config(text="状态：请先结束当前录制任务", fg='orange')

def toggle_play():
    # 快捷键回调可能来自后台线程，统一把 Tk 操作交给主线程。
    root.after(0, _toggle_play_main)

def do_start_play():
    start_playback_from_index(0)

def do_stop_play():
    global playing
    with state_lock:
        if task_state != "playing":
            return
        playing = False
    play_btn.config(text=f"开始回放 ({HOTKEYS['play']})")
    status_label.config(text="状态：正在停止回放...", fg='red')

def flag_issue():
    if not playing:
        status_label.config(text="状态：当前没有在回放，无法标记", fg='red')
        return
    snap = current_play_status  # 单次引用读取，与 play_once 的写入互不交错
    with open(FLAG_LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"[{current_name or '未命名'}] 时间={snap.delay:.4f}s 动作={snap.action}\n")
    status_label.config(text=f"状态：已标记问题点 @ {snap.delay:.2f}s", fg='orange')

# ===== wait / fast 事件的"压平"逻辑 =====
def apply_wait_fast_and_flatten(raw_events):
    """
    raw_events 中可能包含 wait（增加后续事件延迟）和 fast（减少后续事件延迟）。
    这个函数把它们"烘焙"进实际时间戳，生成一份只含 click/kdown/kup 的扁平化列表用于回放，
    同时保留原始 raw_events（含 wait/fast 标记行）用于编辑器显示和保存。
    """
    flattened = []
    offset = 0.0
    for delay, etype, data in raw_events:
        if etype == 'wait':
            offset += float(data)
            continue
        if etype == 'fast':
            offset -= float(data)
            continue
        flattened.append([delay + offset, etype, data])
    return flattened

def validate_wait_fast_timeline(raw_events):
    """检查 WAIT/FAST 压平后的时间轴是否有效。"""
    try:
        flattened = apply_wait_fast_and_flatten(raw_events)
        previous_time = 0.0
        for delay, etype, data in flattened:
            timestamp = float(delay)
            if timestamp != timestamp or timestamp in (float("inf"), float("-inf")):
                return False, "时间轴包含无效数值"
            if timestamp < 0:
                return False, "FAST 过大：会使后续事件出现负时间戳"
            if timestamp < previous_time - 1e-9:
                return False, "FAST 过大：会导致事件时间顺序倒退"
            previous_time = timestamp
    except (TypeError, ValueError, OverflowError):
        return False, "WAIT/FAST 参数无效，请检查输入"
    return True, ""

# ===== 保存/加载：多套命名文件（带备注，含 wait/fast）=====
def save_record():
    global current_name
    if not events:
        status_label.config(text="状态：没有可保存的内容", fg='red')
        return
    default = current_name or ""
    name = simpledialog.askstring("保存录制", "给这套动作起个名字：", initialvalue=default, parent=root)
    if not name:
        return

    old_note = ""
    old_path = os.path.join(RECORD_DIR, f"{name}.txt")
    if os.path.exists(old_path):
        with open(old_path, "r", encoding="utf-8") as f:
            first_line = f.readline().strip()
            if first_line.startswith("#"):
                old_note = first_line[1:].strip()

    note = simpledialog.askstring("备注", "给这套动作加个说明（可留空）：", initialvalue=old_note, parent=root)
    if note is None:
        note = ""

    current_name = name
    path = os.path.join(RECORD_DIR, f"{name}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"# {note}\n")
        for delay, etype, data in events:
            if etype == 'click':
                x, y, btn = data
                f.write(f"{delay:.4f} | click | {x}, {y}, {btn}\n")
            elif etype == 'drag':
                x1, y1, x2, y2, btn, duration = data
                f.write(f"{delay:.4f} | drag | {x1}, {y1}, {x2}, {y2}, {btn}, {duration:.4f}\n")
            elif etype in ('wait', 'fast'):
                f.write(f"{delay:.4f} | {etype} | {data}\n")
            else:
                f.write(f"{delay:.4f} | {etype} | {data}\n")
    refresh_record_list()
    record_combo.set(name)
    save_btn.pack_forget()
    status_label.config(text=f"状态：已保存为 {name}.txt", fg='blue')

def load_record():
    global events, current_name
    name = record_combo.get()
    if not name:
        status_label.config(text="状态：请先在下拉框选一个录制", fg='red')
        return
    path = os.path.join(RECORD_DIR, f"{name}.txt")
    if not os.path.exists(path):
        status_label.config(text="状态：文件不存在", fg='red')
        return
    loaded = []
    note = ""
    with open(path, "r", encoding="utf-8") as f:
        lines = f.readlines()
    for i, line in enumerate(lines):
        line = line.strip()
        if not line:
            continue
        if i == 0 and line.startswith("#"):
            note = line[1:].strip()
            continue
        parts = [p.strip() for p in line.split("|")]
        delay = float(parts[0])
        etype = parts[1]
        if etype == 'click':
            x_str, y_str, btn = [p.strip() for p in parts[2].split(",")]
            loaded.append([delay, 'click', (int(x_str), int(y_str), btn)])
        elif etype == 'drag':
            x1, y1, x2, y2, btn, duration = [p.strip() for p in parts[2].split(",")]
            loaded.append([delay, 'drag', (int(x1), int(y1), int(x2), int(y2), btn, float(duration))])
        elif etype in ('wait', 'fast'):
            loaded.append([delay, etype, float(parts[2])])
        else:
            loaded.append([delay, etype, parts[2]])
    events = loaded
    current_name = name
    save_btn.pack_forget()
    note_text = f"｜备注：{note}" if note else ""
    status_label.config(text=f"状态：已加载「{name}」（{len(events)} 个动作）{note_text}", fg='blue')

def delete_record():
    name = record_combo.get()
    if not name:
        return
    path = os.path.join(RECORD_DIR, f"{name}.txt")
    if os.path.exists(path):
        if messagebox.askyesno("确认删除", f"确定删除「{name}」吗？"):
            os.remove(path)
            refresh_record_list()
            record_combo.set("")
            preview_label.config(text="")
            status_label.config(text=f"状态：已删除「{name}」", fg='blue')

def refresh_record_list():
    names = [f[:-4] for f in os.listdir(RECORD_DIR) if f.endswith(".txt")]
    record_combo['values'] = sorted(names)

def on_select_preview(event=None):
    name = record_combo.get()
    if not name:
        return
    path = os.path.join(RECORD_DIR, f"{name}.txt")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            first_line = f.readline().strip()
            note = first_line[1:].strip() if first_line.startswith("#") else "（无备注）"
        preview_label.config(text=f"备注：{note}")

# ===== 快捷键注册/重绑定 =====
def register_hotkeys():
    kb.add_hotkey(HOTKEYS["record"], toggle_record)
    kb.add_hotkey(HOTKEYS["play"], toggle_play)
    kb.add_hotkey(HOTKEYS["flag"], flag_issue)

def unregister_hotkeys():
    for hk in HOTKEYS.values():
        try:
            kb.remove_hotkey(hk)
        except KeyError:
            pass

def rebind_hotkey(action, new_combo, display_label):
    global HOTKEYS
    unregister_hotkeys()
    HOTKEYS[action] = new_combo
    register_hotkeys()
    save_config()
    display_label.config(text=new_combo)
    with state_lock:
        current_state = task_state
    is_recording = current_state in ("recording", "stopping_record")
    is_playing = current_state == "playing"
    record_btn.config(text=(f"停止录制 ({HOTKEYS['record']})" if is_recording else f"开始录制 ({HOTKEYS['record']})"))
    play_btn.config(text=(f"停止回放 ({HOTKEYS['play']})" if is_playing else f"开始回放 ({HOTKEYS['play']})"))

def capture_new_hotkey(action, display_label, capture_btn):
    capture_btn.config(text="按下新按键...", state='disabled')
    display_label.config(text="等待输入...")

    def do_capture():
        try:
            combo = kb.read_hotkey(suppress=False)
        except Exception:
            combo = None
        def apply_result():
            capture_btn.config(text="修改", state='normal')
            if combo:
                rebind_hotkey(action, combo, display_label)
            else:
                display_label.config(text=HOTKEYS[action])
        root.after(0, apply_result)

    threading.Thread(target=do_capture, daemon=True).start()

# ===== 设置窗口 =====
def open_settings():
    settings_win = tk.Toplevel(root)
    settings_win.title("设置")
    settings_win.geometry("300x360")
    settings_win.attributes('-topmost', True)
    settings_win.resizable(False, False)

    tk.Label(settings_win, text="窗口透明度", font=('Arial', 10, 'bold')).pack(pady=(5, 2))
    tk.Label(settings_win, text="(0~1 之间，越小越透明)", fg='gray', font=('Arial', 8)).pack()
    alpha_frame = tk.Frame(settings_win)
    alpha_frame.pack(pady=(5, 15))
    alpha_entry = tk.Entry(alpha_frame, width=10, justify='center')
    alpha_entry.insert(0, str(ALPHA))
    alpha_entry.pack(side='left', padx=(0, 5))

    def apply_alpha():
        global ALPHA
        try:
            value = float(alpha_entry.get())
            if not (0 < value <= 1):
                raise ValueError
            ALPHA = value
            root.attributes('-alpha', ALPHA)
            save_config()
            status_label.config(text=f"状态：透明度已设为 {value}", fg='blue')
        except ValueError:
            status_label.config(text="状态：透明度必须是 0~1 之间的数", fg='red')

    tk.Button(alpha_frame, text="应用", command=apply_alpha).pack(side='left')

    tk.Label(settings_win, text="快捷键", font=('Arial', 10, 'bold')).pack(pady=(5, 5))

    def add_hotkey_row(label_text, action_key):
        row = tk.Frame(settings_win)
        row.pack(pady=3, fill='x', padx=20)
        tk.Label(row, text=label_text, width=8, anchor='w').pack(side='left')
        value_label = tk.Label(row, text=HOTKEYS[action_key], width=10, relief='sunken')
        value_label.pack(side='left', padx=5)
        capture_btn = tk.Button(row, text="修改")
        capture_btn.config(command=lambda: capture_new_hotkey(action_key, value_label, capture_btn))
        capture_btn.pack(side='left')

    add_hotkey_row("录制", "record")
    add_hotkey_row("回放", "play")
    add_hotkey_row("标记", "flag")

# ===== 宏脚本编辑器（表格式） =====
def open_editor():
    editor_win = tk.Toplevel(root)
    editor_win.title("宏脚本编辑器")
    editor_win.geometry("520x520")

    editor_pinned = [False]  # 用 list 包一层，方便内部函数修改
    coord_viewer_running = [True]

    # ===== 撤销/重做 =====
    # 栈里存 (description, fn)，fn 执行后返回对应的反向操作闭包，
    # 这样 undo 和 redo 可以互相转化，无需分别写两套逻辑。
    # 只管内存中的 events，不管磁盘文件（apply_changes 是持久化操作，不进栈）。
    UNDO_LIMIT = 100
    undo_stack = []
    redo_stack = []
    tracked_events_id = [id(events)]  # 用于检测编辑器打开期间 events 被整体替换（如重新加载/录制）

    def check_events_identity():
        """load_record / do_start_record 会整体重新赋值全局 events，
        这时候旧的撤销/重做闭包引用的已经是失效的列表，必须清空，
        否则撤销会跳回上一套不相干的内容。"""
        if id(events) != tracked_events_id[0]:
            tracked_events_id[0] = id(events)
            undo_stack.clear()
            redo_stack.clear()
            update_undo_redo_buttons()

    def push_undo(fn):
        undo_stack.append(fn)
        if len(undo_stack) > UNDO_LIMIT:
            undo_stack.pop(0)
        redo_stack.clear()
        update_undo_redo_buttons()

    def do_undo(event=None):
        if not undo_stack:
            return
        fn = undo_stack.pop()
        redo_fn = fn()
        redo_stack.append(redo_fn)
        refresh_tree()
        update_undo_redo_buttons()

    def do_redo(event=None):
        if not redo_stack:
            return
        fn = redo_stack.pop()
        undo_fn = fn()
        undo_stack.append(undo_fn)
        refresh_tree()
        update_undo_redo_buttons()

    def update_undo_redo_buttons():
        undo_btn.config(state='normal' if undo_stack else 'disabled')
        redo_btn.config(state='normal' if redo_stack else 'disabled')

    def toggle_editor_pin():
        editor_pinned[0] = not editor_pinned[0]
        editor_win.attributes('-topmost', editor_pinned[0])
        editor_pin_btn.config(text=("📌 取消置顶" if editor_pinned[0] else "📌 置顶"))

    def update_coord_display():
        if not coord_viewer_running[0]:
            return
        try:
            x, y = pyautogui.position()
            coord_label.config(text=f"X: {x}  Y: {y}")
        except Exception:
            pass
        editor_win.after(50, update_coord_display)

    def on_editor_close():
        coord_viewer_running[0] = False
        editor_win.destroy()

    editor_win.protocol("WM_DELETE_WINDOW", on_editor_close)

    top_bar = tk.Frame(editor_win)
    top_bar.pack(fill='x', padx=10, pady=(10, 0))
    editor_pin_btn = tk.Button(top_bar, text="📌 置顶", command=toggle_editor_pin, fg='black')
    editor_pin_btn.pack(side='left')

    coord_label = tk.Label(top_bar, text="X: --  Y: --", font=('Consolas', 11, 'bold'), fg='black')
    coord_label.pack(side='left', padx=(15, 0))

    play_from_here_btn = tk.Button(top_bar, text="从此处回放", fg='black')
    play_from_here_btn.pack(side='right', padx=(4, 0))
    apply_changes_btn = tk.Button(top_bar, text="应用", fg='black')
    apply_changes_btn.pack(side='right', padx=(4, 0))

    update_coord_display()

    # ... 原来的 Treeview 和按钮行代码不变，继续往下放
    columns = ("time", "type", "params")
    tree = ttk.Treeview(editor_win, columns=columns, show="headings", height=14)
    tree.heading("time", text="时间 (s)")
    tree.heading("type", text="类型")
    tree.heading("params", text="参数")
    tree.column("time", width=80, anchor='center')
    tree.column("type", width=100, anchor='center')
    tree.column("params", width=280, anchor='w')
    tree.pack(fill='both', expand=True, padx=10, pady=10)

    def refresh_tree():
        check_events_identity()
        tree.delete(*tree.get_children())
        for idx, (delay, etype, data) in enumerate(events):
            if etype == 'click':
                x, y, btn = data
                param_str = f"{x}, {y}, {btn}"
            elif etype in ('wait', 'fast'):
                param_str = f"{data} s"
            else:
                param_str = str(data)
            tree.insert("", "end", iid=str(idx), values=(f"{delay:.4f}", etype.upper(), param_str))

    refresh_tree()

    def get_selected_index():
        sel = tree.selection()
        if not sel:
            return None
        return int(sel[0])

    def edit_selected():
        idx = get_selected_index()
        if idx is None:
            messagebox.showinfo("提示", "请先选中一行", parent=editor_win)
            return

        old_snapshot = list(events[idx])
        delay, etype, data = old_snapshot

        new_delay_text = simpledialog.askstring(
            "编辑时间戳", "时间 (秒)：", initialvalue=str(delay), parent=editor_win
        )
        if new_delay_text is None:
            return

        try:
            new_delay = float(new_delay_text)
            if not (new_delay == new_delay and abs(new_delay) != float("inf")) or new_delay < 0:
                raise ValueError
        except (TypeError, ValueError):
            messagebox.showerror("错误", "时间必须是非负有限数字", parent=editor_win)
            return

        # 先检查相邻事件，避免编辑后破坏事件顺序
        if idx > 0 and new_delay < events[idx - 1][0]:
            messagebox.showerror("错误", "时间不能早于上一条事件", parent=editor_win)
            return
        if idx + 1 < len(events) and new_delay > events[idx + 1][0]:
            messagebox.showerror("错误", "时间不能晚于下一条事件", parent=editor_win)
            return

        new_data = data
        if etype == 'click':
            x, y, btn = data
            new_params = simpledialog.askstring(
                "编辑参数", "格式：x, y, left/right/middle",
                initialvalue=f"{x}, {y}, {btn}", parent=editor_win
            )
            if new_params is None:
                return
            try:
                px, py, pbtn = [p.strip() for p in new_params.split(",")]
                pbtn = pbtn.lower()
                if pbtn not in ("left", "right", "middle"):
                    raise ValueError
                new_data = (int(px), int(py), pbtn)
            except (ValueError, TypeError):
                messagebox.showerror("错误", "参数格式不对；按钮必须是 left/right/middle", parent=editor_win)
                return

        elif etype in ('wait', 'fast'):
            new_params = simpledialog.askstring(
                "编辑时长", "秒数：", initialvalue=str(data), parent=editor_win
            )
            if new_params is None:
                return
            try:
                new_data = float(new_params)
                if not (new_data == new_data and abs(new_data) != float("inf")) or new_data <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                messagebox.showerror("错误", "必须是大于 0 的有限数字", parent=editor_win)
                return

        else:  # kdown/kup
            new_params = simpledialog.askstring(
                "编辑按键", "键名：", initialvalue=str(data), parent=editor_win
            )
            if new_params is None:
                return
            new_data = new_params.strip().lower()
            if not new_data:
                messagebox.showerror("错误", "按键名称不能为空", parent=editor_win)
                return

        new_snapshot = [new_delay, etype, new_data]
        candidate = [list(e) for e in events]
        candidate[idx] = list(new_snapshot)
        valid, reason = validate_wait_fast_timeline(candidate)
        if not valid:
            messagebox.showerror("时间轴无效", reason, parent=editor_win)
            return

        # 所有输入均验证成功后才一次性提交，取消或报错不会留下半成品修改
        events[idx] = new_snapshot

        def make_undo_edit(i, old_val, new_val):
            def undo_edit():
                events[i] = list(old_val)
                def redo_edit():
                    events[i] = list(new_val)
                    return undo_edit
                return redo_edit
            return undo_edit

        push_undo(make_undo_edit(idx, old_snapshot, new_snapshot))
        refresh_tree()

    def delete_selected():
        idx = get_selected_index()
        if idx is None:
            return
        if messagebox.askyesno("确认", "删除这一行？", parent=editor_win):
            removed_item = events[idx]
            removed_idx = idx

            def make_undo_delete(i, item):
                def undo_delete():
                    events.insert(i, item)
                    def redo_delete():
                        del events[i]
                        return undo_delete
                    return redo_delete
                return undo_delete

            del events[idx]
            push_undo(make_undo_delete(removed_idx, removed_item))
            refresh_tree()

    def insert_wait():
        idx = get_selected_index()
        if idx is None:
            messagebox.showinfo("提示", "请先选中一个实际动作，WAIT 将插入在该动作之前。", parent=editor_win)
            return
        if events[idx][1] in ('wait', 'fast'):
            messagebox.showinfo("提示", "请选择一个实际动作（点击或按键事件），不能选择 WAIT/FAST 标记。", parent=editor_win)
            return

        insert_at = idx
        base_delay = events[idx][0]
        val = simpledialog.askstring("插入等待", "在所选动作前等待秒数：", initialvalue="1.0", parent=editor_win)
        if val is None:
            return
        try:
            seconds = float(val)
            if seconds != seconds or seconds in (float("inf"), float("-inf")) or seconds <= 0:
                raise ValueError
        except (TypeError, ValueError):
            messagebox.showerror("错误", "WAIT 秒数必须是大于 0 的有限数字", parent=editor_win)
            return

        candidate = [list(e) for e in events]
        candidate.insert(insert_at, [base_delay, 'wait', seconds])
        valid, reason = validate_wait_fast_timeline(candidate)
        if not valid:
            messagebox.showerror("无法插入 WAIT", reason + "。请检查当前时间轴。", parent=editor_win)
            return

        events.insert(insert_at, [base_delay, 'wait', seconds])

        def make_undo_insert(i):
            def undo_insert():
                del events[i]
                def redo_insert():
                    events.insert(i, [base_delay, 'wait', seconds])
                    return undo_insert
                return redo_insert
            return undo_insert

        push_undo(make_undo_insert(insert_at))
        refresh_tree()

    def insert_fast():
        idx = get_selected_index()
        if idx is None:
            messagebox.showinfo("提示", "请先选中一个实际动作，FAST 将作用于该动作及其后续事件。", parent=editor_win)
            return
        if events[idx][1] in ('wait', 'fast'):
            messagebox.showinfo("提示", "请选择一个实际动作（点击或按键事件），不能选择 WAIT/FAST 标记。", parent=editor_win)
            return

        insert_at = idx
        base_delay = events[idx][0]
        val = simpledialog.askstring("插入加速（跳过等待）", "在所选动作前跳过的秒数：", initialvalue="1.0", parent=editor_win)
        if val is None:
            return
        try:
            seconds = float(val)
            if seconds != seconds or seconds in (float("inf"), float("-inf")) or seconds <= 0:
                raise ValueError
        except (TypeError, ValueError):
            messagebox.showerror("错误", "FAST 秒数必须是大于 0 的有限数字", parent=editor_win)
            return

        candidate = [list(e) for e in events]
        candidate.insert(insert_at, [base_delay, 'fast', seconds])
        valid, reason = validate_wait_fast_timeline(candidate)
        if not valid:
            messagebox.showerror("FAST 超出范围", reason + "。请减少 FAST 秒数后重试。", parent=editor_win)
            return

        events.insert(insert_at, [base_delay, 'fast', seconds])

        def make_undo_insert(i):
            def undo_insert():
                del events[i]
                def redo_insert():
                    events.insert(i, [base_delay, 'fast', seconds])
                    return undo_insert
                return redo_insert
            return undo_insert

        push_undo(make_undo_insert(insert_at))
        refresh_tree()

    def play_from_here():
        idx = get_selected_index()
        if idx is None:
            messagebox.showinfo("提示", "请先选中一行作为起点", parent=editor_win)
            return
        editor_win.destroy()
        start_playback_from_index(idx)

    def apply_changes():
        global events, current_name

        if not current_name:
            messagebox.showerror("无法应用", "当前宏尚未保存。请先保存或加载一套 TXT 录制，再应用。", parent=editor_win)
            return

        path = os.path.join(RECORD_DIR, f"{current_name}.txt")
        if not os.path.isfile(path):
            messagebox.showerror("无法应用", f"找不到原 TXT 文件：{path}", parent=editor_win)
            return

        has_wait_fast = any(e[1] in ('wait', 'fast') for e in events)

        # 有 WAIT/FAST 时先检查时间轴，再将标记计算进实际时间戳；
        # 没有 WAIT/FAST 时，直接保存编辑器中的事件，不做压平处理。
        if has_wait_fast:
            valid, reason = validate_wait_fast_timeline(events)
            if not valid:
                messagebox.showerror("无法应用", reason + "。请先调整 WAIT/FAST 标记。", parent=editor_win)
                return
            output_events = apply_wait_fast_and_flatten(events)
        else:
            output_events = [list(e) for e in events]

        if has_wait_fast:
            confirm_title = "确认应用并覆盖 TXT"
            confirm_text = (
                f"这会将 WAIT/FAST 计算进实际时间戳，移除标记行，并覆盖原文件：{current_name}.txt\n\n"
                "此操作无法自动恢复原文件，确定继续？"
            )
        else:
            confirm_title = "确认保存编辑"
            confirm_text = (
                f"这会将当前编辑器中的修改写回并覆盖原文件：{current_name}.txt\n\n"
                "确定继续？"
            )

        if not messagebox.askyesno(confirm_title, confirm_text, parent=editor_win):
            return

        temp_path = path + ".tmp"

        try:
            # 保留原 TXT 第一行的备注
            with open(path, "r", encoding="utf-8") as source:
                first_line = source.readline()
            note_line = first_line if first_line.startswith("#") else "# \n"

            # 先写临时文件，成功后再原子替换原文件
            with open(temp_path, "w", encoding="utf-8", newline="\n") as target:
                target.write(note_line)
                for delay, etype, data in output_events:
                    if etype == 'click':
                        x, y, btn = data
                        target.write(f"{delay:.4f} | click | {x}, {y}, {btn}\n")
                    elif etype == 'drag':
                        x1, y1, x2, y2, btn, duration = data
                        target.write(f"{delay:.4f} | drag | {x1}, {y1}, {x2}, {y2}, {btn}, {duration:.4f}\n")
                    else:
                        target.write(f"{delay:.4f} | {etype} | {data}\n")

            os.replace(temp_path, path)

        except Exception as exc:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass
            messagebox.showerror("写入失败", f"原 TXT 文件未被替换。\n错误：{exc}", parent=editor_win)
            return

        # 只有 TXT 成功写回后，才更新内存中的事件列表
        events = [list(e) for e in output_events]
        refresh_tree()

        if has_wait_fast:
            status_label.config(text=f"状态：已应用并重写 {current_name}.txt", fg='blue')
            messagebox.showinfo("应用完成", f"时间轴已重算，WAIT/FAST 标记已移除。\n已覆盖保存：{current_name}.txt", parent=editor_win)
        else:
            status_label.config(text=f"状态：编辑已保存至 {current_name}.txt", fg='blue')
            messagebox.showinfo("保存完成", f"当前编辑已写回文件。\n已覆盖保存：{current_name}.txt", parent=editor_win)

    def insert_action():
        idx = get_selected_index()
        if idx is None:
            messagebox.showinfo("提示", "请先选中一行，新动作将插入在该行之后。", parent=editor_win)
            return
        if events[idx][1] in ('wait', 'fast'):
            messagebox.showinfo("提示", "请选择一个实际动作（点击或按键事件），不能选择 WAIT/FAST 标记。", parent=editor_win)
            return

        base_delay = events[idx][0]
        has_next = idx + 1 < len(events)
        next_delay = events[idx + 1][0] if has_next else None

        dialog = tk.Toplevel(editor_win)
        dialog.title("插入动作")
        dialog.geometry("320x300")
        dialog.attributes('-topmost', True)
        dialog.resizable(False, False)
        dialog.transient(editor_win)
        dialog.grab_set()

        range_text = (
            f"时间范围：{base_delay:.4f} ~ {next_delay:.4f}秒"
            if has_next else
            f"时间范围：> {base_delay:.4f}秒（没有下一行限制）"
        )
        range_label = tk.Label(dialog, text=range_text, fg='gray', font=('Arial', 8))
        range_label.pack(pady=(10, 2))

        tk.Label(dialog, text="时间 (秒)：").pack(pady=(5, 0))
        time_entry = tk.Entry(dialog, justify='center')
        default_time = base_delay + 0.1 if not has_next else (base_delay + next_delay) / 2
        time_entry.insert(0, f"{default_time:.4f}")
        time_entry.pack(pady=(0, 10))

        action_type = tk.StringVar(value="click")
        type_frame = tk.Frame(dialog)
        type_frame.pack(pady=(0, 10))
        tk.Radiobutton(type_frame, text="鼠标", variable=action_type, value="click").pack(side='left', padx=5)
        tk.Radiobutton(type_frame, text="按键", variable=action_type, value="key").pack(side='left', padx=5)

        captured = {"coord": None, "keys": None}

        result_label = tk.Label(dialog, text="尚未读取", fg='gray')
        result_label.pack(pady=(0, 5))

        def read_coord():
            coord_btn.config(text="等待点击...", state='disabled')
            result_label.config(text="请在目标位置按下并释放鼠标左/中/右键；移动超过 5 像素会记为拖拽。", fg='orange')

            capture_listener = {"obj": None}

            mouse_start = {"value": None}

            def on_capture_click(x, y, button, pressed):
                if button not in (mouse.Button.left, mouse.Button.middle, mouse.Button.right):
                    return
                btn_name = 'left' if button == mouse.Button.left else ('middle' if button == mouse.Button.middle else 'right')
                if pressed:
                    mouse_start["value"] = (time.time(), x, y, btn_name)
                    return
                start = mouse_start["value"]
                if start is None or start[3] != btn_name:
                    return
                started, x1, y1, _ = start
                duration = max(0.0, time.time() - started)
                captured["coord"] = (x1, y1, x, y, btn_name, duration)
                distance = ((x - x1) ** 2 + (y - y1) ** 2) ** 0.5
                def apply_result():
                    action = "拖拽" if distance > 5 else "点击"
                    result_label.config(text=f"已捕获{action}：{btn_name} ({x1}, {y1}) → ({x}, {y})", fg='black')
                    coord_btn.config(text="捕获鼠标动作", state='normal')
                dialog.after(0, apply_result)
                listener_obj = capture_listener["obj"]
                if listener_obj:
                    listener_obj.stop()
                return False

            capture_listener["obj"] = mouse.Listener(on_click=on_capture_click)
            capture_listener["obj"].start()

        def read_keys():
            read_btn.config(text="按下组合键...", state='disabled')
            result_label.config(text="等待输入...", fg='gray')

            def do_capture():
                try:
                    combo = kb.read_hotkey(suppress=False)
                except Exception:
                    combo = None
                def apply_result():
                    read_btn.config(text="读取按键", state='normal')
                    if combo:
                        captured["keys"] = combo
                        result_label.config(text=f"已读取：{combo}", fg='black')
                    else:
                        result_label.config(text="没有读取到有效按键", fg='red')
                dialog.after(0, apply_result)

            threading.Thread(target=do_capture, daemon=True).start()

        action_row = tk.Frame(dialog)
        action_row.pack(pady=(0, 10))
        coord_btn = tk.Button(action_row, text="读取当前坐标", command=read_coord)
        read_btn = tk.Button(action_row, text="读取按键", command=read_keys)

        def refresh_action_widgets(*_):
            coord_btn.pack_forget()
            read_btn.pack_forget()
            result_label.config(text="尚未读取", fg='gray')
            captured["coord"] = None
            captured["keys"] = None
            if action_type.get() == "click":
                coord_btn.pack()
            else:
                read_btn.pack()

        action_type.trace_add("write", refresh_action_widgets)
        refresh_action_widgets()

        def confirm_insert():
            nonlocal idx, base_delay, next_delay, has_next
            try:
                new_time = float(time_entry.get())
                if not (new_time == new_time and abs(new_time) != float("inf")):
                    raise ValueError
            except (TypeError, ValueError):
                messagebox.showerror("错误", "时间必须是有限数字", parent=dialog)
                return

            if new_time <= base_delay or (has_next and new_time > next_delay):
                messagebox.showerror("错误", "时间必须在所示范围内（不超出前后相邻动作）", parent=dialog)
                return

            new_events = []
            if action_type.get() == "click":
                if captured["coord"] is None:
                    messagebox.showerror("错误", "请先捕获鼠标动作", parent=dialog)
                    return
                x1, y1, x2, y2, btn, duration = captured["coord"]
                distance = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
                if distance > 5:
                    new_events.append([new_time, 'drag', (x1, y1, x2, y2, btn, duration)])
                else:
                    new_events.append([new_time, 'click', (x1, y1, btn)])
            else:
                if not captured["keys"]:
                    messagebox.showerror("错误", "请先点击「读取按键」并按下组合键", parent=dialog)
                    return
                tokens = [token.strip().lower() for token in captured["keys"].split("+")]
                if not tokens or any(not token for token in tokens):
                    messagebox.showerror("错误", "组合键格式无效", parent=dialog)
                    return
                step = 0.02
                t = new_time
                for token in tokens:
                    new_events.append([t, 'kdown', token])
                    t += step
                for token in reversed(tokens):
                    new_events.append([t, 'kup', token])
                    t += step

            if any(not (e[0] == e[0] and abs(e[0]) != float("inf")) for e in new_events):
                messagebox.showerror("错误", "插入动作包含无效时间戳", parent=dialog)
                return
            if has_next and new_events[-1][0] > next_delay:
                messagebox.showerror("错误", "插入动作展开后超出了允许的时间范围，请把插入时间往前调一点。", parent=dialog)
                return

            candidate = [list(e) for e in events]
            candidate[idx+1:idx+1] = [list(e) for e in new_events]
            valid, reason = validate_wait_fast_timeline(candidate)
            if not valid:
                messagebox.showerror("时间轴无效", reason, parent=dialog)
                return

            events[idx+1:idx+1] = new_events
            insert_at = idx + 1
            insert_count = len(new_events)

            def make_undo_insert(start, count, items):
                def undo_insert():
                    del events[start:start + count]
                    def redo_insert():
                        events[start:start] = items
                        return undo_insert
                    return redo_insert
                return undo_insert

            push_undo(make_undo_insert(insert_at, insert_count, [list(e) for e in new_events]))
            refresh_tree()
            # 上方已刷新时间轴
            idx += len(new_events)
            base_delay = events[idx][0]
            has_next = idx + 1 < len(events)
            next_delay = events[idx + 1][0] if has_next else None
            range_text = (
                f"时间范围：{base_delay:.4f} ~ {next_delay:.4f}秒"
                if has_next else
                f"时间范围：> {base_delay:.4f}秒（没有下一行限制）"
            )
            range_label.config(text=range_text)
            next_time = base_delay + 0.1 if not has_next else (base_delay + next_delay) / 2
            time_entry.delete(0, 'end')
            time_entry.insert(0, f"{next_time:.4f}")
            captured["coord"] = None
            captured["keys"] = None
            result_label.config(text="尚未读取", fg='gray')
            coord_btn.config(text="捕获鼠标动作", state='normal')

        btn_row2 = tk.Frame(dialog)
        btn_row2.pack(pady=(10, 0))
        tk.Button(btn_row2, text="插入", command=confirm_insert).pack(side='left', padx=5)
        tk.Button(btn_row2, text="取消", command=dialog.destroy).pack(side='left', padx=5)

    btn_row = tk.Frame(editor_win)
    btn_row.pack(fill='x', padx=10, pady=(0, 10))
    tk.Button(btn_row, text="编辑", command=edit_selected).pack(side='left', padx=2)
    tk.Button(btn_row, text="删除", command=delete_selected).pack(side='left', padx=2)
    tk.Button(btn_row, text="插入", command=insert_action).pack(side='left', padx=2)
    tk.Button(btn_row, text="WAIT", command=insert_wait).pack(side='left', padx=2)
    tk.Button(btn_row, text="SKIP", command=insert_fast).pack(side='left', padx=2)
    undo_btn = tk.Button(btn_row, text="撤销 (Ctrl+Z)", command=do_undo, state='disabled')
    undo_btn.pack(side='left', padx=2)
    redo_btn = tk.Button(btn_row, text="重做 (Ctrl+Y)", command=do_redo, state='disabled')
    redo_btn.pack(side='left', padx=2)

    editor_win.bind("<Control-z>", do_undo)
    editor_win.bind("<Control-y>", do_redo)
    editor_win.bind("<Control-Z>", do_undo)
    editor_win.bind("<Control-Y>", do_redo)

    play_from_here_btn.config(command=play_from_here)
    apply_changes_btn.config(command=apply_changes)

# ===== UI =====
root = tk.Tk()
root.title("Macro")
root.geometry("300x480")


root.attributes('-alpha', ALPHA)
root.attributes('-topmost', PINNED)


# 菜单栏（置顶 / 编辑器 / 设置 收纳进这里，省主界面空间）
menubar = tk.Menu(root)
root.config(menu=menubar)
menubar.add_command(label=("📌 取消置顶" if PINNED else "📌 置顶"), command=toggle_pin)
menubar.add_command(label="编辑器", command=open_editor)
menubar.add_command(label="设置", command=open_settings)


record_btn = tk.Button(root, text=f"开始录制 ({HOTKEYS['record']})", command=record_button_action)
record_btn.pack(pady=5, fill='x', padx=20)


save_btn = tk.Button(root, text="保存当前录制", command=save_record)


play_btn = tk.Button(root, text=f"开始回放 ({HOTKEYS['play']})", command=toggle_play)
play_btn.pack(pady=5, fill='x', padx=20)


flag_btn = tk.Button(root, text=f"标记问题点 ({HOTKEYS['flag']})", command=flag_issue, fg='red')


loop_label = tk.Label(root, text="循环次数（0=无限）")
loop_entry = tk.Entry(root)
loop_entry.insert(0, "1")
loop_entry.pack()


speed_label = tk.Label(root, text="回放倍速（0.1~100）")
speed_row = tk.Frame(root)
speed_entry = tk.Entry(speed_row, width=10, justify='center')
speed_entry.insert(0, "1.0")


def apply_playback_speed(event=None):
    global playback_speed
    try:
        value = float(speed_entry.get())
        if not (MIN_SPEED <= value <= MAX_SPEED):
            raise ValueError
        playback_speed = value
        speed_entry.config(fg='black', state='normal')
        status_label.config(text=f"状态：回放倍速已设为 {value}x", fg='blue')
    except (TypeError, ValueError):
        speed_entry.config(fg='red')
        status_label.config(text=f"状态：倍速必须在 {MIN_SPEED}~{MAX_SPEED} 之间", fg='red')

speed_entry.bind("<Return>", apply_playback_speed)
speed_entry.bind("<FocusOut>", apply_playback_speed)
speed_entry.pack(side='left', padx=(0, 5))


def toggle_accelerate_drag():
    global accelerate_drag
    accelerate_drag = bool(accelerate_drag_var.get())

accelerate_drag_var = tk.BooleanVar(value=False)
accelerate_drag_check = tk.Checkbutton(
    speed_row, text="加速拖拽", variable=accelerate_drag_var, command=toggle_accelerate_drag
)
accelerate_drag_check.pack(side='left', padx=(5, 0))


saved_label = tk.Label(root, text="已保存的录制")
record_combo = ttk.Combobox(root, state="readonly")
record_combo.pack(fill='x', padx=20)
record_combo.bind("<<ComboboxSelected>>", on_select_preview)


preview_label = tk.Label(root, text="", fg='gray', wraplength=280, justify='left')
preview_label.pack(fill='x', padx=20, pady=(2, 0))


btn_frame = tk.Frame(root)
btn_frame.pack(pady=5, fill='x', padx=20)
tk.Button(btn_frame, text="加载", command=load_record).pack(side='left', expand=True, fill='x', padx=2)
tk.Button(btn_frame, text="删除", command=delete_record).pack(side='left', expand=True, fill='x', padx=2)


play_status_label = tk.Label(root, text="--", fg='purple', font=('Consolas', 16, 'bold'))
play_status_label.pack(pady=(10, 0))


play_action_label = tk.Label(root, text="--", fg='purple', font=('Consolas', 9))
play_action_label.pack(pady=(0, 0))


status_label = tk.Label(root, text="状态：待机", font=('Arial', 11, 'bold'))
status_label.pack(pady=15)


refresh_record_list()


register_hotkeys()


update_ui_state()
root.mainloop()
