from __future__ import annotations

"""Keep Farm.py supervised across Minescript world/server transitions."""


import json
import os
import queue
import socket
import time
import threading
import builtins
import re
from pathlib import Path

import minescript as m
from system.lib.java import eval_pyjinn_script as eps

from system.lib.minescript import EventQueue, EventType, echo, execute


ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "Farm_watchdog_state.json"
BAN_STATE_FILE = ROOT / "Hypixel_ban_state.json"
STOP_FILE = ROOT / "Farm_watchdog.stop"
LOCK_FILE = ROOT / ".farm_watchdog.lock"


def minescript_script_command(script_name: str) -> str:
    """組出 Minescript 啟動指令（如 \\FarmBot/Farm）；資料夾由本檔實際位置推算，不寫死。"""
    folder = ROOT.name
    try:
        import system.lib.minescript as _ms_lib

        # <minescript>/system/lib/minescript.py → 往上三層就是 Minescript 目錄
        base = Path(_ms_lib.__file__).resolve().parents[2]
        rel = ROOT.relative_to(base).as_posix()
        folder = "" if rel == "." else rel
    except Exception:
        pass
    return "\\" + (folder + "/" if folder else "") + script_name
CONTROL_HOST = "127.0.0.1"
CONTROL_PORT = 38751
POLL_SECONDS = 3.0
RECONNECT_GRACE_SECONDS = 8.0
FAILED_CHECKS_BEFORE_RESTART = 3


def read_env() -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for raw_line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return values


ENV = read_env()
CONTROL_SECRET = ENV.get("FARMBOT_CONTROL_SECRET", "")
try:
    CONTROL_PORT = int(ENV.get("FARMBOT_CONTROL_PORT", str(CONTROL_PORT)))
except ValueError:
    CONTROL_PORT = 38751


def acquire_single_instance_lock():
    stream = LOCK_FILE.open("a+b")
    stream.seek(0, os.SEEK_END)
    if stream.tell() == 0:
        stream.write(b"\0")
        stream.flush()
    stream.seek(0)
    try:
        import msvcrt

        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    except ImportError:
        import fcntl

        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            return None
    except OSError:
        stream.close()
        return None
    return stream


def request_health(timeout: float = 2.0) -> dict | None:
    if not CONTROL_SECRET:
        return None
    payload = json.dumps(
        {"action": "health", "secret": CONTROL_SECRET},
        separators=(",", ":"),
    ).encode("utf-8") + b"\n"
    try:
        with socket.create_connection((CONTROL_HOST, CONTROL_PORT), timeout=timeout) as conn:
            conn.settimeout(timeout)
            conn.sendall(payload)
            data = bytearray()
            while len(data) < 4096:
                chunk = conn.recv(1024)
                if not chunk:
                    break
                data.extend(chunk)
                if b"\n" in chunk:
                    break
        line = bytes(data).split(b"\n", 1)[0]
        return json.loads(line.decode("utf-8")) if line else None
    except (OSError, ValueError, TimeoutError):
        return None



# Discord-to-MineScript bridge: execute() is called only by the Watchdog thread.
_DISCORD_RESTART_QUEUE = queue.Queue()

def _queue_restart_from_discord(timeout: float = 12.0) -> dict:
    pending = {"event": threading.Event(), "result": None}
    _DISCORD_RESTART_QUEUE.put(pending)
    if not pending["event"].wait(timeout):
        return {"ok": False, "error": "Watchdog 尚未回應 Farm 重啟要求，請稍後再試。"}
    return pending["result"] or {"ok": False, "error": "Watchdog 未回傳重啟結果。"}

def _restart_farm_now() -> dict:
    """只能在 Watchdog 執行緒呼叫（會用到 execute）。優先請 Farm.py 自己重啟，失敗就直接啟動新的 Farm job。"""
    health = request_health(timeout=1.0)
    if health is not None and health.get("ok"):
        result = request_farm("restart", timeout=8.0, _no_queue=True)
        if isinstance(result, dict) and result.get("ok"):
            return result
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError, TypeError):
        state = {}
    resume_f8 = bool(state.get("f8", True))
    state.update(restart_pending=True, resume_f8=resume_f8, f8=resume_f8)
    temporary = STATE_FILE.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, STATE_FILE)
    echo(f"§eDiscord 遠端重啟 Farm.py；恢復 F8={resume_f8}")
    execute(minescript_script_command("Farm"))
    return {
        "ok": True,
        "message": "Watchdog 已送出 Farm.py 啟動指令；"
                   + ("F8 將恢復開啟。" if resume_f8 else "F8 將維持關閉。"),
    }


def _process_discord_restart_queue() -> None:
    while True:
        try:
            pending = _DISCORD_RESTART_QUEUE.get_nowait()
        except queue.Empty:
            return
        try:
            pending["result"] = _restart_farm_now()
        except Exception as exc:
            pending["result"] = {
                "ok": False,
                "error": f"Watchdog 處理重啟失敗：{type(exc).__name__}: {exc}"
            }
        finally:
            pending["event"].set()


# ===== /update：更新後重啟 Farm.py 與 Watchdog 自己，並延續狀態 =====
RELAUNCH_FILE = ROOT / "Farm_watchdog_relaunch.json"   # 不放進 STATE_FILE，避免被 Farm.py 整檔覆寫
_FULL_RESTART_REQUEST = threading.Event()
_FULL_RESTART_FILES: list = []
_RELAUNCH_INFO: dict = {}
_UPDATE_LOCK = threading.Lock()


def _write_json_atomic(path: Path, data: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def _restore_relaunch_state() -> None:
    """新的 Watchdog 啟動時：讀回上一個 Watchdog 留下的記憶體內狀態（F10 暫停等），讀完就刪。"""
    global _BAN_LOCAL_PAUSED, _RELAUNCH_INFO
    try:
        info = json.loads(RELAUNCH_FILE.read_text(encoding="utf-8"))
        RELAUNCH_FILE.unlink()
    except (OSError, ValueError, TypeError):
        return
    if not isinstance(info, dict) or time.time() - float(info.get("ts", 0) or 0) > 180:
        return
    _RELAUNCH_INFO = info
    if info.get("ban_local_paused"):
        _BAN_LOCAL_PAUSED = True
    echo("§aWatchdog 已重啟：延續更新前的狀態"
         + ("（F10 暫停攔截仍然有效）" if _BAN_LOCAL_PAUSED else ""))


def _perform_full_restart() -> bool:
    """Watchdog 執行緒內：先存狀態 → 重啟 Farm.py → 關 Discord bot，交給 main() 重新啟動自己。

    注意：新的 Farm.py 啟動時自己也會拉起一個 Watchdog（_start_survival_watchdog），
    所以 RELAUNCH_FILE 要在重啟 Farm 之前寫好，讓那個新 Watchdog 知道要等舊的放鎖；
    兩邊同時啟動時由單一實例鎖保證只有一個存活。
    """
    _FULL_RESTART_REQUEST.clear()
    echo("§e/update：重啟 Farm.py 與 Watchdog（延續目前狀態）")
    try:
        _write_json_atomic(RELAUNCH_FILE, {
            "ts": time.time(),
            "ban_local_paused": bool(_BAN_LOCAL_PAUSED),   # Hypixel 倒數本身在 Hypixel_ban_state.json，不會掉
            "update_files": list(_FULL_RESTART_FILES),
        })
    except OSError as exc:
        echo(f"§c寫入 Watchdog 重啟狀態失敗：{exc}")
    try:
        health = request_health(timeout=1.0)
        if health is not None and health.get("ok"):
            # 農田剩餘時間 / F8 / 方向 寫進 STATE_FILE，新的 Farm.py 啟動時接續
            write_restart_marker(health, resume_f8=bool(health.get("f8", True)))
        result = _restart_farm_now()
        echo("§e" + str(result.get("message") or result.get("error") or "已送出 Farm 重啟"))
    except Exception as exc:
        echo(f"§cFarm.py 重啟失敗：{type(exc).__name__}: {exc}")
    _uimirror_stop()
    time.sleep(2.0)                    # 讓 Farm 新 job 先起來、Discord 回覆先送出
    stop_embedded_discord_bot()
    return True


def write_restart_marker(health: dict | None, resume_f8: bool) -> None:
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    state.update(
        restart_pending=True,
        resume_f8=resume_f8,
        run_started_at=(health or {}).get("run_started_at") or state.get("run_started_at"),
        run_deadline_at=(health or {}).get("run_deadline_at") or state.get("run_deadline_at"),
        auto_restart_at=(health or {}).get("auto_restart_at") or state.get("auto_restart_at"),
        direction=(health or {}).get("direction", state.get("direction", True)),
        f8=resume_f8,
    )
    temporary = STATE_FILE.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, STATE_FILE)



# ===== Hypixel ban-screen countdown (owned by the persistent Watchdog) =====
BAN_F10_KEY = 299
BAN_POLL_INTERVAL = 0.01
BAN_STATE_POLL_INTERVAL = 0.10
BAN_ADMIN_IDS = {1554407173981737045, 999062030101254256}
_DURATION_TOKEN_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_DURATION_FULL_RE = re.compile(r"\s*\d+\s*[dhms](?:\s+\d+\s*[dhms])*\s*", re.IGNORECASE)
_BAN_DEADLINE_AT: float | None = None
_BAN_STATE_MTIME_NS: int | None = None
_BAN_NEXT_STATE_POLL = 0.0
_BAN_LOCAL_PAUSED = False  # F10 暫停攔截；不刪除 Discord 設定的截止時間


def parse_ban_duration(value: str) -> int:
    """Parse `1145d 15h`; also tolerate the command's visible `time:` label."""
    if not isinstance(value, str):
        raise ValueError("時間格式錯誤。請使用例如：1145d 15h 或 29d 17h 34m 51s")

    value = value.strip()
    # Discord displays this as the parameter name. Accept it if it was copied
    # into the value, but do not require users to type it.
    value = re.sub(r"^(?:/hypixel_ban\s+)?time\s*:\s*", "", value, flags=re.IGNORECASE)
    if not _DURATION_FULL_RE.fullmatch(value):
        raise ValueError("時間格式錯誤。請使用例如：1145d 15h 或 29d 17h 34m 51s")

    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    seen: set[str] = set()
    total = 0
    for amount_text, unit_text in _DURATION_TOKEN_RE.findall(value):
        unit = unit_text.lower()
        if unit in seen:
            raise ValueError(f"時間單位 {unit} 重複，請每個單位只填一次。")
        seen.add(unit)
        total += int(amount_text) * units[unit]

    if total <= 0:
        raise ValueError("倒數時間必須大於 0。")
    return total


def format_ban_duration(seconds: float) -> str:
    remaining = max(0, int(seconds))
    days, remaining = divmod(remaining, 86400)
    hours, remaining = divmod(remaining, 3600)
    minutes, secs = divmod(remaining, 60)
    return f"{days}d {hours}h {minutes}m {secs}s"


def save_ban_deadline(duration_text: str, seconds: int, user_id: int) -> float:
    """Persist an absolute deadline; the Watchdog loop owns all game actions."""
    global _BAN_DEADLINE_AT, _BAN_STATE_MTIME_NS, _BAN_NEXT_STATE_POLL, _BAN_LOCAL_PAUSED
    _BAN_LOCAL_PAUSED = False
    now = time.time()
    deadline = now + int(seconds)
    state = {
        "deadline_at": deadline,
        "duration_text": duration_text,
        "created_at": now,
        "created_by": int(user_id),
    }
    temporary = BAN_STATE_FILE.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, BAN_STATE_FILE)

    # Discord runs on its own thread. Publish the new deadline immediately,
    # while leaving mtime unset so the next Watchdog tick marks it as changed
    # and performs the first Hypixel-only disconnect if already connected.
    _BAN_DEADLINE_AT = deadline
    _BAN_STATE_MTIME_NS = None
    _BAN_NEXT_STATE_POLL = 0.0
    return deadline


def clear_ban_deadline() -> None:
    global _BAN_DEADLINE_AT, _BAN_STATE_MTIME_NS
    _BAN_DEADLINE_AT = None
    _BAN_STATE_MTIME_NS = None
    try:
        BAN_STATE_FILE.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        echo(f"§c無法清除 Hypixel 倒數狀態：{exc}")


def _load_ban_deadline_if_changed() -> bool:
    'Reload the absolute deadline only when its persisted file changes.'
    global _BAN_DEADLINE_AT, _BAN_STATE_MTIME_NS
    try:
        stat = BAN_STATE_FILE.stat()
        if _BAN_STATE_MTIME_NS == stat.st_mtime_ns:
            return False
        state = json.loads(BAN_STATE_FILE.read_text(encoding="utf-8"))
        deadline = float(state["deadline_at"])
        if deadline <= 0:
            raise ValueError("invalid deadline")
        _BAN_DEADLINE_AT = deadline
        _BAN_STATE_MTIME_NS = stat.st_mtime_ns
        echo(f"§eHypixel 倒數已載入：{format_ban_duration(deadline - time.time())}")
        return True
    except FileNotFoundError:
        changed = _BAN_DEADLINE_AT is not None or _BAN_STATE_MTIME_NS is not None
        _BAN_DEADLINE_AT = None
        _BAN_STATE_MTIME_NS = None
        return changed
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        echo(f"§cHypixel 倒數狀態讀取失敗：{type(exc).__name__}: {exc}")
        return False


def _disconnect_from_hypixel(remaining_seconds: float) -> bool:
    """Poll Minecraft directly through Pyjinn and disconnect only from Hypixel."""
    countdown = format_ban_duration(remaining_seconds)
    script = r"""
mc = JavaClass("net.minecraft.client.Minecraft").getInstance()
server = mc.getCurrentServer()
result = False

if server is not None and server.ip is not None:
    address = str(server.ip).lower().strip()
    host = address.split(":")[0].rstrip(".")

    if host == "hypixel.net" or host.endswith(".hypixel.net"):
        Component = JavaClass("net.minecraft.network.chat.Component")
        Formatting = JavaClass("net.minecraft.ChatFormatting")
        line1 = Component.literal("You are temporarily banned for ").withColor(0xFF5555)
        line1 = line1.append(Component.literal("__COUNTDOWN__").withColor(0xFFFFFF))
        line1 = line1.append(Component.literal(" from this server!").withColor(0xFF5555))
        line2 = Component.literal(
            "Reason: Your account's security appeal was processed and the account "
            "has entered a recovery phase and will be able to access the server "
            "again after 30 days. Use this time to change passwords, emails and "
            "security questions."
        ).withColor(0xFFFFFF)
        line3 = Component.literal("Find out more: ").withColor(0xAAAAAA)
        url = Component.literal("https://www.hypixel.net/appeal").withColor(0x55FFFF).withStyle(Formatting.UNDERLINE)
        line3 = line3.append(url)
        message = Component.literal("")
        message = message.append(line1)
        message = message.append(Component.literal("\n"))
        message = message.append(line2)
        message = message.append(Component.literal("\n"))
        message = message.append(line3)
        connection = mc.getConnection()
        if connection is not None and connection.getConnection() is not None:
            connection.getConnection().disconnect(message)
            result = True
result
""".replace("__COUNTDOWN__", countdown)
    try:
        return bool(eps(script))
    except Exception as exc:
        echo(f"§cHypixel 斷線畫面執行失敗：{type(exc).__name__}: {exc}")
        return False


