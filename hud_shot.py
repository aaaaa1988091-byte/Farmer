# hud_shot.py —— 取得「有 HUD」的遊戲畫面（用遊戲自己的 Screenshot，在 tick 事件裡呼叫）
#
# 單獨測試：放進 minescript 資料夾，遊戲裡輸入 \hud_shot
#   -> 同資料夾會出現 hud_shot_test.png（應該有 HUD）
# 給其他腳本用：from hud_shot import take_hud_screenshot
#   path = take_hud_screenshot("C:/某處/shot.png")   # 成功回傳路徑，失敗回傳 None
#
# 注意：呼叫的那個 Minescript 腳本要保持執行中（Farm.py 本來就會），
#       tick 監聽才會一直存在。
import os
import shutil
import time

import minescript as m
from system.lib.java import eval_pyjinn_script as eps

HERE = os.path.dirname(os.path.abspath(__file__))
SS_DIR = os.path.join(os.path.dirname(HERE), "screenshots")

_script = None

SOURCE = r"""
Minecraft = JavaClass("net.minecraft.client.Minecraft")
Screenshot = JavaClass("net.minecraft.client.Screenshot")
System = JavaClass("java.lang.System")
mc = Minecraft.getInstance()

MY_GEN = str(System.nanoTime())
System.setProperty("farmbot.shot.gen", MY_GEN)
err = ""

def on_tick(*args):
    global err
    try:
        if System.getProperty("farmbot.shot.gen") != MY_GEN:
            return
        req = System.getProperty("farmbot.shot.req")
        if req is None:
            return
        System.clearProperty("farmbot.shot.req")
        Screenshot.grab(mc, True)
    except Exception as e:
        err = str(e).split("\n")[0][:150]

add_event_listener("tick", on_tick)
"""


def _snapshot(ss_dir):
    try:
        return {n for n in os.listdir(ss_dir)
                if n.lower().endswith(".png") and not n.startswith("farmbot_")}
    except Exception:
        return set()


def _ensure_started():
    global _script
    if _script is None:
        _script = eps(SOURCE)


def take_hud_screenshot(dest_path, timeout=8.0, ss_dir=None):
    """截一張有 HUD 的畫面存到 dest_path。成功回傳 dest_path，失敗回傳 None。
    會自動刪除遊戲 screenshots 資料夾裡產生的那張原檔。"""
    ss_dir = ss_dir or SS_DIR
    try:
        _ensure_started()
        before = _snapshot(ss_dir)
        eps('JavaClass("java.lang.System").setProperty("farmbot.shot.req", "1")')
    except Exception:
        return None

    deadline = time.time() + timeout
    new_path = None
    while time.time() < deadline:
        time.sleep(0.1)
        fresh = _snapshot(ss_dir) - before
        if fresh:
            new_path = os.path.join(ss_dir, sorted(fresh)[-1])
            break
    if new_path is None:
        return None

    # 等檔案寫完（大小連續兩次相同）
    last = -1
    stable = 0
    while time.time() < deadline + 3:
        try:
            size = os.path.getsize(new_path)
        except OSError:
            size = -1
        if size > 0 and size == last:
            stable += 1
            if stable >= 2:
                break
        else:
            stable = 0
        last = size
        time.sleep(0.15)

    try:
        os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
        shutil.copyfile(new_path, dest_path)
    except Exception:
        return None
    try:
        os.remove(new_path)
    except Exception:
        pass
    return dest_path


if __name__ == "__main__":
    out = os.path.join(HERE, "hud_shot_test.png")
    m.echo("§a[hud_shot] 測試中…")
    r = take_hud_screenshot(out)
    if r:
        m.echo("§e[hud_shot] 成功：%s (%d bytes)" % (os.path.basename(r), os.path.getsize(r)))
    else:
        m.echo("§c[hud_shot] 失敗：逾時或寫檔錯誤")
