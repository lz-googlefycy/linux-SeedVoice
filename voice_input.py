#!/usr/bin/env python3
"""
语音输入法 - 系统全局热键版

按住 Ctrl+Alt+V 说话，松开后文字自动输入到当前焦点窗口。

架构：
  按住热键 -> arecord 采集 PCM 16kHz -> WebSocket 发给火山引擎 ASR
  -> 实时识别 -> 松开热键 -> 发送结束帧 -> 等待最终结果
  -> xclip 写入剪贴板 -> xdotool 模拟 Ctrl+V 粘贴

依赖：
  - pynput (pip install pynput) : 全局热键监听
  - websockets (pip install websockets) : WebSocket 客户端
  - arecord (系统自带) : 录音
  - xclip (系统自带) : 剪贴板
  - xdotool (需安装) 或 xte / python-xlib : 模拟按键
"""

import asyncio
import json
import struct
import subprocess
import sys
import threading
import time
import uuid
import os

try:
    import websockets
except ImportError:
    print("请安装 websockets: pip3 install --user websockets")
    sys.exit(1)

try:
    from pynput import keyboard
except ImportError:
    print("请安装 pynput: pip3 install --user pynput")
    sys.exit(1)

# ========== 配置 ==========
# 从环境变量读取，或使用默认值（需要自行配置）
ASR_APP_ID = os.environ.get("VOLC_ASR_APP_ID", "YOUR_APP_ID")
ASR_ACCESS_TOKEN = os.environ.get("VOLC_ASR_TOKEN", "YOUR_ACCESS_TOKEN")
ASR_RESOURCE_ID = "volc.bigasr.sauc.duration"
ASR_WS_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel"

# 热键: 空格键切换录音开/停
TOGGLE_KEY = keyboard.Key.space

# ========== 二进制协议 ==========

def build_full_client_request(config_dict):
    """构建首包 (JSON 配置)"""
    payload = json.dumps(config_dict).encode('utf-8')
    header = bytes([
        0x11,  # version=1, header_size=1
        0x10,  # msg_type=1 (full client), flags=0
        0x10,  # serial=JSON, compress=none
        0x00,  # reserved
    ])
    size = struct.pack('>I', len(payload))
    return header + size + payload


def build_audio_frame(pcm_data, is_last=False):
    """构建音频帧"""
    flags = 0x02 if is_last else 0x00
    header = bytes([
        0x11,
        (0x02 << 4) | flags,  # msg_type=2 (audio), flags
        0x00,  # serial=none, compress=none
        0x00,
    ])
    size = struct.pack('>I', len(pcm_data))
    return header + size + pcm_data


def parse_server_message(data):
    """解析服务端响应"""
    if len(data) < 4:
        return None

    msg_type = (data[1] >> 4) & 0x0F
    msg_flags = data[1] & 0x0F
    serial = (data[2] >> 4) & 0x0F

    # 提取 JSON
    text = data.decode('utf-8', errors='ignore')
    json_start = text.find('{')
    if json_start >= 0:
        try:
            json_data = json.loads(text[json_start:])
            is_final = msg_flags in (0x02, 0x03)
            return {
                'type': 'response' if msg_type == 9 else 'error' if msg_type == 15 else 'other',
                'is_final': is_final,
                'data': json_data,
                'text': json_data.get('result', {}).get('text', ''),
            }
        except json.JSONDecodeError:
            pass
    return None


# ========== 录音 ==========