def watchdog_ban_tick(force_disconnect: bool = False) -> None:
    'Maintain the deadline independently of Farm.py/test.py.'
    global _BAN_NEXT_STATE_POLL
    now_mono = time.monotonic()
    changed = False
    if now_mono >= _BAN_NEXT_STATE_POLL:
        _BAN_NEXT_STATE_POLL = now_mono + BAN_STATE_POLL_INTERVAL
        changed = _load_ban_deadline_if_changed()

    deadline = _BAN_DEADLINE_AT
    if deadline is None:
        return
    if _BAN_LOCAL_PAUSED:
        return
    remaining = deadline - time.time()
    if remaining <= 0:
        clear_ban_deadline()
        echo("§aHypixel 倒數已結束，停止攔截 Hypixel 連線")
        return

    # 不等待 WORLD 事件：每個 0.01 秒主迴圈都透過 Pyjinn
    # 直接查詢 Minecraft.getCurrentServer()，加入伺服器後立即判斷。
    if _disconnect_from_hypixel(remaining):
        echo(f"§eHypixel 倒數攔截已執行：{format_ban_duration(remaining)}")


# ===== 重新加入伺服器（停在主畫面／斷線畫面時） =====
# 平常用 Discord 的 /rejoin 手動觸發。想要掉線就自動重連的話，把下面改成 True：
# 自動模式只在「離線前 F8 為開」、沒有 Hypixel 倒數攔截時才會重連；結果會同時發到聊天欄與 Discord 頻道。
AUTO_REJOIN_ENABLED = False
REJOIN_ABSENT_SECONDS = 15.0                 # 離開世界超過這麼久才開始重連（避免伺服器轉移時誤判）
REJOIN_DELAYS = [0.0, 30.0, 90.0, 180.0, 300.0]   # 各次嘗試之間的等待秒數（之後都用最後一個）
REJOIN_MAX_ATTEMPTS = 10                     # 同一次斷線最多嘗試幾次，之後放棄並通知
REJOIN_CONNECT_WAIT = 25.0                   # 每次嘗試後至少等這麼久再判斷是否成功
REJOIN_DEFAULT_ADDRESS = "mc.hypixel.net"    # 從沒記錄過伺服器位址時使用
REJOIN_SERVER_FILE = ROOT / "Farm_last_server.json"

_REJOIN_WORLD_POLL = r"""
mc = JavaClass("net.minecraft.client.Minecraft").getInstance()
server = mc.getCurrentServer()
ip = ""
if server is not None and server.ip is not None:
    ip = str(server.ip)
flag = "0"
if mc.level is not None and mc.player is not None:
    flag = "1"
out = flag + "|" + ip
out
"""

_REJOIN_SCRIPT = r"""
Minecraft = JavaClass("net.minecraft.client.Minecraft")
System = JavaClass("java.lang.System")
mc = Minecraft.getInstance()
MY_GEN = str(System.nanoTime())
System.setProperty("farmbot.rejoin.gen", MY_GEN)

def short(e):
    s = str(e).split("\n")[0]
    if len(s) > 100:
        return s[:100]
    return s

def make_data(addr_text):
    ServerData = JavaClass("net.minecraft.client.multiplayer.ServerData")
    try:
        DataType = JavaClass("net.minecraft.client.multiplayer.ServerData$Type")
        return ServerData("FarmBot", addr_text, DataType.OTHER)
    except Exception as e1:
        pass
    return ServerData("FarmBot", addr_text, False)

def do_connect(addr_text):
    ConnectScreen = JavaClass("net.minecraft.client.gui.screens.ConnectScreen")
    ServerAddress = JavaClass("net.minecraft.client.multiplayer.resolver.ServerAddress")
    TitleScreen = JavaClass("net.minecraft.client.gui.screens.TitleScreen")
    addr = ServerAddress.parseString(addr_text)
    data = make_data(addr_text)
    parent = TitleScreen()
    errs = ""
    try:
        ConnectScreen.startConnecting(parent, mc, addr, data, False, None)
        return "ok startConnecting(6 args)"
    except Exception as e:
        errs = errs + "6args: " + short(e) + " | "
    try:
        ConnectScreen.startConnecting(parent, mc, addr, data, False)
        return "ok startConnecting(5 args)"
    except Exception as e:
        errs = errs + "5args: " + short(e)
    return "err " + errs

def on_tick(*args):
    try:
        if System.getProperty("farmbot.rejoin.gen") != MY_GEN:
            return
        req = System.getProperty("farmbot.rejoin.req")
        if req is None:
            return
        System.clearProperty("farmbot.rejoin.req")
        System.setProperty("farmbot.rejoin.res", do_connect(str(req)))
    except Exception as e:
        System.setProperty("farmbot.rejoin.res", "err " + short(e))

add_event_listener("tick", on_tick)
"""

_REJOIN_ADDR_RE = re.compile(r"^[A-Za-z0-9._:-]{3,100}$")


def _rejoin_notify(text: str) -> None:
    """聊天欄＋Discord 頻道各發一次（Discord 不在或失敗就算了）。"""
    try:
        echo(text)
    except Exception:
        pass
    loop = _DISCORD_LOOP
    if loop is not None and loop.is_running():
        try:
            asyncio.run_coroutine_threadsafe(_notify_channel(text, 0.0), loop)
        except Exception:
            pass


def _rejoin_blocked_by_ban() -> bool:
    deadline = _BAN_DEADLINE_AT
    return deadline is not None and not _BAN_LOCAL_PAUSED and (deadline - time.time()) > 0


class _RejoinManager:
    def __init__(self) -> None:
        self.script_started = False
        self.absent_since: float | None = None
        self.attempts = 0
        self.next_at = 0.0
        self.next_poll = 0.0
        self.gave_up = False
        self.skip_notified = ""
        self.manual_since: float | None = None
        self.last_server = self._load_server()

    @staticmethod
    def _load_server() -> str:
        try:
            value = str(json.loads(REJOIN_SERVER_FILE.read_text(encoding="utf-8")).get("address", "")).strip()
            return value if _REJOIN_ADDR_RE.match(value) else ""
        except Exception:
            return ""

    def _save_server(self, address: str) -> None:
        self.last_server = address
        try:
            REJOIN_SERVER_FILE.write_text(json.dumps({"address": address}), encoding="utf-8")
        except OSError:
            pass

    def _request_connect(self, address: str) -> str:
        if not self.script_started:
            eps(_REJOIN_SCRIPT)
            self.script_started = True
        prop = 'JavaClass("java.lang.System")'
        eps(f'{prop}.clearProperty("farmbot.rejoin.res")')
        eps(f'{prop}.setProperty("farmbot.rejoin.req", "{address}")')
        deadline = time.time() + 6.0
        while time.time() < deadline:
            time.sleep(0.2)
            result = _read_java_property("farmbot.rejoin.res")
            if result:
                return str(result)
        return "err 逾時（遊戲 tick 沒有回應）"

    def _reset(self) -> None:
        self.absent_since = None
        self.attempts = 0
        self.gave_up = False
        self.skip_notified = ""

    def manual_rejoin(self, address: str | None) -> dict:
        """給 /rejoin 用：只能在 Watchdog 主迴圈呼叫（Minescript 呼叫限制）。"""
        try:
            raw = str(eps(_REJOIN_WORLD_POLL))
        except Exception as exc:
            return {"ok": False, "message": f"無法查詢遊戲狀態：{type(exc).__name__}: {exc}"}
        if raw.partition("|")[0] == "1":
            return {"ok": False, "message": "目前已經在遊戲世界裡，不需要重新加入。"}
        if _rejoin_blocked_by_ban():
            return {"ok": False, "message": "Hypixel 倒數攔截啟用中，連回去會立刻被攔截；請先用 /hypixel_ban_stop。"}
        target = (address or "").strip() or self.last_server or REJOIN_DEFAULT_ADDRESS
        if not _REJOIN_ADDR_RE.match(target):
            return {"ok": False, "message": "伺服器位址格式不正確（只能有英數字、. : _ -）。"}
        try:
            result = self._request_connect(target)
        except Exception as exc:
            result = f"err {type(exc).__name__}: {exc}"
        if result.startswith("ok"):
            self.manual_since = time.monotonic()
            self.next_poll = 0.0
            return {"ok": True, "message": f"已送出連線要求 → {target}（{result}）。進入世界後會再通知。"}
        return {"ok": False, "message": f"連線要求失敗 → {target}：{result}"}

    def tick(self, last_f8: bool) -> None:
        active = AUTO_REJOIN_ENABLED or self.manual_since is not None
        now = time.monotonic()
        if now < self.next_poll:
            return
        self.next_poll = now + (4.0 if active else 60.0)   # 沒啟用時只偶爾查一次，順便記錄伺服器位址
        try:
            raw = str(eps(_REJOIN_WORLD_POLL))
        except Exception:
            return
        in_world, _, address = raw.partition("|")
        address = address.strip()

        if in_world == "1":
            if address and address != self.last_server and _REJOIN_ADDR_RE.match(address):
                self._save_server(address)
            if self.manual_since is not None:
                self.manual_since = None
                _rejoin_notify("✅ 手動重連成功，已回到遊戲世界")
            if self.absent_since is not None:
                if self.attempts > 0:
                    _rejoin_notify(f"✅ 已回到遊戲世界（共重連嘗試 {self.attempts} 次）")
                self._reset()
            return

        # ---- 目前不在世界裡（主畫面／斷線畫面／載入中）----
        if self.manual_since is not None and now - self.manual_since > 90.0:
            self.manual_since = None
            _rejoin_notify("⚠️ 手動重連 90 秒後仍沒進入世界，可以再用 /rejoin 試一次")
        if not AUTO_REJOIN_ENABLED:
            return
        if self.absent_since is None:
            self.absent_since = now
            self.next_at = now + REJOIN_ABSENT_SECONDS
            return
        if self.gave_up or now < self.next_at:
            return

        if _rejoin_blocked_by_ban():
            if self.skip_notified != "ban":
                self.skip_notified = "ban"
                _rejoin_notify("⏸️ 目前不在遊戲裡，但 Hypixel 倒數攔截啟用中，不自動重連")
            return
        if not last_f8:
            if self.skip_notified != "f8":
                self.skip_notified = "f8"
                _rejoin_notify("⏸️ 目前不在遊戲裡，但離線前 F8 是關的，不自動重連")
            return

        if self.attempts >= REJOIN_MAX_ATTEMPTS:
            self.gave_up = True
            _rejoin_notify(f"❌ 自動重連已嘗試 {self.attempts} 次仍未成功，已放棄，請手動處理")
            return

        self.attempts += 1
        address = self.last_server or REJOIN_DEFAULT_ADDRESS
        try:
            result = self._request_connect(address)
        except Exception as exc:
            result = f"err {type(exc).__name__}: {exc}"
        delay = REJOIN_DELAYS[min(self.attempts, len(REJOIN_DELAYS) - 1)]
        self.next_at = time.monotonic() + max(delay, REJOIN_CONNECT_WAIT)
        _rejoin_notify(f"🔄 自動重連第 {self.attempts} 次 → {address}：{result}")


_REJOIN = _RejoinManager()
_REJOIN_REQUESTS: "queue.Queue[dict]" = queue.Queue()


def request_rejoin(address: str | None = None, timeout: float = 45.0) -> dict:
    """可從任何執行緒呼叫：把要求交給 Watchdog 主迴圈處理，並等結果。"""
    box = {"event": threading.Event(), "address": address, "result": None}
    _REJOIN_REQUESTS.put(box)
    if not box["event"].wait(timeout):
        return {"ok": False, "message": "Watchdog 主迴圈沒有回應（可能正在重啟）"}
    return box["result"] or {"ok": False, "message": "沒有結果"}


def _process_rejoin_requests() -> None:
    while True:
        try:
            box = _REJOIN_REQUESTS.get_nowait()
        except queue.Empty:
            return
        try:
            box["result"] = _REJOIN.manual_rejoin(box.get("address"))
        except Exception as exc:
            box["result"] = {"ok": False, "message": f"處理重連失敗：{type(exc).__name__}: {exc}"}
        finally:
            box["event"].set()


# ===== 遠端串流與操控（WebRTC P2P）=====
# 畫面（影片）與鍵盤滑鼠（資料通道）都是電腦 ↔ 網頁直連，不經過 Firebase；
# Firebase 只傳「連線握手」的幾 KB（走原本的 cmd/res），握手一律要簽名。
# 需要套件：aiortc、numpy → 在 Discord 執行 /install_remote 安裝（純 Minecraft 擷取，不需 mss）。
import hashlib
import hmac

STREAM_KEY = "c7610b5abb0abfb3e6045b55402b1a0e"   # 要和 farmbot_stream.html 裡的 STREAM_KEY 相同（私人倉庫才可寫在這裡）
STREAM_FPS = 20
STREAM_WIDTH = 1280                               # 影片寬度上限（高度依螢幕比例）
STREAM_STUN = "stun:stun.l.google.com:19302"
STREAM_OFFER_MAX_AGE = 120.0                      # 握手簽名的有效秒數
LOOK_SENSITIVITY = 0.12                           # 滑鼠移動 1 像素 = 轉幾度
INPUT_DEADMAN_SECONDS = 1.5                       # 網頁超過這麼久沒心跳，就放開所有按鍵

_STREAM = {"loop": None, "pc": None, "channel": None, "track": None}
_MC_STREAM = {"want": False, "fallback_req": False, "fallback_path": None}


def _mc_stream_tick() -> None:
    """當 Farm.py 沒回應時，由 Watchdog 主執行緒代為呼叫 m.screenshot() 作為備援。"""
    if not _MC_STREAM["want"] or not _MC_STREAM["fallback_req"]:
        return
    _MC_STREAM["fallback_req"] = False
    target = ROOT / "farmbot_stream_fallback.png"
    try:
        m.screenshot(str(target))
        _MC_STREAM["fallback_path"] = target
    except Exception:
        _MC_STREAM["fallback_path"] = None


_STREAM_USED_SIGS: dict[str, float] = {}
_INPUT_QUEUE: "queue.Queue[dict]" = queue.Queue()
_INPUT = {"enabled": False, "pressed": set(), "pulses": [], "last_seen": 0.0, "next_reassert": 0.0}
_RUNTIME = {"f8": False}

_KEYMAP = {
    "KeyW": "key.forward", "KeyS": "key.back", "KeyA": "key.left", "KeyD": "key.right",
    "Space": "key.jump", "ShiftLeft": "key.sneak", "ShiftRight": "key.sneak",
    "ControlLeft": "key.sprint", "ControlRight": "key.sprint",
    "KeyE": "key.inventory", "KeyQ": "key.drop", "KeyF": "key.swapOffhand",
}
for _n in range(1, 10):
    _KEYMAP[f"Digit{_n}"] = f"key.hotbar.{_n}"
_PULSE_KEYS = {"key.inventory", "key.drop", "key.swapOffhand"} | {f"key.hotbar.{_n}" for _n in range(1, 10)}


def _stream_sign(*parts: str) -> str:
    return hmac.new(STREAM_KEY.encode("utf-8"), ".".join(parts).encode("utf-8"), hashlib.sha256).hexdigest()


def _stream_send(payload: dict) -> None:
    """從任何執行緒傳訊息給網頁（要丟回串流的 asyncio 執行緒）。"""
    loop, channel = _STREAM.get("loop"), _STREAM.get("channel")
    if loop is None or channel is None:
        return
    try:
        loop.call_soon_threadsafe(lambda: channel.send(json.dumps(payload, ensure_ascii=False)))
    except Exception:
        pass


def _stream_ensure_loop():
    if _STREAM["loop"] is not None:
        return _STREAM["loop"]
    import asyncio
    loop = asyncio.new_event_loop()

    def _run() -> None:
        asyncio.set_event_loop(loop)
        loop.run_forever()

    threading.Thread(target=_run, name="FarmBot-Stream", daemon=True).start()
    _STREAM["loop"] = loop
    return loop