class Recorder:
    """使用 arecord 录音，输出 PCM 16kHz 16bit mono"""

    def __init__(self):
        self.process = None
        self.is_recording = False

    def start(self):
        """启动录音进程"""
        self.process = subprocess.Popen(
            ['arecord', '-f', 'S16_LE', '-r', '16000', '-c', '1', '-t', 'raw', '-q', '-'],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.is_recording = True

    def read_chunk(self, size=3200):
        """读取一段音频数据 (3200 bytes = 100ms at 16kHz 16bit mono)"""
        if self.process and self.is_recording:
            try:
                data = self.process.stdout.read(size)
                return data if data else b''
            except Exception:
                return b''
        return b''

    def stop(self):
        """停止录音"""
        self.is_recording = False
        if self.process:
            try:
                self.process.terminate()
                self.process.wait(timeout=1)
            except Exception:
                self.process.kill()
            self.process = None


# ========== 文字输入 ==========

def get_active_window():
    """获取当前焦点窗口 ID"""
    try:
        result = subprocess.run(
            ['xdotool', 'getactivewindow'],
            capture_output=True, text=True, timeout=2
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except Exception:
        return None


def focus_window(window_id):
    """激活指定窗口"""
    if window_id:
        try:
            subprocess.run(['xdotool', 'windowactivate', '--sync', window_id], timeout=2)
            time.sleep(0.1)
        except Exception:
            pass


_type_lock = threading.Lock()

def is_terminal_window(window_id):
    """检测窗口是否是终端应用"""
    if not window_id:
        return False
    try:
        result = subprocess.run(
            ['xdotool', 'getwindowname', window_id],
            capture_output=True, text=True, timeout=2
        )
        name = result.stdout.strip().lower()
        # OC 是 opencode 的窗口标题前缀
        terminals = ['terminal', 'konsole', 'gnome-terminal', 'xterm', 'alacritty', 
                     'kitty', 'terminator', 'tilix', 'urxvt', 'st', 'opencode', 'oc |']
        return any(t in name for t in terminals)
    except Exception:
        return False


_last_active_window = None

def type_text(text, target_window=None, is_terminal=None, delete_count=0):
    """将文字输入到目标窗口
    
    终端应用: 用 xsel + Ctrl+Shift+V 粘贴纯文本
    GUI 应用: 用 xsel + Ctrl+V 粘贴
    
    delete_count: 先删除这么多字符（用于流式更新）
    """
    global _last_active_window
    if not text:
        return

    with _type_lock:
        # 自动检测是否终端
        if is_terminal is None:
            is_terminal = is_terminal_window(target_window)

        # 1. 激活目标窗口
        if target_window:
            try:
                subprocess.run(['xdotool', 'windowactivate', '--sync', target_window], timeout=3)
                time.sleep(0.1)
                _last_active_window = target_window
            except Exception as e:
                print(f"\n  [!] 激活窗口失败: {e}")

        # 2. 删除旧文本（用退格键）
        if delete_count > 0:
            try:
                # 发送多个退格键
                backspaces = ' '.join(['BackSpace'] * delete_count)
                subprocess.run(['xdotool', 'key', '--clearmodifiers', '--delay', '5'] + ['BackSpace'] * delete_count, timeout=5)
                time.sleep(0.05)
            except Exception as e:
                print(f"\n  [!] 删除失败: {e}")

        # 3. 用 xsel 写入剪贴板
        try:
            p = subprocess.Popen(
                ['xsel', '--clipboard', '--input'],
                stdin=subprocess.PIPE
            )
            p.communicate(input=text.encode('utf-8'), timeout=2)
        except Exception as e:
            print(f"\n  [!] 写剪贴板失败: {e}")
            return

        # 4. 粘贴
        try:
            if is_terminal:
                subprocess.run(['xdotool', 'key', '--clearmodifiers', 'ctrl+shift+v'], timeout=2)
            else:
                subprocess.run(['xdotool', 'key', '--clearmodifiers', 'ctrl+v'], timeout=2)
        except Exception as e:
            print(f"\n  [!] 粘贴失败: {e}")
        
        time.sleep(0.03)


def _type_with_xlib():
    """用 python-xlib 模拟 Ctrl+V"""
    from Xlib import X, display, XK
    from Xlib.ext.xtest import fake_input

    d = display.Display()
    ctrl_code = d.keysym_to_keycode(XK.XK_Control_L)
    v_code = d.keysym_to_keycode(XK.XK_v)

    fake_input(d, X.KeyPress, ctrl_code)
    fake_input(d, X.KeyPress, v_code)
    fake_input(d, X.KeyRelease, v_code)
    fake_input(d, X.KeyRelease, ctrl_code)
    d.sync()


# ========== ASR 会话 ==========

class ASRSession:
    """一次语音识别会话，支持流式实时输出"""

    def __init__(self, on_text=None):
        """
        on_text(new_chars): 回调，每当有新的文字增量时调用
        """
        self.ws = None
        self.final_text = ''
        self.partial_text = ''
        self.is_done = False
        self.recorder = Recorder()
        self._on_text = on_text       # 实时输出回调
        self._typed_len = 0           # 已经输出到目标窗口的字符数

    async def run(self):
        """运行一次完整的语音识别会话"""
        connect_id = str(uuid.uuid4())
        headers = {
            'Authorization': f'Bearer; {ASR_ACCESS_TOKEN}',
            'X-Api-App-Key': ASR_APP_ID,
            'X-Api-Access-Key': ASR_ACCESS_TOKEN,
            'X-Api-Resource-Id': ASR_RESOURCE_ID,
            'X-Api-Connect-Id': connect_id,
        }

        try:
            async with websockets.connect(ASR_WS_URL, additional_headers=headers) as ws:
                self.ws = ws

                # 发送配置首包
                config = {
                    'app': {
                        'appid': ASR_APP_ID,
                        'cluster': ASR_RESOURCE_ID,
                        'token': ASR_ACCESS_TOKEN,
                    },
                    'user': {'uid': f'voice_input_{uuid.uuid4().hex[:8]}'},
                    'audio': {'format': 'pcm', 'rate': 16000, 'bits': 16, 'channel': 1},
                    'request': {
                        'model_name': 'bigmodel',
                        'enable_itn': True,
                        'enable_punc': True,
                        'result_type': 'full',
                    },
                }
                await ws.send(build_full_client_request(config))

                # 启动录音
                self.recorder.start()

                # 并行: 发送音频 + 接收结果
                send_task = asyncio.create_task(self._send_audio())
                recv_task = asyncio.create_task(self._recv_results())

                await asyncio.gather(send_task, recv_task)

        except Exception as e:
            print(f"  [!] ASR 连接错误: {e}")

        return self.final_text or self.partial_text

    async def _send_audio(self):
        """持续发送音频数据"""
        loop = asyncio.get_event_loop()
        while self.recorder.is_recording:
            chunk = await loop.run_in_executor(None, self.recorder.read_chunk)
            if chunk and self.ws:
                try:
                    await self.ws.send(build_audio_frame(chunk))
                except Exception:
                    break
            await asyncio.sleep(0.01)

        # 发送结束帧
        if self.ws:
            try:
                await self.ws.send(build_audio_frame(b'', is_last=True))
            except Exception:
                pass

    async def _recv_results(self):
        """接收识别结果，流式输出

        策略：比较新旧文本，找出差异点，只删除变动部分再输入新内容。
        """
        last_text = ''  # 上次输出的文本

        try:
            async for message in self.ws:
                if isinstance(message, str):
                    message = message.encode('utf-8')

                parsed = parse_server_message(message)
                if not parsed:
                    continue

                if parsed['type'] == 'response':
                    text = parsed['text'] or ''
                    self.partial_text = text

                    # 只在文本变化时处理
                    if text and text != last_text:
                        print(f"\r  识别中: {text}  ", end='', flush=True)
                        
                        if self._on_text:
                            # 找出公共前缀长度
                            common_len = 0
                            for i in range(min(len(last_text), len(text))):
                                if last_text[i] == text[i]:
                                    common_len += 1
                                else:
                                    break
                            
                            # 需要删除的字符数 = 旧文本长度 - 公共前缀
                            delete_count = len(last_text) - common_len
                            # 需要输入的新内容 = 新文本从公共前缀之后的部分
                            new_content = text[common_len:]
                            
                            if delete_count > 0 or new_content:
                                self._on_text(new_content, delete_count)
                        
                        last_text = text

                    if parsed['is_final']:
                        self.final_text = text
                        self.is_done = True
                        print()
                        return

                elif parsed['type'] == 'error':
                    err = parsed['data']
                    print(f"\n  [!] ASR 错误: {err.get('message', err)}")
                    self.is_done = True
                    return

        except websockets.exceptions.ConnectionClosed:
            pass

    def stop(self):
        """停止录音（由热键松开触发）"""
        self.recorder.stop()


# ========== 全局热键 ==========

class VoiceInputApp:
    """语音输入法主应用

    持续追踪焦点窗口，自动记住最后一个非本终端的窗口作为输入目标。
    按 ` 开始/停止录音，识别结果自动粘贴到目标窗口。
    """

    def __init__(self):
        self.is_active = False
        self.session = None
        self._session_thread = None
        self._target_window = None
        self._my_terminal = get_active_window()  # 脚本启动时的终端窗口
        self._tracker_running = True

    def start(self):
        """启动应用"""
        print("╔══════════════════════════════════════════╗")
        print("║         语音输入法 已启动                 ║")
        print("║                                          ║")
        print("║  1. 先切到你要输入文字的窗口              ║")
        print("║  2. 按 空格 键开始录音                    ║")
        print("║  3. 说话                                  ║")
        print("║  4. 再按 空格 键停止，文字自动输入那个窗口 ║")
        print("║                                          ║")
        print("║  Ctrl+C 退出                             ║")
        print("╚══════════════════════════════════════════╝")
        print()
        print(f"  本终端窗口: {self._my_terminal}")
        print("  等待你切换到目标窗口...")
        print()

        # 后台线程持续追踪焦点窗口
        tracker = threading.Thread(target=self._track_focus, daemon=True)
        tracker.start()

        with keyboard.Listener(on_press=self._on_press) as listener:
            try:
                listener.join()
            except KeyboardInterrupt:
                self._tracker_running = False
                print("\n已退出")

    def _track_focus(self):
        """后台持续追踪焦点窗口，记住最后一个非终端窗口"""
        while self._tracker_running:
            try:
                current = get_active_window()
                if current and current != self._my_terminal:
                    if current != self._target_window:
                        self._target_window = current
                        print(f"  [追踪] 目标窗口已更新: {current}")
            except Exception:
                pass
            time.sleep(0.5)

    def _on_press(self, key):
        """按键事件"""
        if key == TOGGLE_KEY:
            if not self.is_active:
                self._start_recording()
            else:
                self._stop_recording()

    def _start_recording(self):
        """开始录音"""
        if not self._target_window:
            print("  [!] 还没有检测到目标窗口，请先点击一下你要输入文字的窗口")
            return

        self.is_active = True
        target = self._target_window
        is_term = is_terminal_window(target)
        window_type = "终端" if is_term else "GUI"
        print(f"  [录音中] 再按空格停止 -> 目标: {target} ({window_type})")

        # 创建会话，传入实时输出回调
        def on_new_text(text, delete_count=0):
            type_text(text, target_window=target, is_terminal=is_term, delete_count=delete_count)

        self.session = ASRSession(on_text=on_new_text)
        self._session_thread = threading.Thread(target=self._run_session, daemon=True)
        self._session_thread.start()

    def _run_session(self):
        """在独立线程中运行 ASR"""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result = loop.run_until_complete(self.session.run())
            if result:
                print(f"  完成: {result}")
            else:
                print("  (未识别到文字)")
        except Exception as e:
            print(f"  [!] 错误: {e}")
        finally:
            loop.close()
            self.is_active = False

    def _stop_recording(self):
        """停止录音"""
        print("⏹  停止录音，等待识别结果...")
        if self.session:
            self.session.stop()


# ========== 入口 ==========

if __name__ == '__main__':
    # 检查依赖
    deps_ok = True

    # 检查 arecord
    if subprocess.run(['which', 'arecord'], capture_output=True).returncode != 0:
        print("[!] 未找到 arecord，请安装: sudo apt install alsa-utils")
        deps_ok = False

    # 检查 xclip
    if subprocess.run(['which', 'xclip'], capture_output=True).returncode != 0:
        print("[!] 未找到 xclip，请安装: sudo apt install xclip")
        deps_ok = False

    if not deps_ok:
        sys.exit(1)

    # 检查 xdotool (警告但不退出)
    if subprocess.run(['which', 'xdotool'], capture_output=True).returncode != 0:
        print("[!] 未找到 xdotool，将尝试用 python-xlib 模拟按键")
        print("    建议安装: sudo apt install xdotool")
        print()

    app = VoiceInputApp()
    app.start()