def _make_screen_track():
    """純 Minecraft 視訊軌：直接使用現有的 Farm.py screenshot 方法（不需 mss / 螢幕錄製權限，MacBook 也可用）。"""
    import asyncio
    import io
    from fractions import Fraction

    import av
    import numpy as np
    from aiortc import VideoStreamTrack

    class MinecraftScreenshotTrack(VideoStreamTrack):
        kind = "video"

        def __init__(self) -> None:
            super().__init__()
            self._start = None
            self._ts = 0
            self._step = int(90000 / max(1, STREAM_FPS))
            self._lock = threading.Lock()
            self._latest_frame = None  # av.VideoFrame (yuv420p)
            self._stopped = False
            _MC_STREAM["want"] = True
            threading.Thread(target=self._capture_loop, name="FarmBot-MCShot", daemon=True).start()

        @staticmethod
        def _decode_png(raw: bytes):
            try:
                from PIL import Image
                pil_img = Image.open(io.BytesIO(raw)).convert("RGBA")
                w, h = pil_img.size
                frame = av.VideoFrame.from_ndarray(np.asarray(pil_img), format="rgba")
            except ImportError:
                try:
                    container = av.open(io.BytesIO(raw))
                except Exception:
                    container = av.open(io.BytesIO(raw), format="png_pipe")
                frame = next(container.decode(video=0))
                w, h = frame.width, frame.height
            tw = max(2, (min(STREAM_WIDTH, w) // 2) * 2)
            th = max(2, (int(h * tw / w) // 2) * 2)
            return frame.reformat(width=tw, height=th, format="yuv420p")

        def _grab_one_png(self) -> bytes | None:
            res = request_farm("screenshot", timeout=3.0)
            file_path = None
            is_farm_tmp = False
            if res.get("ok") and res.get("screenshot"):
                file_path = Path(res["screenshot"])
                is_farm_tmp = file_path.name.startswith("farmbot_")
            else:
                # Farm.py 未啟動時，請 Watchdog 主執行緒用 m.screenshot() 截一張
                _MC_STREAM["fallback_path"] = None
                _MC_STREAM["fallback_req"] = True
                wait_end = time.monotonic() + 2.0
                while not self._stopped and time.monotonic() < wait_end:
                    if _MC_STREAM["fallback_path"] is not None:
                        file_path = _MC_STREAM["fallback_path"]
                        is_farm_tmp = True
                        break
                    time.sleep(0.05)
            if file_path is None:
                return None

            deadline = time.monotonic() + 2.5
            while not self._stopped and time.monotonic() < deadline:
                try:
                    if file_path.is_file() and file_path.stat().st_size > 0:
                        break
                except OSError:
                    pass
                time.sleep(0.05)

            if not file_path.is_file():
                return None
            time.sleep(0.03)
            try:
                raw = file_path.read_bytes()
            except OSError:
                return None
            finally:
                if is_farm_tmp:
                    try:
                        file_path.unlink()
                    except OSError:
                        pass
            return raw if raw else None

        def _capture_loop(self) -> None:
            while not self._stopped:
                try:
                    raw = self._grab_one_png()
                    if raw:
                        frame = self._decode_png(raw)
                        with self._lock:
                            self._latest_frame = frame
                    else:
                        time.sleep(0.2)
                except Exception:
                    time.sleep(0.2)

        async def recv(self):
            now = time.time()
            if self._start is None:
                self._start = now
                self._ts = 0
            else:
                self._ts += self._step
                due = self._start + self._ts / 90000.0
                if due - now > 0:
                    await asyncio.sleep(due - now)
                elif now - due > 1.0:
                    self._start = now - self._ts / 90000.0
            with self._lock:
                frame = self._latest_frame
            if frame is None:
                blank = np.zeros((360, 640, 4), dtype=np.uint8)
                frame = av.VideoFrame.from_ndarray(blank, format="rgba").reformat(width=640, height=360, format="yuv420p")
            frame.pts = self._ts
            frame.time_base = Fraction(1, 90000)
            return frame

        def stop(self) -> None:
            self._stopped = True
            _MC_STREAM["want"] = False
            super().stop()

    return MinecraftScreenshotTrack()


async def _stream_close_peer() -> None:
    pc, track = _STREAM.get("pc"), _STREAM.get("track")
    _STREAM["pc"] = _STREAM["channel"] = _STREAM["track"] = None
    _INPUT_QUEUE.put({"t": "release_all", "off": True})
    if track is not None:
        try:
            track.stop()
        except Exception:
            pass
    if pc is not None:
        try:
            await pc.close()
        except Exception:
            pass


async def _stream_handle_offer(sdp: str, kind: str) -> dict:
    from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription

    await _stream_close_peer()
    pc = RTCPeerConnection(RTCConfiguration([RTCIceServer(urls=STREAM_STUN)]))
    track = _make_screen_track()
    _STREAM["pc"], _STREAM["track"] = pc, track
    pc.addTrack(track)

    @pc.on("datachannel")
    def _on_channel(channel) -> None:
        _STREAM["channel"] = channel

        @channel.on("message")
        def _on_message(message) -> None:
            try:
                data = json.loads(message)
            except (TypeError, ValueError):
                return
            if isinstance(data, dict):
                _INPUT["last_seen"] = time.monotonic()
                if data.get("t") != "ping":
                    _INPUT_QUEUE.put(data)

        @channel.on("close")
        def _on_close() -> None:
            _INPUT_QUEUE.put({"t": "release_all", "off": True})

    @pc.on("connectionstatechange")
    async def _on_state() -> None:
        if pc.connectionState in ("failed", "closed") and _STREAM.get("pc") is pc:
            await _stream_close_peer()

    await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type=kind))
    answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)
    return {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}


def _remote_stream_offer(args: dict) -> dict:
    """網頁送來的簽名握手（走 Firebase cmd）。驗證通過才會建立 WebRTC 連線。"""
    sdp, kind, ts, sig = args.get("sdp"), args.get("type"), args.get("ts"), args.get("sig")
    if not (isinstance(sdp, str) and isinstance(kind, str) and isinstance(sig, str)
            and isinstance(ts, (int, float)) and len(sdp) < 60000):
        return {"ok": False, "message": "握手資料格式不正確"}
    if abs(time.time() * 1000 - ts) > STREAM_OFFER_MAX_AGE * 1000:
        return {"ok": False, "message": "握手已過期（請確認電腦與裝置時間正確）"}
    expected = _stream_sign("offer", str(int(ts)), sdp)
    if not hmac.compare_digest(expected, sig):
        return {"ok": False, "message": "簽名錯誤：金鑰不一致"}
    now = time.time()
    for key in [k for k, t in _STREAM_USED_SIGS.items() if now - t > 600]:
        _STREAM_USED_SIGS.pop(key, None)
    if sig in _STREAM_USED_SIGS:
        return {"ok": False, "message": "重複的握手，已忽略"}
    _STREAM_USED_SIGS[sig] = now

    try:
        import aiortc, av, numpy      # noqa: F401  只是檢查套件在不在
    except ImportError as exc:
        return {"ok": False, "message": f"電腦缺少套件 {exc.name}，請在 Discord 執行 /install_remote"}
    try:
        import asyncio
        loop = _stream_ensure_loop()
        answer = asyncio.run_coroutine_threadsafe(_stream_handle_offer(sdp, kind), loop).result(timeout=25)
    except Exception as exc:
        return {"ok": False, "message": f"建立串流失敗：{type(exc).__name__}: {exc}"}
    return {"ok": True, "answer": answer, "asig": _stream_sign("answer", str(int(ts)), answer["sdp"]),
            "message": "串流握手完成"}


def _remote_stream_close(_args: dict) -> dict:
    loop = _STREAM.get("loop")
    if loop is not None:
        import asyncio
        try:
            asyncio.run_coroutine_threadsafe(_stream_close_peer(), loop).result(timeout=10)
        except Exception:
            pass
    return {"ok": True, "message": "串流已關閉"}


def _install_stream_packages() -> dict:
    import subprocess
    import sys
    cmd = [sys.executable, "-m", "pip", "install", "aiortc", "numpy"]
    flags = 0x08000000 if sys.platform.startswith("win") else 0

    def _run(extra: list) -> "subprocess.CompletedProcess":
        return subprocess.run(cmd + extra, capture_output=True, text=True, timeout=900, creationflags=flags)

    try:
        proc = _run([])
        output = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0 and "externally-managed-environment" in output:
            proc = _run(["--break-system-packages"])
            output = (proc.stdout or "") + (proc.stderr or "")
    except Exception as exc:
        return {"ok": False, "message": f"安裝程序無法執行：{type(exc).__name__}: {exc}"}
    tail = " / ".join(line.strip() for line in output.strip().splitlines()[-4:])
    return {"ok": proc.returncode == 0, "message": f"{sys.executable}：{tail}"[:1500]}


# ───── 輸入注入（只能在 Watchdog 主迴圈呼叫 Minescript）─────
def _input_release_all(ms, reason: str = "") -> None:
    for key in list(_INPUT["pressed"]):
        try:
            ms.press_key_bind(key, False)
        except Exception:
            pass
    _INPUT["pressed"].clear()
    _INPUT["pulses"].clear()
    if reason:
        echo(f"§e遠端操控：已放開所有按鍵（{reason}）")


def _input_press(ms, key: str, down: bool) -> None:
    try:
        ms.press_key_bind(key, down)
    except Exception as exc:
        echo(f"§c遠端操控按鍵失敗 {key}：{type(exc).__name__}: {exc}")
        return
    if down:
        _INPUT["pressed"].add(key)
    else:
        _INPUT["pressed"].discard(key)


def _process_stream_input() -> None:
    """每圈主迴圈呼叫一次；沒事做時立刻返回。"""
    now = time.monotonic()
    if _INPUT_QUEUE.empty() and not _INPUT["pressed"] and not _INPUT["pulses"]:
        return
    try:
        import minescript as ms
    except Exception:
        ms = None
    dx = dy = 0.0
    while True:
        try:
            event = _INPUT_QUEUE.get_nowait()
        except queue.Empty:
            break
        kind = event.get("t")
        if isinstance(kind, str) and kind.startswith("ui_"):
            _uimirror_handle_message(event)
            continue
        if ms is None:
            continue
        if kind == "release_all":
            _input_release_all(ms)
            if event.get("off"):
                _INPUT["enabled"] = False
            continue
        if kind == "control":
            if event.get("on"):
                if _RUNTIME["f8"]:
                    _stream_send({"t": "control", "ok": False, "message": "Farm 的 F8 還開著，請先關閉再操控"})
                else:
                    _INPUT["enabled"] = True
                    _stream_send({"t": "control", "ok": True})
                    echo("§e遠端操控已開啟")
            else:
                _INPUT["enabled"] = False
                _input_release_all(ms, "操控模式關閉")
                _stream_send({"t": "control", "ok": True, "on": False})
            continue
        if not _INPUT["enabled"]:
            continue
        if kind == "key":
            key = _KEYMAP.get(str(event.get("code", "")))
            if key is None:
                continue
            down = bool(event.get("down"))
            if key in _PULSE_KEYS:
                if down:
                    _input_press(ms, key, True)
                    _INPUT["pulses"].append((now + 0.08, key))
            else:
                _input_press(ms, key, down)
        elif kind == "mouse":
            try:
                dx += float(event.get("dx", 0))
                dy += float(event.get("dy", 0))
            except (TypeError, ValueError):
                pass
        elif kind == "click":
            key = "key.attack" if event.get("btn") == 0 else "key.use" if event.get("btn") == 2 else None
            if key:
                _input_press(ms, key, bool(event.get("down")))
        elif kind == "chat":
            text = str(event.get("text", ""))[:256].strip()
            if text:
                try:
                    ms.chat(text)
                except Exception as exc:
                    echo(f"§c遠端聊天送出失敗：{type(exc).__name__}: {exc}")

    if ms is not None:
        if (dx or dy) and _INPUT["enabled"]:
            try:
                yaw, pitch = ms.player_orientation()
                ms.player_set_orientation(yaw + dx * LOOK_SENSITIVITY, max(-90.0, min(90.0, pitch + dy * LOOK_SENSITIVITY)))
            except Exception as exc:
                echo(f"§c遠端轉視角失敗：{type(exc).__name__}: {exc}")

        for due, key in [p for p in _INPUT["pulses"] if p[0] <= now]:
            _input_press(ms, key, False)
            _INPUT["pulses"].remove((due, key))

        if _INPUT["pressed"]:
            if now - _INPUT["last_seen"] > INPUT_DEADMAN_SECONDS:
                _input_release_all(ms, "網頁沒有回應")
            elif now >= _INPUT["next_reassert"]:
                _INPUT["next_reassert"] = now + 0.25            # 進出選單時遊戲會清掉按鍵狀態，定期補按
                for key in list(_INPUT["pressed"]):
                    if key not in _PULSE_KEYS:
                        try:
                            ms.press_key_bind(key, True)
                        except Exception:
                            pass



# ===== UI 遠端移動（整合自 uimirror.py，透過 WebRTC DataChannel 同步）=====
UIMIRROR_OFFSETS_FILE = ROOT / "uimirror_offsets.json"
UIMIRROR_STATE_FILE = ROOT / "uimirror_state.json"
UIMIRROR_CMD_FILE = ROOT / "uimirror_cmd.txt"

_UIMIRROR_HUD_ELEMENTS = [
    "HOTBAR",
    "HELD_ITEM_TOOLTIP",
    "HEALTH_BAR",
    "ARMOR_BAR",
    "FOOD_BAR",
    "AIR_BAR",
    "MOUNT_HEALTH",
    "INFO_BAR",
    "EXPERIENCE_LEVEL",
    "CROSSHAIR",
    "SCOREBOARD",
    "STATUS_EFFECTS",
    "BOSS_BAR",
]

_UIMIRROR_PYJINN = r"""
#UIMIRROR
mc = JavaClass("net.minecraft.client.Minecraft").getInstance()
ScreenCls = JavaClass("net.minecraft.client.gui.screens.Screen")
AbstractWidget = JavaClass("net.minecraft.client.gui.components.AbstractWidget")
Files = JavaClass("java.nio.file.Files")
File = JavaClass("java.io.File")
Thread = JavaClass("java.lang.Thread")
System = JavaClass("java.lang.System")
FileWriter = JavaClass("java.io.FileWriter")
LocalTime = JavaClass("java.time.LocalTime")
BASE = "__BASE__"
LOG_PATH = BASE + "uimirror_log.txt"
STATE_PATH = BASE + "uimirror_state.json"
CMD_PATH = BASE + "uimirror_cmd.txt"
def wlog(msg):
    try:
        w = FileWriter(LOG_PATH, True)
        w.write(LocalTime.now().toString() + " " + msg + System.lineSeparator())
        w.close()
    except:
        pass
MY_GEN = str(System.nanoTime())
System.setProperty("uimirror.gen", MY_GEN)
NAMES = []
__ENTRIES__
S = {"holder": None, "field": None, "n": 0, "last": "", "orig": {}, "moved": {}, "offs": {}, "hud": {}, "regd": [], "pushed": {}, "running": False, "errs": 0, "style": "", "restoring": False, "hb": "", "hb_same": 0}
def alive():
    return System.getProperty("uimirror.gen") == MY_GEN
SCREEN_TYPE = "net.minecraft.client.gui.screens.Screen"
def scan_holder(obj):
    cls = obj.getClass()
    guard = 0
    while cls is not None and guard < 8:
        guard = guard + 1
        try:
            fields = cls.getDeclaredFields()
        except:
            break
        for f in fields:
            try:
                f.setAccessible(True)
                tn = str(f.getType().getName())
                hit = tn == SCREEN_TYPE
                if not hit:
                    v = f.get(obj)
                    hit = v is not None and isinstance(v, ScreenCls)
                if hit:
                    S["holder"] = obj
                    S["field"] = f
                    wlog("screen field found: " + str(cls.getName()) + "." + str(f.getName()))
                    return True
            except:
                pass
        cls = cls.getSuperclass()
    return False
def find_screen():
    if S["field"] is None:
        found = scan_holder(mc)
        if not found:
            try:
                g = mc.gui
                if g is not None:
                    found = scan_holder(g)
            except:
                pass
        if not found:
            for f in mc.getClass().getDeclaredFields():
                try:
                    f.setAccessible(True)
                    v = f.get(mc)
                    if v is None:
                        continue
                    if "net.minecraft" in str(v.getClass().getName()):
                        if scan_holder(v):
                            found = True
                            break
                except:
                    pass
        if not found:
            return None
    return S["field"].get(S["holder"])
def esc(s):
    s = str(s)
    s = s.replace(chr(92), chr(92) + chr(92))
    s = s.replace(chr(34), chr(92) + chr(34))
    s = s.replace(chr(10), " ")
    s = s.replace(chr(13), " ")
    s = s.replace(chr(9), " ")
    return s
def jk(k):
    return chr(34) + k + chr(34) + ":"
def js(v):
    return chr(34) + esc(v) + chr(34)
def tf(v):
    if v:
        return "true"
    return "false"
def read_cmds():
    try:
        f = File(CMD_PATH)
        if not f.exists():
            return
        lines = Files.readAllLines(f.toPath())
    except:
        return
    offs = {}
    hud = {}
    for line in lines:
        try:
            parts = str(line).split(chr(9))
            if len(parts) >= 4:
                dx = int(float(parts[2]))
                dy = int(float(parts[3]))
                if parts[0] == "W":
                    offs[parts[1]] = [dx, dy]
                elif parts[0] == "H":
                    hud[parts[1]] = [dx, dy]
        except:
            pass
    S["offs"] = offs
    S["hud"] = hud
def add_widget(w, depth, top, counts, out):
    cls = "?"
    try:
        cls = str(w.getClass().getSimpleName())
    except:
        pass
    x = 0
    y = 0
    wd = 0
    ht = 0
    try:
        x = int(str(w.getX()))
        y = int(str(w.getY()))
        wd = int(str(w.getWidth()))
        ht = int(str(w.getHeight()))
    except:
        pass
    text = ""
    tk = ""
    try:
        msg = w.getMessage()
        text = str(msg.getString())
        try:
            tk = str(msg.getContents().getKey())
        except:
            tk = ""
    except:
        pass
    act = True
    vis = True
    try:
        act = str(w.active).lower() == "true"
        vis = str(w.visible).lower() == "true"
    except:
        pass
    base = cls + "|" + text
    if tk != "":
        base = cls + "|" + tk
    n = 0
    if base in counts:
        n = counts[base]
    counts[base] = n + 1
    key = base + "#" + str(n)
    hid = 0
    try:
        hid = int(str(System.identityHashCode(w)))
    except:
        pass
    movable = False
    try:
        movable = top and isinstance(w, AbstractWidget)
    except:
        movable = False
    dx = 0
    dy = 0
    if movable:
        if hid not in S["orig"]:
            S["orig"][hid] = [x, y]
        o = S["orig"][hid]
        x = o[0]
        y = o[1]
        if key in S["offs"]:
            dx = S["offs"][key][0]
            dy = S["offs"][key][1]
        was = False
        if hid in S["moved"]:
            was = S["moved"][hid]
        if dx != 0 or dy != 0 or was:
            try:
                w.setX(x + dx)
                w.setY(y + dy)
                S["moved"][hid] = dx != 0 or dy != 0
            except:
                if S["errs"] < 3:
                    S["errs"] = S["errs"] + 1
                    wlog("setX/setY RAISED on " + cls)
    item = "{" + jk("id") + str(hid) + "," + jk("key") + js(key) + "," + jk("cls") + js(cls) + "," + jk("text") + js(text) + "," + jk("tk") + js(tk)
    item = item + "," + jk("x") + str(x) + "," + jk("y") + str(y) + "," + jk("w") + str(wd) + "," + jk("h") + str(ht)
    item = item + "," + jk("active") + tf(act) + "," + jk("vis") + tf(vis) + "," + jk("movable") + tf(movable)
    item = item + "," + jk("depth") + str(depth) + "," + jk("dx") + str(dx) + "," + jk("dy") + str(dy) + "}"
    out.append(item)
    if depth < 1:
        try:
            kids = w.children()
            c = 0
            for k in kids:
                add_widget(k, depth + 1, False, counts, out)
                c = c + 1
                if c >= 60:
                    break
        except:
            pass
def gui_num(name):
    try:
        win = mc.getWindow()
        if name == "gw":
            return str(win.getGuiScaledWidth())
        if name == "gh":
            return str(win.getGuiScaledHeight())
        if name == "scale":
            return str(win.getGuiScale())
        if name == "ww":
            return str(win.getWidth())
        if name == "wh":
            return str(win.getHeight())
    except:
        pass
    return "0"
def poll():
    if not alive() and not S["restoring"]:
        return
    S["n"] = S["n"] + 1
    if S["n"] % 3 == 0 and not S["restoring"]:
        read_cmds()
    scr = None
    try:
        scr = find_screen()
    except:
        pass
    name = ""
    title = ""
    out = []
    if scr is not None:
        name = str(scr.getClass().getName())
        if name != S["last"]:
            S["last"] = name
            S["orig"] = {}
            S["moved"] = {}
            wlog("screen: " + name)
        try:
            title = str(scr.getTitle().getString())
        except:
            pass
        counts = {}
        try:
            for child in scr.children():
                add_widget(child, 0, True, counts, out)
        except:
            if S["errs"] < 6:
                S["errs"] = S["errs"] + 1
                wlog("children walk RAISED")
    elif S["last"] != "":
        S["last"] = ""
        S["orig"] = {}
        S["moved"] = {}
    huds = []
    i = 0
    while i < len(S["regd"]):
        nm = S["regd"][i]
        hx = 0
        hy = 0
        if nm in S["hud"]:
            hx = S["hud"][nm][0]
            hy = S["hud"][nm][1]
        huds.append("{" + jk("name") + js(nm) + "," + jk("dx") + str(hx) + "," + jk("dy") + str(hy) + "}")
        i = i + 1
    text = "{" + jk("t") + str(S["n"]) + "," + jk("screen") + js(name) + "," + jk("title") + js(title)
    text = text + "," + jk("gw") + gui_num("gw") + "," + jk("gh") + gui_num("gh") + "," + jk("scale") + gui_num("scale")
    text = text + "," + jk("ww") + gui_num("ww") + "," + jk("wh") + gui_num("wh")
    text = text + "," + jk("widgets") + "[" + ",".join(out) + "]," + jk("hud") + "[" + ",".join(huds) + "]}"
    try:
        w = FileWriter(STATE_PATH, False)
        w.write(text)
        w.close()
    except:
        if S["errs"] < 6:
            S["errs"] = S["errs"] + 1
            wlog("writing state file FAILED")
HudElementRegistry = JavaClass("net.fabricmc.fabric.api.client.rendering.v1.hud.HudElementRegistry")
VanillaHudElements = JavaClass("net.fabricmc.fabric.api.client.rendering.v1.hud.VanillaHudElements")
HudElement = JavaClass("net.fabricmc.fabric.api.client.rendering.v1.hud.HudElement")
def get_el(name):
    if name == "HOTBAR":
        return VanillaHudElements.HOTBAR
    if name == "HELD_ITEM_TOOLTIP":
        return VanillaHudElements.HELD_ITEM_TOOLTIP
    if name == "HEALTH_BAR":
        return VanillaHudElements.HEALTH_BAR
    if name == "ARMOR_BAR":
        return VanillaHudElements.ARMOR_BAR
    if name == "FOOD_BAR":
        return VanillaHudElements.FOOD_BAR
    if name == "AIR_BAR":
        return VanillaHudElements.AIR_BAR
    if name == "MOUNT_HEALTH":
        return VanillaHudElements.MOUNT_HEALTH
    if name == "INFO_BAR":
        return VanillaHudElements.INFO_BAR
    if name == "EXPERIENCE_LEVEL":
        return VanillaHudElements.EXPERIENCE_LEVEL
    if name == "CROSSHAIR":
        return VanillaHudElements.CROSSHAIR
    if name == "SCOREBOARD":
        return VanillaHudElements.SCOREBOARD
    if name == "STATUS_EFFECTS":
        return VanillaHudElements.STATUS_EFFECTS
    if name == "BOSS_BAR":
        return VanillaHudElements.BOSS_BAR
    return None
def make_id(path):
    try:
        IdCls = JavaClass("net.minecraft.resources.Identifier")
        return IdCls.fromNamespaceAndPath("uimirror", path)
    except:
        pass
    IdCls2 = JavaClass("net.minecraft.resources.ResourceLocation")
    return IdCls2.fromNamespaceAndPath("uimirror", path)
def make_push(name):
    def push(graphics, tracker):
        if not alive():
            return
        if name not in S["hud"]:
            return
        off = S["hud"][name]
        if off[0] == 0 and off[1] == 0:
            return
        try:
            pose = graphics.pose()
            style = ""
            try:
                pose.pushMatrix()
                style = "matrix"
            except:
                pass
            if style == "":
                pose.pushPose()
                style = "pose"
            S["style"] = style
            S["pushed"][name] = True
            fx = off[0] * 1.0
            fy = off[1] * 1.0
            if style == "matrix":
                pose.translate(fx, fy)
            else:
                pose.translate(fx, fy, 0.0)
        except:
            if S["errs"] < 6:
                S["errs"] = S["errs"] + 1
                wlog("hud push RAISED for " + name)
    return push
def make_pop(name):
    def pop(graphics, tracker):
        if name not in S["pushed"]:
            return
        if not S["pushed"][name]:
            return
        S["pushed"][name] = False
        try:
            pose = graphics.pose()
            if S["style"] == "matrix":
                pose.popMatrix()
            else:
                pose.popPose()
        except:
            if S["errs"] < 6:
                S["errs"] = S["errs"] + 1
                wlog("hud pop RAISED for " + name)
    return pop
def reg(name):
    try:
        el = get_el(name)
    except:
        wlog("HUD element unavailable: " + name)
        return
    if el is None:
        return
    try:
        id_before = make_id("push_" + name.lower() + "_" + str(MY_GEN))
        id_after = make_id("pop_" + name.lower() + "_" + str(MY_GEN))
        HudElementRegistry.attachElementBefore(el, id_before, HudElement(ManagedCallback(make_push(name))))
        HudElementRegistry.attachElementAfter(el, id_after, HudElement(ManagedCallback(make_pop(name))))
        S["regd"].append(name)
        wlog("HUD registered: " + name)
    except:
        wlog("HUD registering FAILED: " + name)
def hb_dead():
    cur = System.getProperty("uimirror.hb")
    if cur is None:
        return False
    if str(cur) == S["hb"]:
        S["hb_same"] = S["hb_same"] + 1
    else:
        S["hb"] = str(cur)
        S["hb_same"] = 0
    return S["hb_same"] >= 6
def loop():
    wlog("loop started")
    S["running"] = True
    fails = 0
    ticks = 0
    while alive():
        try:
            Thread.sleep(100)
            ticks = ticks + 1
            if ticks % 10 == 0 and hb_dead():
                wlog("python job heartbeat lost, stopping")
                System.setProperty("uimirror.gen", "stopped")
                break
            mc.execute(ManagedCallback(poll))
            fails = 0
        except:
            fails = fails + 1
            if fails <= 5:
                wlog("loop iteration RAISED (" + str(fails) + ")")
            if fails > 300:
                break
            try:
                Thread.sleep(200)
            except:
                pass
    try:
        S["restoring"] = True
        S["offs"] = {}
        S["hud"] = {}
        mc.execute(ManagedCallback(poll))
        Thread.sleep(300)
    except:
        pass
    S["running"] = False
    wlog("loop ended, positions restored")
def start_loop():
    try:
        Thread(ManagedCallback(loop)).start()
        wlog("thread started")
    except:
        wlog("thread FAILED to start")
def on_world(event):
    if not alive():
        return
    if not S["running"]:
        wlog("loop was not running, restarting it")
        start_loop()
add_event_listener("world", on_world)
wlog("=== script started, base=" + BASE)
i = 0
while i < len(NAMES):
    reg(NAMES[i])
    i = i + 1
start_loop()
"""

_UIMIRROR_HB_FMT = 'JavaClass("java.lang.System").setProperty("uimirror.hb", "%d")'
_UIMIRROR_STOP_SCRIPT = 'JavaClass("java.lang.System").setProperty("uimirror.gen", "stopped")'
_UIMIRROR_LOCK = threading.Lock()
_UIMIRROR = {
    "active": False,
    "beat": 0,
    "next_hb": 0.0,
    "next_push": 0.0,
    "last_t": None,
    "offsets": {"widgets": {}, "hud": {}},
}


def _uimirror_clean_offsets(data) -> dict:
    out = {"widgets": {}, "hud": {}}
    if not isinstance(data, dict):
        return out
    for section in ("widgets", "hud"):
        for k, v in (data.get(section) or {}).items():
            try:
                out[section][str(k)] = [int(v[0]), int(v[1])]
            except (TypeError, ValueError, IndexError):
                pass
    return out


def _uimirror_load_offsets() -> None:
    if UIMIRROR_OFFSETS_FILE.is_file():
        try:
            loaded = json.loads(UIMIRROR_OFFSETS_FILE.read_text(encoding="utf-8"))
            with _UIMIRROR_LOCK:
                _UIMIRROR["offsets"] = _uimirror_clean_offsets(loaded)
        except (OSError, ValueError):
            pass


def _uimirror_write_cmd() -> None:
    with _UIMIRROR_LOCK:
        offsets = {
            "widgets": dict(_UIMIRROR["offsets"]["widgets"]),
            "hud": dict(_UIMIRROR["offsets"]["hud"]),
        }
    lines = []
    for key, off in offsets.get("widgets", {}).items():
        lines.append("W\t%s\t%d\t%d" % (key.replace("\t", " ").replace("\n", " "), off[0], off[1]))
    for name, off in offsets.get("hud", {}).items():
        lines.append("H\t%s\t%d\t%d" % (name.replace("\t", " ").replace("\n", " "), off[0], off[1]))
    tmp = UIMIRROR_CMD_FILE.with_suffix(".txt.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))
    os.replace(tmp, UIMIRROR_CMD_FILE)
    _write_json_atomic(UIMIRROR_OFFSETS_FILE, offsets)


def _uimirror_read_state() -> dict | None:
    for _ in range(3):
        try:
            raw = UIMIRROR_STATE_FILE.read_bytes()
            data = json.loads(raw.decode("utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            continue
    return None


def _uimirror_start() -> dict:
    """只能在 Watchdog 主迴圈呼叫。"""
    posix = ROOT.as_posix()
    if '"' in posix or "\\" in posix:
        return {"ok": False, "message": "資料夾路徑含有不支援的字元"}
    _uimirror_load_offsets()
    _uimirror_write_cmd()
    if not _UIMIRROR["active"]:
        try:
            _UIMIRROR["beat"] += 1
            eps(_UIMIRROR_HB_FMT % _UIMIRROR["beat"])
            code = _UIMIRROR_PYJINN.replace("__BASE__", posix + "/").replace(
                "__ENTRIES__", "\n".join(f'NAMES.append("{n}")' for n in _UIMIRROR_HUD_ELEMENTS)
            )
            eps(code)
            _UIMIRROR["active"] = True
            _UIMIRROR["next_hb"] = time.monotonic() + 1.0
            _UIMIRROR["next_push"] = 0.0
            _UIMIRROR["last_t"] = None
            echo("§a[UI Mirror] 已透過遠端串流啟動")
        except Exception as exc:
            return {"ok": False, "message": f"UI Mirror 啟動失敗：{type(exc).__name__}: {exc}"}
    with _UIMIRROR_LOCK:
        offsets = _UIMIRROR["offsets"]
    return {"ok": True, "active": True, "offsets": offsets}


def _uimirror_stop() -> None:
    """只能在 Watchdog 主迴圈呼叫。"""
    if _UIMIRROR["active"]:
        _UIMIRROR["active"] = False
        _UIMIRROR["last_t"] = None
        try:
            eps(_UIMIRROR_STOP_SCRIPT)
            echo("§e[UI Mirror] 已停止並還原位置")
        except Exception:
            pass


def _uimirror_tick() -> None:
    """每圈 Watchdog 主迴圈呼叫一次：維持心跳並透過 WebRTC DataChannel 推送 UI 狀態。"""
    if not _UIMIRROR["active"]:
        return
    now = time.monotonic()
    if now >= _UIMIRROR["next_hb"]:
        _UIMIRROR["next_hb"] = now + 1.0
        _UIMIRROR["beat"] += 1
        try:
            eps(_UIMIRROR_HB_FMT % _UIMIRROR["beat"])
        except Exception:
            pass
    if _STREAM.get("channel") is not None and now >= _UIMIRROR["next_push"]:
        _UIMIRROR["next_push"] = now + 0.15
        state = _uimirror_read_state()
        if state is not None and state.get("t") != _UIMIRROR["last_t"]:
            _UIMIRROR["last_t"] = state.get("t")
            with _UIMIRROR_LOCK:
                offsets = _UIMIRROR["offsets"]
            _stream_send({"t": "ui_state", "active": True, "state": state, "offsets": offsets})


def _uimirror_handle_message(event: dict) -> None:
    """在 Watchdog 主迴圈處理來自網頁 DataChannel 的 ui_* 訊息。"""
    kind = event.get("t")
    if kind == "ui_start":
        res = _uimirror_start()
        _stream_send({"t": "ui_status", **res})
        state = _uimirror_read_state()
        if state is not None:
            _stream_send({"t": "ui_state", "active": _UIMIRROR["active"], "state": state, "offsets": res.get("offsets")})
    elif kind == "ui_stop":
        _uimirror_stop()
        _stream_send({"t": "ui_status", "ok": True, "active": False})
    elif kind == "ui_offsets":
        cleaned = _uimirror_clean_offsets(event.get("offsets"))
        with _UIMIRROR_LOCK:
            _UIMIRROR["offsets"] = cleaned
        _uimirror_write_cmd()
    elif kind == "ui_get":
        with _UIMIRROR_LOCK:
            offsets = _UIMIRROR["offsets"]
        state = _uimirror_read_state()
        _stream_send({"t": "ui_status", "ok": True, "active": _UIMIRROR["active"], "offsets": offsets})
        if state is not None:
            _stream_send({"t": "ui_state", "active": _UIMIRROR["active"], "state": state, "offsets": offsets})


# ===== 影格探測（研究「直接在遊戲程序內讀取畫面」可不可行、能多快）=====
# Discord 的 /frame_probe 會在遊戲內用 Screenshot.takeScreenshot 連續讀取幾秒，回報：
# 找不到主畫面緩衝區的方法名稱、NativeImage 有哪些批次讀取像素的方法、實際 fps 與延遲、降低解析度的效果。
_FRAME_PROBE_SCRIPT = r"""
Minecraft = JavaClass("net.minecraft.client.Minecraft")
Screenshot = JavaClass("net.minecraft.client.Screenshot")
System = JavaClass("java.lang.System")
mc = Minecraft.getInstance()
MY_GEN = str(System.nanoTime())
System.setProperty("farmbot.probe.gen", MY_GEN)

lines = ""
started = False
finished = False
ticks = 0
rt = None
phase = 0
inflight = 0
req_ns = 0
stats = {}
first_done = {}

def L(s):
    global lines
    lines = lines + str(s) + "\n"
    System.setProperty("farmbot.probe.lines", lines)

def status(s):
    System.setProperty("farmbot.probe.status", str(s))

def cut(s, n):
    s = str(s).split("\n")[0]
    if len(s) > n:
        return s[:n]
    return s

found_rt = None

def scan_owner(label, obj):
    global found_rt
    if found_rt is not None:
        return
    try:
        methods = obj.getClass().getMethods()
        for meth in methods:
            if found_rt is None:
                if meth.getParameterCount() == 0 and str(meth.getReturnType().getSimpleName()) == "RenderTarget":
                    found_rt = meth.invoke(obj)
                    L("RenderTarget accessor: " + label + "." + str(meth.getName()) + "()")
    except Exception as e:
        L("scan " + label + " failed: " + cut(e, 100))

def find_rt():
    scan_owner("Minecraft", mc)
    if found_rt is None:
        try:
            gr = mc.gameRenderer
            scan_owner("GameRenderer", gr)
        except Exception as e:
            L("mc.gameRenderer not readable: " + cut(e, 100))
    return found_rt

def describe_image(img):
    L("image: " + str(img.getClass().getName()) + " " + str(img.getWidth()) + "x" + str(img.getHeight()))
    names = ""
    for m in img.getClass().getMethods():
        n = str(m.getName())
        if "ixel" in n or "yte" in n or "ointer" in n or "ormat" in n or n.startswith("write") or n.startswith("as"):
            names = names + n + "/" + str(m.getParameterCount()) + ":" + str(m.getReturnType().getSimpleName()) + " "
    L("NativeImage candidates: " + names)
    for name in ["getPixels", "getPixelsABGR", "getPixelsRGBA", "makePixelArray", "getPointer", "asByteArray"]:
        try:
            mm = img.getClass().getMethod(name)
            t0 = System.nanoTime()
            out = mm.invoke(img)
            dt = (System.nanoTime() - t0) / 1000000.0
            kind = "null"
            if out is not None:
                kind = str(out.getClass().getSimpleName())
            L("  " + name + ": ok type=" + kind + " time=" + str(dt) + "ms")
        except Exception as e:
            L("  " + name + ": n/a (" + cut(e, 60) + ")")

def on_img(img):
    global inflight
    try:
        lat = (System.nanoTime() - req_ns) / 1000000.0
        s = stats[phase]
        s["got"] = s["got"] + 1
        s["lat"] = s["lat"] + lat
        if phase not in first_done:
            first_done[phase] = True
            L("phase " + str(phase) + " first frame: " + str(img.getWidth()) + "x" + str(img.getHeight()))
            if phase == 1:
                describe_image(img)
    except Exception as e:
        L("callback error: " + cut(e, 120))
    try:
        img.close()
    except Exception as e:
        L("close failed: " + cut(e, 80))
    inflight = 0

def request():
    global inflight, req_ns
    stats[phase]["req"] = stats[phase]["req"] + 1
    inflight = 1
    req_ns = System.nanoTime()
    if phase == 1:
        Screenshot.takeScreenshot(rt, on_img)
    else:
        Screenshot.takeScreenshot(rt, 2, on_img)

def summary(p, label):
    s = stats[p]
    if s["req"] == 0:
        return label + ": not run"
    avg = 0.0
    if s["got"] > 0:
        avg = s["lat"] / s["got"]
    return label + ": requested=" + str(s["req"]) + " delivered=" + str(s["got"]) + " avg_latency=" + str(avg) + "ms"

def tick_body():
    global ticks, started, finished, rt, phase, inflight
    if finished:
        return
    if System.getProperty("farmbot.probe.gen") != MY_GEN:
        return
    if not started:
        if System.getProperty("farmbot.probe.req") is None:
            return
        System.clearProperty("farmbot.probe.req")
        started = True
        stats[1] = {"req": 0, "got": 0, "lat": 0.0}
        stats[2] = {"req": 0, "got": 0, "lat": 0.0}
        try:
            rt = find_rt()
        except Exception as e:
            L("find_rt error: " + cut(e, 150))
            rt = None
        if rt is None:
            L("FAILED: no RenderTarget found")
            finished = True
            System.setProperty("farmbot.probe.report", lines)
            return
    ticks += 1
    if ticks % 10 == 1:
        status("ticks=" + str(ticks) + " phase=" + str(phase) + " inflight=" + str(inflight))
    try:
        if ticks <= 80:
            phase = 1
        elif ticks <= 100:
            phase = 0
        elif ticks <= 180:
            phase = 2
        else:
            phase = 0
        if phase != 0 and inflight == 0:
            request()
        if ticks > 190:
            finished = True
            L(summary(1, "full-size  (60-80 ticks)"))
            L(summary(2, "downscale x2 (80 ticks)"))
            System.setProperty("farmbot.probe.report", lines)
    except Exception as e:
        L("tick error: " + cut(e, 150))
        finished = True
        System.setProperty("farmbot.probe.report", lines)

def on_tick(*args):
    global finished
    try:
        tick_body()
    except Exception as e:
        finished = True
        L("tick_body error: " + cut(e, 200))
        System.setProperty("farmbot.probe.report", lines)

status("script loaded, waiting for first tick")
add_event_listener("tick", on_tick)
"""

def _read_java_property(name: str):
    """讀 Java System property。腳本必須以「變數名稱」結尾才會回傳該值；
    若結尾是函式呼叫，eval_pyjinn_script 會回傳 Script 物件而不是值。"""
    value = eps(f'v = JavaClass("java.lang.System").getProperty("{name}")\nv')
    if value is None:
        return None
    text = str(value)
    if text.startswith("org.pyjinn.interpreter.Script@"):
        return None
    return text


WATCHDOG_BUILD = "2026-11-28-e"

_PROBE_REQUESTS: "queue.Queue[dict]" = queue.Queue()
_PROBE = {"box": None, "started": 0.0, "next_poll": 0.0, "stage": "idle", "last_call": 0.0, "polls": 0, "last_raw": "none"}


def request_frame_probe(timeout: float = 75.0) -> dict:
    """可從任何執行緒呼叫：交給 Watchdog 主迴圈執行，並等報告。"""
    box = {"event": threading.Event(), "result": None}
    _PROBE["stage"] = "queued"
    _PROBE_REQUESTS.put(box)
    if not box["event"].wait(timeout):
        last = _PROBE["last_call"]
        loop_age = "從未執行" if not last else f"{time.monotonic() - last:.1f} 秒前"
        return {"ok": False, "message": (
            f"探測逾時，Watchdog 沒有回應｜階段={_PROBE['stage']}｜主迴圈最近一次處理探測={loop_age}"
            f"｜輪詢次數={_PROBE['polls']}｜最後讀到={_PROBE['last_raw']}")}
    return box["result"] or {"ok": False, "message": "沒有結果"}


def _probe_finish(ok: bool, message: str) -> None:
    box = _PROBE["box"]
    _PROBE["box"] = None
    if box is not None:
        box["result"] = {"ok": ok, "message": message}
        box["event"].set()


def _process_frame_probe() -> None:
    """每圈主迴圈呼叫；探測進行中每秒才查一次結果，避免拖慢迴圈。"""
    now = time.monotonic()
    _PROBE["last_call"] = now
    if _PROBE["box"] is None:
        try:
            box = _PROBE_REQUESTS.get_nowait()
        except queue.Empty:
            return
        prop = 'JavaClass("java.lang.System")'
        _PROBE.update(stage="starting script", polls=0, last_raw="none")
        try:
            eps(_FRAME_PROBE_SCRIPT)
            _PROBE["stage"] = "script loaded, sending request"
            eps(f'{prop}.clearProperty("farmbot.probe.report")')
            eps(f'{prop}.setProperty("farmbot.probe.req", "1")')
            _PROBE["stage"] = "waiting for game ticks"
        except Exception as exc:
            _PROBE["stage"] = "start failed"
            box["result"] = {"ok": False, "message": f"探測腳本啟動失敗：{type(exc).__name__}: {exc}"}
            box["event"].set()
            return
        _PROBE.update(box=box, started=now, next_poll=now + 1.0)
        return
    if now < _PROBE["next_poll"]:
        return
    _PROBE["next_poll"] = now + 1.0
    _PROBE["polls"] += 1
    try:
        report = _read_java_property("farmbot.probe.report")
        _PROBE["last_raw"] = "empty" if not report else f"{len(str(report))} chars"
    except Exception as exc:
        _probe_finish(False, f"讀取報告失敗：{type(exc).__name__}: {exc}")
        return
    if report:
        _probe_finish(True, str(report))
    elif now - _PROBE["started"] > 60.0:
        try:
            st = _read_java_property("farmbot.probe.status")
            ln = _read_java_property("farmbot.probe.lines")
        except Exception as exc:
            st, ln = f"讀取失敗 {exc}", None
        _probe_finish(False, f"探測逾時：腳本最後狀態={st}｜已產生訊息={ln or '無'}")


def run_watchdog() -> bool:
    if not CONTROL_SECRET:
        echo("§cFarm watchdog 未啟動：.env 缺少 FARMBOT_CONTROL_SECRET")
        return False

    _restore_relaunch_state()
    start_embedded_discord_bot()
    _start_remote_bridge()
    started_wall = time.time()
    connected = True  # 由 Farm.py 啟動時，Minecraft 當下已連線至世界。
    next_check_at = time.monotonic() + RECONNECT_GRACE_SECONDS
    failed_checks = 0
    last_f8 = False
    last_health: dict | None = None
    health_job: dict | None = None      # 背景 health 檢查，避免 socket timeout 卡住 ban 偵測
    next_stop_check = 0.0
    echo("Farm watchdog 已啟動，將在跨服重連後檢查 Farm.py socket")
    watchdog_ban_tick(force_disconnect=True)  # 重啟 Watchdog 後恢復已保存的絕對截止時間

    with EventQueue() as events:
        events.register_world_listener()
        events.register_key_listener()   # Farm.py 沒回應時，F9 也要能關掉 watchdog + Discord
        while True:
            _t = time.monotonic()
            if _t >= next_stop_check:
                next_stop_check = _t + 0.25
                if stop_requested(started_wall):
                    shutdown_everything("F9")
                    return False
            _process_discord_restart_queue()
            _process_rejoin_requests()
            try:
                _process_frame_probe()
            except Exception as exc:
                echo(f"§c影格探測處理失敗：{type(exc).__name__}: {exc}")
            try:
                _process_stream_input()
            except Exception as exc:
                echo(f"§c遠端操控處理失敗：{type(exc).__name__}: {exc}")
            try:
                _uimirror_tick()
            except Exception as exc:
                echo(f"§cUI Mirror 處理失敗：{type(exc).__name__}: {exc}")
            _mc_stream_tick()
            if _FULL_RESTART_REQUEST.is_set():
                return _perform_full_restart()      # True → main() 會重新啟動 Watchdog 自己
            try:
                event = events.get(timeout=BAN_POLL_INTERVAL)
            except queue.Empty:
                event = None

            if (
                event is not None
                and event.type == EventType.KEY
                and event.action == 1
                and event.key == BAN_F10_KEY
            ):
                global _BAN_LOCAL_PAUSED
                _BAN_LOCAL_PAUSED = not _BAN_LOCAL_PAUSED
                if _BAN_LOCAL_PAUSED:
                    echo("§eF10：暫時暫停 Hypixel 攔截；倒數仍持續，重新按 F10 可恢復")
                else:
                    echo("§aF10：已恢復 Hypixel 攔截")
                    watchdog_ban_tick(force_disconnect=True)
                continue

            if (
                event is not None
                and event.type == EventType.KEY
                and event.action == 0
                and event.key == 298
            ):
                try:
                    STOP_FILE.write_text(str(time.time()), encoding="utf-8")
                except OSError:
                    pass
                shutdown_everything("F9")
                return False

            if event is not None and event.type == EventType.WORLD:
                connected = bool(event.connected)
                failed_checks = 0
                health_job = None
                if connected:
                    watchdog_ban_tick(force_disconnect=True)
                    next_check_at = time.monotonic() + RECONNECT_GRACE_SECONDS
                    echo("Farm watchdog 偵測到世界連線，等待載入後檢查 Farm.py")
                else:
                    echo("Farm watchdog 偵測到離開世界，等待重新連線")
                continue

            watchdog_ban_tick()
            _RUNTIME["f8"] = bool(last_f8)
            try:
                _REJOIN.tick(last_f8)
            except Exception as exc:
                echo(f"§c自動重連檢查失敗：{type(exc).__name__}: {exc}")
            now = time.monotonic()

            if health_job is None:
                if not connected or now < next_check_at:
                    continue
                next_check_at = now + POLL_SECONDS
                job = {"done": False, "result": None}

                def _health_worker(box=job) -> None:
                    try:
                        box["result"] = request_health()
                    finally:
                        box["done"] = True

                threading.Thread(target=_health_worker, name="FarmBot-Health", daemon=True).start()
                health_job = job
                continue

            if not health_job["done"]:
                continue
            health = health_job["result"]
            health_job = None
            if health is not None:
                last_health = health
                if "f8" in health:
                    last_f8 = bool(health["f8"])
                if health.get("ok"):
                    failed_checks = 0
                    continue
            else:
                try:
                    saved_state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                    if "f8" in saved_state:
                        last_f8 = bool(saved_state["f8"])
                    if saved_state.get("run_started_at"):
                        last_health = {
                            "run_started_at": saved_state.get("run_started_at"),
                            "run_deadline_at": saved_state.get("run_deadline_at"),
                            "auto_restart_at": saved_state.get("auto_restart_at"),
                            "direction": saved_state.get("direction", True),
                        }
                except (OSError, ValueError, TypeError):
                    pass

            failed_checks += 1
            if failed_checks < FAILED_CHECKS_BEFORE_RESTART:
                continue

            if not last_f8:
                echo("Farm.py socket 未回應，但離線前 F8 為關；不自動啟動農田")
                failed_checks = 0
                next_check_at = now + 15.0
                continue

            try:
                write_restart_marker(last_health, resume_f8=True)
                echo("§eFarm.py socket 連續無回應，重新啟動 Farm.py 並恢復 F8")
                execute(minescript_script_command("Farm"))
                failed_checks = 0
                next_check_at = time.monotonic() + RECONNECT_GRACE_SECONDS
            except Exception as exc:
                echo(f"§cFarm watchdog 重啟 Farm.py 失敗：{type(exc).__name__}: {exc}")
                next_check_at = time.monotonic() + 10.0


def stop_requested(since_wall: float) -> bool:
    """F9 會寫入 Farm_watchdog.stop（內容為時間戳）；只認本次啟動之後寫入的。"""
    try:
        stamp = float(STOP_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    return stamp >= since_wall - 1.0


def shutdown_everything(reason: str) -> None:
    """F9：關閉 watchdog 並一併關閉 Discord bot。"""
    echo(f"§c{reason}：Farm watchdog 與 Discord bot 即將關閉")
    _uimirror_stop()
    stop_embedded_discord_bot()


def main() -> None:
    runtime_key = "_farmbot_survival_watchdog_running"
    if getattr(builtins, runtime_key, False):
        return
    setattr(builtins, runtime_key, True)
    lock = acquire_single_instance_lock()
    if lock is None and RELAUNCH_FILE.exists():
        # /update 自我重啟：舊 Watchdog 可能還沒完全放掉鎖，最多等 10 秒
        for _ in range(40):
            time.sleep(0.25)
            lock = acquire_single_instance_lock()
            if lock is not None:
                break
    if lock is None:
        setattr(builtins, runtime_key, False)
        return
    relaunch = False
    try:
        relaunch = bool(run_watchdog())
    finally:
        lock.close()
        setattr(builtins, runtime_key, False)
    if relaunch:
        try:
            execute(minescript_script_command(Path(__file__).stem))
        except Exception as exc:
            echo(f"§cWatchdog 自我重啟失敗，請手動執行：{type(exc).__name__}: {exc}")



# ===== Discord bridge copied from original discord_control.py =====
"""Discord bridge for FarmBot. Run with the same Python installation as Minescript."""

import asyncio
import json
import os
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks


ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
TARGET_CHANNEL_ID = 1554414633627160656   # 可在 .env 用 DISCORD_CHANNEL_ID 覆蓋（更新腳本時不會被蓋掉）


def load_env_file() -> None:
    if not ENV_FILE.exists():
        return
    for raw_line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


load_env_file()
try:
    TARGET_CHANNEL_ID = int(os.environ.get("DISCORD_CHANNEL_ID", "") or TARGET_CHANNEL_ID)
except ValueError:
    pass
BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
CONTROL_SECRET = os.environ.get("FARMBOT_CONTROL_SECRET", "").strip()
ALLOWED_USER_IDS = {
    int(value.strip())
    for value in os.environ.get("DISCORD_ALLOWED_USER_IDS", "").split(",")
    if value.strip().isdigit()
}


def _control_diagnostic() -> str:
    """連不上 Farm.py 時，附上 Farm.py 寫下的控制服務狀態，方便不在電腦旁也能判斷原因。"""
    try:
        path = ROOT / "Farm_control_status.json"
        if not path.is_file():
            return "｜診斷：找不到 Farm_control_status.json（Farm.py 可能還不是新版、沒走到啟動控制服務，或檔案寫到別的資料夾）"
        info = json.loads(path.read_text(encoding="utf-8"))
        age = max(0, int(time.time() - float(info.get("time", 0))))
        parts = [f"狀態={info.get('state')}", f"{age} 秒前更新", f"port={info.get('port')}",
                 f".env={'有' if info.get('env_exists') else '無'}",
                 f"secret={'有' if info.get('secret_present') else '無'}"]
        if info.get("error"):
            parts.append(f"錯誤={info['error']}")
        parts.append(f"Farm目錄={info.get('dir')}")
        if info.get("cwd") and info.get("cwd") != info.get("dir"):
            parts.append(f"cwd={info.get('cwd')}")
        return "｜診斷：" + "，".join(parts)
    except Exception as exc:
        return f"｜診斷讀取失敗：{type(exc).__name__}"


def request_farm(action: str, timeout: float = 8.0, **parameters) -> dict:
    no_queue = bool(parameters.pop("_no_queue", False))   # Watchdog 執行緒自己呼叫時不能再排隊等自己
    if not CONTROL_SECRET:
        return {"ok": False, "error": "FARMBOT_CONTROL_SECRET is not configured"}

    payload = json.dumps(
        {"action": action, "secret": CONTROL_SECRET, **parameters},
        ensure_ascii=False,
    ).encode("utf-8") + b"\n"
    try:
        with socket.create_connection((CONTROL_HOST, CONTROL_PORT), timeout=timeout) as conn:
            conn.settimeout(timeout)
            conn.sendall(payload)
            chunks = bytearray()
            while len(chunks) < 65536:
                part = conn.recv(4096)
                if not part:
                    break
                chunks.extend(part)
                if b"\n" in part:
                    break
        line = bytes(chunks).split(b"\n", 1)[0]
        return json.loads(line.decode("utf-8")) if line else {"ok": False, "error": "empty response"}
    except Exception as exc:
        if action == "restart" and not no_queue:
            return _queue_restart_from_discord()
        return {"ok": False, "error": f"Farm.py is not responding: {type(exc).__name__}: {exc}{_control_diagnostic()}"}


intents = discord.Intents.none()
bot = commands.Bot(command_prefix=commands.when_mentioned, intents=intents)
last_delivery_failed = False


async def is_authorized(interaction: discord.Interaction) -> bool:
    # 硬編碼管理員（BAN_ADMIN_IDS）：不看 .env 白名單、不限頻道，所有指令與面板按鈕都能用
    if interaction.user.id in BAN_ADMIN_IDS:
        return True
    if interaction.channel_id != TARGET_CHANNEL_ID:
        await interaction.response.send_message("這個指令只能在指定的 FarmBot 控制房間使用。", ephemeral=True)
        return False
    if not ALLOWED_USER_IDS or interaction.user.id not in ALLOWED_USER_IDS:
        await interaction.response.send_message(
            "此帳號尚未列入 `DISCORD_ALLOWED_USER_IDS` 白名單，操作已拒絕。",
            ephemeral=True,
        )
        return False
    return True


@bot.tree.command(name="hypixel_ban_stop", description="遠端停止 Hypixel 斷線倒數")
async def hypixel_ban_stop(interaction: discord.Interaction) -> None:
    if interaction.user.id not in BAN_ADMIN_IDS:
        await interaction.response.send_message("你沒有使用此指令的權限。", ephemeral=True)
        return

    clear_ban_deadline()
    global _BAN_LOCAL_PAUSED
    _BAN_LOCAL_PAUSED = False
    await interaction.response.send_message(
        "已遠端停止 Hypixel 倒數攔截，並清除保存的截止時間。"
    )


@bot.tree.command(name="hypixel_ban", description="設定 Hypixel 斷線倒數")
@app_commands.rename(duration="time")
@app_commands.describe(duration="倒數時間，例如 1145d 15h 或 29d 17h 34m 51s")
async def hypixel_ban(interaction: discord.Interaction, duration: str) -> None:
    if interaction.user.id not in BAN_ADMIN_IDS:
        await interaction.response.send_message("你沒有使用此指令的權限。", ephemeral=True)
        return

    try:
        seconds = parse_ban_duration(duration)
    except ValueError as exc:
        await interaction.response.send_message(str(exc), ephemeral=True)
        return

    deadline = save_ban_deadline(duration, seconds, interaction.user.id)
    await interaction.response.send_message(
        f"Hypixel 倒數已設定：`{format_ban_duration(seconds)}`\n"
        f"截止時間：`<t:{int(deadline)}:F>`\n"
        "Watchdog 會獨立維護倒數；F10 可解除攔截。",
        ephemeral=True,
    )


def _discord_log(message: str) -> None:
    print(message)
    try:
        with (ROOT / "Farm_watchdog_discord.log").open("a", encoding="utf-8") as stream:
            stream.write(f"{datetime.now().isoformat(timespec='seconds')} {message}\n")
    except OSError:
        pass


@bot.event
async def on_ready() -> None:
    try:
        channel = bot.get_channel(TARGET_CHANNEL_ID)
        if channel is None:
            channel = await bot.fetch_channel(TARGET_CHANNEL_ID)
        guild = getattr(channel, "guild", None)
        if guild is not None:
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
        else:
            synced = await bot.tree.sync()
        _discord_log(f"指令同步成功：{', '.join(c.name for c in synced)}")
    except Exception as exc:
        _discord_log(f"指令同步失敗：{type(exc).__name__}: {exc}")
    if not getattr(bot, "_panel_view_registered", False):
        bot.add_view(PanelView())     # 讓重啟後舊面板的按鈕仍可使用
        bot._panel_view_registered = True
    if not periodic_report.is_running():
        periodic_report.start()
    if not _report_guard.is_running():
        _report_guard.start()
    if _RELAUNCH_INFO.get("update_files") and not getattr(bot, "_update_notice_sent", False):
        bot._update_notice_sent = True
        try:
            channel = bot.get_channel(TARGET_CHANNEL_ID) or await bot.fetch_channel(TARGET_CHANNEL_ID)
            names = ", ".join(_RELAUNCH_INFO["update_files"])
            await channel.send(f"更新完成，Farm.py 與 Watchdog 已重啟並延續先前狀態。\n更新檔案：`{names}`")
        except Exception as exc:
            _discord_log(f"重啟通知發送失敗：{type(exc).__name__}: {exc}")
    print(f"FarmBot Discord bridge ready as {bot.user}")


@bot.tree.command(name="farm_toggle", description="遠端切換 Farm.py 的 F8 開關")
async def farm_toggle(interaction: discord.Interaction) -> None:
    if not await is_authorized(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    result = await asyncio.to_thread(request_farm, "toggle")
    await interaction.followup.send(
        result.get("message", result.get("error", "操作失敗")),
        ephemeral=True,
    )


@bot.tree.command(name="farm_restart", description="遠端重新啟動 Farm.py")
async def farm_restart(interaction: discord.Interaction) -> None:
    if not await is_authorized(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    result = await asyncio.to_thread(request_farm, "restart")
    await interaction.followup.send(
        result.get("message", result.get("error", "操作失敗")),
        ephemeral=True,
    )


def _run_remote_update() -> dict:
    """在背景執行緒跑 update.py 的 perform_update()（每次重新載入，才會用到剛更新的 update.py）。"""
    import importlib.util

    if not _UPDATE_LOCK.acquire(blocking=False):
        return {"ok": False, "updated": False, "files": [], "messages": ["已經有一個更新正在進行中，請稍後再試。"]}
    try:
        path = ROOT / "update.py"
        if not path.is_file():
            return {"ok": False, "updated": False, "files": [], "messages": ["找不到 update.py，無法更新。"]}
        spec = importlib.util.spec_from_file_location("farmbot_update", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.perform_update()
    except Exception as exc:
        return {"ok": False, "updated": False, "files": [],
                "messages": [f"執行 update.py 失敗：{type(exc).__name__}: {exc}"]}
    finally:
        _UPDATE_LOCK.release()


# ===== 遠端橋接（Firebase）：網頁/手機控制這台電腦；缺 .env 設定就完全不啟動 =====
_REMOTE = None


def _remote_status(_args: dict) -> dict:
    result = request_farm("status", timeout=8.0)
    return {"ok": bool(result.get("ok")), "message": result.get("message") or result.get("error") or ""}


def _remote_toggle(_args: dict) -> dict:
    result = request_farm("toggle", timeout=10.0)
    return {"ok": bool(result.get("ok")), "message": result.get("message") or result.get("error") or ""}


def _remote_add_time(args: dict) -> dict:
    try:
        minutes = int(args.get("minutes", 0))
    except (TypeError, ValueError):
        minutes = 0
    if not 1 <= minutes <= 1440:
        return {"ok": False, "message": "加時分鐘數需介於 1 到 1440"}
    result = request_farm("add_time", timeout=8.0, minutes=minutes)
    return {"ok": bool(result.get("ok")), "message": result.get("message") or result.get("error") or ""}


def _remote_restart(_args: dict) -> dict:
    result = _queue_restart_from_discord()      # 交給 Watchdog 主執行緒處理（跨執行緒安全）
    return {"ok": bool(result.get("ok")), "message": result.get("message") or result.get("error") or ""}


def _remote_rejoin(args: dict) -> dict:
    address = args.get("address") if isinstance(args.get("address"), str) else None
    return request_rejoin(address)


def _remote_update(_args: dict) -> dict:
    result = _run_remote_update()
    files = list(result.get("files") or [])
    need_restart = bool(result.get("ok") and set(files) - {"update.py"})
    text = "；".join(result.get("messages") or [])
    if need_restart:
        text += "；即將重啟 Farm 與 Watchdog（狀態會延續）"
        _FULL_RESTART_FILES[:] = files
        # 晚幾秒再觸發，讓這則結果先送回網頁
        threading.Timer(3.0, _FULL_RESTART_REQUEST.set).start()
    return {"ok": bool(result.get("ok")), "message": text[:900]}


def _remote_screenshot(_args: dict) -> dict:
    result = request_farm("screenshot", timeout=15.0)
    if not result.get("ok"):
        return {"ok": False, "message": result.get("error") or result.get("message") or "截圖失敗"}
    return {"ok": True, "screenshot": result.get("screenshot"), "scoreboard": result.get("scoreboard")}


def _remote_health() -> dict:
    health = request_health(timeout=1.0) or {}
    info = {k: v for k, v in health.items() if "secret" not in str(k).lower()}
    info["farm_alive"] = bool(health.get("ok"))
    info["ban_deadline_at"] = _BAN_DEADLINE_AT
    info["ban_paused"] = bool(_BAN_LOCAL_PAUSED)
    return info


def _start_remote_bridge() -> None:
    global _REMOTE
    try:
        module_path = ROOT / "Farm_remote.py"
        if not module_path.is_file():
            return
        import importlib.util
        spec = importlib.util.spec_from_file_location("farmbot_remote", module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        handlers = {
            "status": _remote_status, "toggle": _remote_toggle, "add_time": _remote_add_time,
            "restart": _remote_restart, "update": _remote_update, "screenshot": _remote_screenshot,
            "rejoin": _remote_rejoin, "stream_offer": _remote_stream_offer, "stream_close": _remote_stream_close,
        }
        remote = module.FirebaseRemote(read_env(), handlers, log=echo, health_fn=_remote_health)
        if remote.start():
            _REMOTE = remote
    except Exception as exc:
        echo(f"§e遠端橋接未啟動：{type(exc).__name__}: {exc}")


def _stop_remote_bridge() -> None:
    global _REMOTE
    remote, _REMOTE = _REMOTE, None
    if remote is not None:
        try:
            remote.stop()
        except Exception:
            pass


@bot.tree.command(name="update", description="從 GitHub 直接套用更新，並自動重啟 Farm 與 Watchdog（延續目前狀態）")
async def update_command(interaction: discord.Interaction) -> None:
    if not await is_authorized(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    result = await asyncio.to_thread(_run_remote_update)
    text = "\n".join(result.get("messages") or ["（沒有訊息）"])
    files = list(result.get("files") or [])
    # 只有 update.py 自己變動時不必重啟（下次執行 /update 就會用新版）
    need_restart = bool(result.get("ok") and set(files) - {"update.py"})
    if need_restart:
        text += "\n\n即將重啟 Farm.py 與 Watchdog，狀態（F8 / 農田剩餘時間 / Hypixel 倒數）會延續；完成後會在頻道通知。"
    if len(text) > 1800:
        text = text[:1797] + "..."
    await interaction.followup.send(text, ephemeral=True)
    if need_restart:
        _FULL_RESTART_FILES[:] = files
        _FULL_RESTART_REQUEST.set()     # 交給 Watchdog 主執行緒執行（execute 只能在那裡呼叫）


@bot.tree.command(name="rejoin", description="讓停在主畫面／斷線畫面的 Minecraft 重新加入伺服器")
@app_commands.describe(address="伺服器位址；留空 = 上次連的伺服器（沒記錄過就用 mc.hypixel.net）")
async def rejoin_command(interaction: discord.Interaction, address: str | None = None) -> None:
    if not await is_authorized(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    result = await asyncio.to_thread(request_rejoin, address)
    prefix = "✅ " if result.get("ok") else "❌ "
    await interaction.followup.send(prefix + str(result.get("message") or ""), ephemeral=True)


@bot.tree.command(name="install_remote", description="在電腦上安裝遠端串流需要的套件（aiortc、numpy）")
async def install_remote_command(interaction: discord.Interaction) -> None:
    if not await is_authorized(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    result = await asyncio.to_thread(_install_stream_packages)
    prefix = "✅ 安裝完成：" if result.get("ok") else "❌ 安裝失敗："
    await interaction.followup.send(prefix + str(result.get("message") or ""), ephemeral=True)


@bot.tree.command(name="frame_probe", description="測試能不能在遊戲程序內直接讀取畫面影格，並回報速度（約 20 秒）")
async def frame_probe_command(interaction: discord.Interaction) -> None:
    if not await is_authorized(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    result = await asyncio.to_thread(request_frame_probe)
    text = ("✅ 探測報告" if result.get("ok") else "❌ 探測失敗") + f"（Watchdog 版本 {WATCHDOG_BUILD}）\n" + str(result.get("message") or "")
    if len(text) > 1900:
        text = text[:1897] + "..."
    await interaction.followup.send(text, ephemeral=True)


@bot.tree.command(name="farm_status", description="查看 Farm.py 開關與工作狀態")
async def farm_status(interaction: discord.Interaction) -> None:
    if not await is_authorized(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    result = await asyncio.to_thread(request_farm, "status")
    await interaction.followup.send(
        result.get("message", result.get("error", "操作失敗")),
        ephemeral=True,
    )


@bot.tree.command(name="farm_add_time", description="延長目前 Farm.py 的運行時間")
@app_commands.describe(minutes="要增加的分鐘數（1 到 1440）")
async def farm_add_time(interaction: discord.Interaction, minutes: app_commands.Range[int, 1, 1440]) -> None:
    if not await is_authorized(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    result = await asyncio.to_thread(request_farm, "add_time", minutes=minutes)
    await interaction.followup.send(
        result.get("message", result.get("error", "操作失敗")),
        ephemeral=True,
    )


@bot.tree.command(name="farm_return_target", description="設定回程 AOTV 目標點（存入 json；不填任何參數則顯示目前值）")
@app_commands.describe(
    plot="回程先傳送到的 Plot（1 到 24，預設 13）",
    block="AOTV 要瞄準的方塊 id，例如 minecraft:gold_block（填 none 停用，改回座標瞄準）",
    crosshair="把準心目前對準的方塊設為回程瞄準方塊",
    radius="掃描周圍方塊的半徑（4 到 32，預設 16）",
    z="到位判定用的 Z（預設 -144.5）；未設定方塊時也是瞄準座標",
    y="（座標模式）看向的 Y（預設 66）",
    x_min="（座標模式）看向的 X 隨機範圍下限（預設 -95）",
    x_max="（座標模式）看向的 X 隨機範圍上限（預設 -80）",
    reset="還原所有預設值（視角與回程目標）",
)
async def farm_return_target(
    interaction: discord.Interaction,
    plot: app_commands.Range[int, 1, 24] | None = None,
    block: str | None = None,
    crosshair: bool = False,
    radius: app_commands.Range[int, 4, 32] | None = None,
    z: float | None = None,
    y: float | None = None,
    x_min: int | None = None,
    x_max: int | None = None,
    reset: bool = False,
) -> None:
    if not await is_authorized(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    values = {"plot": plot, "block": block, "radius": radius, "z": z, "y": y, "x_min": x_min, "x_max": x_max}
    values = {key: value for key, value in values.items() if value is not None}
    if crosshair:
        values["crosshair"] = True
    if reset:
        result = await asyncio.to_thread(request_farm, "set_view", reset=True)
    elif values:
        result = await asyncio.to_thread(request_farm, "set_view", **values)
    else:
        result = await asyncio.to_thread(request_farm, "get_view")
    await interaction.followup.send(
        result.get("message", result.get("error", "操作失敗")),
        ephemeral=True,
    )


# ═════════════════════════════════════════════
# 完整控制面板：/farm_panel
# ═════════════════════════════════════════════
PANEL_FEATURES = (
    ("pest", "除蟲"),
    ("equipment", "換裝"),
    ("sell", "賣出/合成"),
    ("spray", "噴霧"),
    ("bonus", "Bonus"),
)


async def fetch_panel() -> tuple[dict | None, str | None]:
    result = await asyncio.to_thread(request_farm, "panel")
    if result.get("ok") and isinstance(result.get("info"), dict):
        return result["info"], None
    return None, result.get("error") or result.get("message") or "未知錯誤"


def _health_text(info: dict) -> str:
    low, high = (info.get("pest_health") or [None, None])[:2]
    if low is None or high is None:
        return "預設（一般 100~2000；測試模式任何 HP > 0）"
    return f"{low:g} < HP < {high:g}"


def build_panel_embed(info: dict | None, error: str | None = None) -> discord.Embed:
    if info is None:
        return discord.Embed(
            title="FarmBot 控制面板",
            description=f"❌ Farm.py 沒有回應\n{error or ''}".strip(),
            color=0xE74C3C,
        )
    embed = discord.Embed(title="FarmBot 控制面板", color=0x2ECC71 if info.get("f8") else 0x95A5A6)
    anti_fail = info.get("anti_fail")
    state_lines = [
        f"F8：{'🟢 開' if info.get('f8') else '⚪ 關'}",
        f"農業：{'進行中' if info.get('farming') else '暫停'} · 除蟲：{'進行中' if info.get('pest_active') else '否'}",
        f"計時剩餘：{info.get('remaining') or '尚未開始計時'}",
        f"Anti-Fail：{'🔴 鎖定 — ' + str(anti_fail) if anti_fail else '正常'}",
        f"測試模式：{'🧪 開（單人存檔）' if info.get('test_mode') else '關'}",
    ]
    embed.add_field(name="狀態", value="\n".join(state_lines), inline=False)
    features = info.get("features") or {}
    embed.add_field(
        name="功能開關",
        value=" · ".join(f"{'🟢' if features.get(key, True) else '⚪'} {label}" for key, label in PANEL_FEATURES),
        inline=False,
    )
    embed.add_field(name="蟲血量範圍", value=_health_text(info), inline=True)
    target = info.get("return_target") or {}
    embed.add_field(
        name="視角／回程",
        value=(
            f"yaw {info.get('yaw'):g} / pitch "
            + (f"{info.get('pitch'):g}" if info.get("pitch") is not None else "?")
            + (" (糾正物品)" if info.get("view_live") else " (上次記錄)")
            + f" · Plot {target.get('plot')} · "
            + (f"瞄準 {target['block']}（r={target.get('radius')}）" if target.get("block") else "座標瞄準")
        ) if info.get("yaw") is not None else "—",
        inline=True,
    )
    taiwan_time = timezone(timedelta(hours=8), name="Taiwan")
    embed.set_footer(text=datetime.now(taiwan_time).strftime("更新於 %H:%M:%S 台灣時間"))
    return embed


class PanelButton(discord.ui.Button):
    def __init__(self, key: str, label: str, style: discord.ButtonStyle, row: int) -> None:
        super().__init__(label=label, style=style, custom_id=f"farmpanel:{key}", row=row)
        self.key = key

    async def callback(self, interaction: discord.Interaction) -> None:
        await panel_dispatch(interaction, self.key)


class PanelView(discord.ui.View):
    def __init__(self, info: dict | None = None) -> None:
        super().__init__(timeout=None)
        info = info or {}
        features = info.get("features") or {}
        f8_on = bool(info.get("f8"))
        S = discord.ButtonStyle
        self.add_item(PanelButton("f8", "F8 關閉" if f8_on else "F8 開啟", S.danger if f8_on else S.success, 0))
        self.add_item(PanelButton("refresh", "重新整理", S.secondary, 0))
        self.add_item(PanelButton("restart", "重啟 Farm", S.secondary, 0))
        for key, label in PANEL_FEATURES:
            on = features.get(key, True)
            self.add_item(PanelButton(f"feat:{key}", f"{label} {'ON' if on else 'OFF'}", S.success if on else S.secondary, 1))
        test_on = bool(info.get("test_mode"))
        self.add_item(PanelButton("test", f"測試模式 {'ON' if test_on else 'OFF'}", S.primary if test_on else S.secondary, 2))
        self.add_item(PanelButton("pestnow", "立即除蟲", S.primary, 2))
        self.add_item(PanelButton("antifail", "解除 Anti-Fail", S.secondary, 2))
        self.add_item(PanelButton("add30", "加時 30 分", S.secondary, 2))
        self.add_item(PanelButton("health", "蟲血量", S.secondary, 2))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await is_authorized(interaction)


class PestNowModal(discord.ui.Modal, title="立即除蟲"):
    plot = discord.ui.TextInput(label="Plot（1~24；測試模式可填 0＝目前位置）", default="0", max_length=2)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            plot = int(str(self.plot.value).strip())
        except ValueError:
            await interaction.followup.send("Plot 必須是數字。", ephemeral=True)
            return
        result = await asyncio.to_thread(request_farm, "pest_now", plot=plot)
        await interaction.followup.send(result.get("message", result.get("error", "操作失敗")), ephemeral=True)


class PestHealthModal(discord.ui.Modal, title="蟲血量範圍"):
    low = discord.ui.TextInput(label="下限（HP 必須大於此值）", placeholder="例：0（兩格都留空＝還原預設）", required=False, max_length=9)
    high = discord.ui.TextInput(label="上限（HP 必須小於此值）", placeholder="例：1000000", required=False, max_length=12)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        low_text, high_text = str(self.low.value).strip(), str(self.high.value).strip()
        if not low_text and not high_text:
            result = await asyncio.to_thread(request_farm, "set_pest_health", reset=True)
        else:
            try:
                low, high = float(low_text), float(high_text)
            except ValueError:
                await interaction.followup.send("下限與上限都要填數字（或兩格都留空還原）。", ephemeral=True)
                return
            result = await asyncio.to_thread(request_farm, "set_pest_health", min=low, max=high)
        await interaction.followup.send(result.get("message", result.get("error", "操作失敗")), ephemeral=True)


async def panel_dispatch(interaction: discord.Interaction, key: str, value=None) -> None:
    if key == "pestnow":
        await interaction.response.send_modal(PestNowModal())
        return
    if key == "health":
        await interaction.response.send_modal(PestHealthModal())
        return

    await interaction.response.defer()
    result: dict = {"ok": True}
    if key == "f8":
        result = await asyncio.to_thread(request_farm, "toggle")
    elif key == "restart":
        result = await asyncio.to_thread(request_farm, "restart", 15.0)
    elif key.startswith("feat:"):
        result = await asyncio.to_thread(request_farm, "set_feature", name=key.split(":", 1)[1], value="toggle")
    elif key == "test":
        result = await asyncio.to_thread(request_farm, "set_test_mode", value="toggle")
    elif key == "antifail":
        result = await asyncio.to_thread(request_farm, "resume_anti_fail")
    elif key == "add30":
        result = await asyncio.to_thread(request_farm, "add_time", minutes=30)

    if key == "restart":
        await asyncio.sleep(2.5)   # 新 job 需要一點時間開 socket
    info, error = await fetch_panel()
    try:
        await interaction.edit_original_response(embed=build_panel_embed(info, error), view=PanelView(info))
    except discord.HTTPException as exc:
        print(f"Panel refresh failed: {type(exc).__name__}: {exc}")
    if key != "refresh":
        message = result.get("message") or result.get("error")
        if message:
            await interaction.followup.send(message, ephemeral=True)


@bot.tree.command(name="farm_panel", description="開啟 FarmBot 完整控制面板（按鈕＋測試模式）")
async def farm_panel(interaction: discord.Interaction) -> None:
    if not await is_authorized(interaction):
        return
    await interaction.response.defer(thinking=True)
    info, error = await fetch_panel()
    await interaction.followup.send(embed=build_panel_embed(info, error), view=PanelView(info))


_last_crash_notice = 0.0


async def _notify_channel(text: str, min_interval: float = 600.0) -> None:
    """在控制頻道發一則提醒（有頻率限制），失敗就算了。"""
    global _last_crash_notice
    if time.time() - _last_crash_notice < min_interval:
        return
    _last_crash_notice = time.time()
    try:
        channel = bot.get_channel(TARGET_CHANNEL_ID) or await bot.fetch_channel(TARGET_CHANNEL_ID)
        await channel.send(text[:1800])
    except Exception:
        pass


@tasks.loop(seconds=60)
async def periodic_report() -> None:
    # 任何未預期的例外都不能讓排程停掉（discord.py 的 tasks.loop 遇到未處理例外就會永久停止）
    try:
        await _periodic_report_once()
    except Exception as exc:
        _discord_log(f"快照排程發生例外（排程繼續）：{type(exc).__name__}: {exc}")
        await _notify_channel(f"⚠️ 快照排程發生例外但已自動繼續：{type(exc).__name__}: {exc}")


@tasks.loop(minutes=5)
async def _report_guard() -> None:
    """保險：如果快照排程因任何原因停了，自動重新啟動並在頻道說一聲。"""
    try:
        if not periodic_report.is_running():
            _discord_log("偵測到快照排程已停止，自動重新啟動")
            periodic_report.start()
            await _notify_channel("⚠️ 偵測到快照排程曾經停止，已自動重新啟動。", min_interval=60.0)
    except Exception as exc:
        _discord_log(f"排程保險檢查失敗：{type(exc).__name__}: {exc}")


@_report_guard.before_loop
async def _before_report_guard() -> None:
    await bot.wait_until_ready()


async def _periodic_report_once() -> None:
    global last_delivery_failed
    channel = bot.get_channel(TARGET_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(TARGET_CHANNEL_ID)
        except Exception as exc:
            print(f"Cannot access report channel: {type(exc).__name__}: {exc}")
            return

    result = await asyncio.to_thread(request_farm, "screenshot", 12.0)
    # Minescript writes screenshots asynchronously in some runtime builds.
    image_path = Path(result["screenshot"]) if result.get("screenshot") else None
    if image_path:
        for _ in range(10):
            if image_path.is_file():
                break
            await asyncio.sleep(0.2)
    taiwan_time = timezone(timedelta(hours=8), name="Taiwan")
    timestamp = datetime.now(taiwan_time).strftime("%Y-%m-%d %H:%M:%S 台灣時間")
    lines = [f"FarmBot 快照 · {timestamp}"]
    scoreboard = result.get("scoreboard")
    if isinstance(scoreboard, list) and scoreboard:
        lines.extend(["記分板：", *scoreboard])
    else:
        lines.append("記分板：本次讀取不到")
    if result.get("error"):
        lines.append(f"截圖狀態：{result['error']}")

    content = "\n".join(lines)
    if len(content) > 1850:
        content = content[:1847] + "..."

    try:
        if image_path and image_path.is_file():
            await channel.send(content=content, file=discord.File(image_path, filename="farmbot.png"))
            try:
                image_path.unlink()
            except OSError:
                pass
        else:
            await channel.send(content=content)
        last_delivery_failed = False
    except Exception as exc:
        last_delivery_failed = True
        _discord_log(f"快照傳送失敗：{type(exc).__name__}: {exc}")


@periodic_report.before_loop
async def before_periodic_report() -> None:
    await bot.wait_until_ready()


def acquire_discord_single_instance_lock():
    lock_path = ROOT / ".discord_control.lock"
    stream = lock_path.open("a+b")
    stream.seek(0)
    try:
        import msvcrt

        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    except ImportError:
        import fcntl

        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        stream.close()
        return None
    return stream



_DISCORD_LOOP = None
_DISCORD_THREAD = None


def start_embedded_discord_bot() -> None:
    """Start the original discord_control bot under the Watchdog process."""
    if not BOT_TOKEN:
        echo("§cDiscord Bot 未啟動：.env 缺少 DISCORD_BOT_TOKEN")
        return
    if not CONTROL_SECRET:
        echo("§cDiscord Bot 未啟動：.env 缺少 FARMBOT_CONTROL_SECRET")
        return

    def discord_worker() -> None:
        import traceback

        async def run_bot() -> None:
            global _DISCORD_LOOP
            _DISCORD_LOOP = asyncio.get_running_loop()
            await bot.start(BOT_TOKEN)

        try:
            # Keep the original Bot, commands and event handlers.
            # bot.run() installs signal handlers and expects the main thread.
            asyncio.run(run_bot())
        except BaseException as exc:
            message = f"Discord Bot 執行失敗：{type(exc).__name__}: {exc}"
            print(message)
            try:
                with (ROOT / "Farm_watchdog_discord.log").open("a", encoding="utf-8") as stream:
                    stream.write(message + "\\n")
                    stream.write(traceback.format_exc() + "\\n")
            except OSError:
                pass

    global _DISCORD_THREAD
    _DISCORD_THREAD = threading.Thread(target=discord_worker, name="FarmBot-Discord", daemon=True)
    _DISCORD_THREAD.start()


def stop_embedded_discord_bot() -> None:
    """Gracefully close the Discord bot (used by F9 and /update restarts)."""
    _stop_remote_bridge()
    loop = _DISCORD_LOOP
    if loop is not None and loop.is_running():
        async def _close() -> None:
            try:
                if _report_guard.is_running():
                    _report_guard.cancel()
                if periodic_report.is_running():
                    periodic_report.cancel()
            finally:
                await bot.close()
        try:
            asyncio.run_coroutine_threadsafe(_close(), loop).result(timeout=10)
        except Exception as exc:
            _discord_log(f"關閉 Discord bot 失敗：{type(exc).__name__}: {exc}")
    thread = _DISCORD_THREAD
    if thread is not None:
        thread.join(timeout=5.0)
    echo("Discord bot 已關閉")


if __name__ == "__main__":
    main()
