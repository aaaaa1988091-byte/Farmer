"""FarmBot 遠端橋接：用 Firebase Realtime Database 當中繼，讓本機網頁控制這台電腦。

只用標準函式庫（urllib），不必安裝套件、不必改 .env、不必登入。
電腦主動連出去（不必開 port）；指令一律走白名單 handlers。

使用方式：把下面的 FIREBASE_URL 填成你的 Realtime Database 網址即可（留空 = 不啟動）。
裝置名稱預設取電腦主機名稱；若兩台電腦同名，可在 .env 加 FARMBOT_DEVICE_ID=xxx 區分（選填）。
也可用 .env 的 FARMBOT_FB_URL 覆蓋網址（選填）。

資料結構：
    devices/<id>/info   電腦 → 網頁：名稱、最後上線時間、Farm 健康狀態
    devices/<id>/cmd    網頁 → 電腦：{action, args, ts}，處理完會刪除
    devices/<id>/res    電腦 → 網頁：對應指令的結果
    shots/<id>          電腦 → 網頁：最新截圖（base64）
"""
from __future__ import annotations

import base64
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

FIREBASE_URL = "https://game-2cd74-default-rtdb.asia-southeast1.firebasedatabase.app"   # 沿用你現有的 Realtime Database；只用 devices/ 與 shots/ 兩個節點
HEARTBEAT_SECONDS = 10.0
CMD_MAX_AGE_SECONDS = 90.0         # 超過這個時間的舊指令一律丟棄，避免重連後重放
SHOT_MAX_BYTES = 2_500_000
SHOT_WAIT_SECONDS = 4.0
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


class RemoteError(Exception):
    pass


class FirebaseRemote:
    def __init__(self, env: dict, handlers: dict, log=print, health_fn=None):
        self.url = (env.get("FARMBOT_FB_URL", "").strip() or FIREBASE_URL.strip()).rstrip("/")
        host = re.sub(r"[^A-Za-z0-9_-]", "-", socket.gethostname() or "pc")[:40].strip("-") or "pc"
        self.device_id = env.get("FARMBOT_DEVICE_ID", "").strip() or host
        self.device_name = env.get("FARMBOT_DEVICE_NAME", "").strip() or socket.gethostname() or self.device_id
        self.handlers = handlers          # {action: fn(args: dict) -> dict}
        self.log = log
        self.health_fn = health_fn
        self._stop = threading.Event()
        self._done: dict[str, float] = {}  # 已處理的指令 id → 時間
        self._threads: list[threading.Thread] = []

    # ───────── 設定檢查 / 啟停 ─────────
    @property
    def configured(self) -> bool:
        return bool(self.url.startswith("http") and _ID_RE.match(self.device_id or ""))

    def start(self) -> bool:
        if not self.configured:
            return False
        for target in (self._listen_loop, self._heartbeat_loop):
            thread = threading.Thread(target=target, daemon=True, name="farm-remote")
            thread.start()
            self._threads.append(thread)
        self.log(f"遠端橋接已啟動：裝置 {self.device_id}")
        return True

    def stop(self) -> None:
        self._stop.set()
        try:
            self._put("info/online", False)
        except Exception:
            pass

    # ───────── Firebase REST（無登入）─────────
    def _db_url(self, path: str) -> str:
        return f"{self.url}/devices/{self.device_id}/{path}.json"

    def _request(self, method: str, path: str, value=None, timeout: float = 20.0):
        data = None if value is None and method != "PUT" else json.dumps(value).encode("utf-8")
        request = urllib.request.Request(self._db_url(path), data=data, method=method,
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
        return json.loads(raw.decode("utf-8")) if raw else None

    def _put(self, path, value):
        return self._request("PUT", path, value)

    def _put_root(self, path: str, value) -> None:
        """寫到資料庫根目錄下的節點（截圖放這裡，避免網頁讀裝置清單時一起下載圖片）。"""
        url = f"{self.url}/{path}.json"
        request = urllib.request.Request(url, data=json.dumps(value).encode("utf-8"), method="PUT",
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=30):
            pass

    def _delete(self, path):
        return self._request("DELETE", path)

    # ───────── 心跳 ─────────
    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            try:
                info = {"name": self.device_name, "online": True,
                        "last_seen": {".sv": "timestamp"}}
                if self.health_fn:
                    try:
                        info["health"] = self.health_fn()
                    except Exception:
                        pass
                self._request("PATCH", "info", info)
            except Exception as exc:
                self.log(f"§e遠端心跳失敗：{type(exc).__name__}: {exc}")
            self._stop.wait(HEARTBEAT_SECONDS)

    # ───────── 指令串流（Server-Sent Events）─────────
    def _listen_loop(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            try:
                request = urllib.request.Request(
                    self._db_url("cmd"), headers={"Accept": "text/event-stream"})
                with urllib.request.urlopen(request, timeout=75) as stream:
                    backoff = 2.0
                    event = ""
                    for raw in stream:
                        if self._stop.is_set():
                            return
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        if line.startswith("event:"):
                            event = line[6:].strip()
                        elif line.startswith("data:") and event in ("put", "patch"):
                            self._on_event(line[5:].strip())
                        elif event in ("cancel", "auth_revoked"):
                            break
            except Exception as exc:
                if not self._stop.is_set():
                    self.log(f"§e遠端連線中斷，{backoff:.0f} 秒後重試：{type(exc).__name__}: {exc}")
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 30.0)

    def _on_event(self, payload: str) -> None:
        try:
            message = json.loads(payload)
        except ValueError:
            return
        path, data = message.get("path", "/"), message.get("data")
        if data is None:
            return
        if path == "/":
            for cid, cmd in (data.items() if isinstance(data, dict) else []):
                self._dispatch(cid, cmd)
        else:
            cid = path.strip("/").split("/")[0]
            if path.strip("/") == cid and isinstance(data, dict):
                self._dispatch(cid, data)

    def _dispatch(self, cid: str, cmd) -> None:
        if not isinstance(cmd, dict) or not _ID_RE.match(cid or "") or cid in self._done:
            return
        self._done[cid] = time.time()
        for key in [k for k, t in self._done.items() if time.time() - t > 600]:
            self._done.pop(key, None)
        threading.Thread(target=self._run_command, args=(cid, cmd), daemon=True).start()

    def _run_command(self, cid: str, cmd: dict) -> None:
        action = str(cmd.get("action", ""))
        args = cmd.get("args") if isinstance(cmd.get("args"), dict) else {}
        sent = cmd.get("ts")
        result: dict
        try:
            if isinstance(sent, (int, float)) and abs(time.time() * 1000 - sent) > CMD_MAX_AGE_SECONDS * 1000:
                result = {"ok": False, "message": "指令已過期，已忽略（請確認兩邊時間正確）"}
            elif action == "screenshot":
                result = self._screenshot(args)
            elif action in self.handlers:
                result = self.handlers[action](args) or {"ok": True}
            else:
                result = {"ok": False, "message": f"不支援的指令：{action}"}
        except Exception as exc:
            result = {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
        result = {k: v for k, v in result.items() if k != "screenshot_data"}
        result.update(action=action, ts={".sv": "timestamp"})
        try:
            self._put(f"res/{cid}", result)
            self._delete(f"cmd/{cid}")
        except Exception as exc:
            self.log(f"§e回報指令結果失敗：{type(exc).__name__}: {exc}")

    # ───────── 截圖 ─────────
    def _upload_shot(self, raw: bytes, mime: str, extra: dict | None = None) -> dict:
        if len(raw) > SHOT_MAX_BYTES:
            return {"ok": False, "message": f"截圖太大（{len(raw) // 1024} KB）"}
        data = {"mime": mime, "data": base64.b64encode(raw).decode("ascii"), "ts": {".sv": "timestamp"}}
        data.update(extra or {})
        self._put_root(f"shots/{self.device_id}", data)
        return {"ok": True, "message": f"截圖已更新（{len(raw) // 1024} KB）"}

    def _screenshot(self, args: dict) -> dict:
        """預設：整個螢幕（電腦端自己擷取）。args.mode == "game"：只截 Minecraft 遊戲畫面。"""
        if args.get("mode") != "game":
            try:
                raw, mime = capture_screen()
                return self._upload_shot(raw, mime)
            except Exception as exc:
                self.log(f"§e整個螢幕截圖失敗，改截遊戲畫面：{type(exc).__name__}: {exc}")
        return self._game_screenshot(args)

    def _game_screenshot(self, args: dict) -> dict:
        handler = self.handlers.get("screenshot")
        if handler is None:
            return {"ok": False, "message": "這台電腦沒有提供截圖"}
        info = handler(args) or {}
        path = info.get("screenshot")
        if not info.get("ok") or not path:
            return {"ok": False, "message": info.get("message") or "截圖失敗"}
        file = Path(path)
        deadline = time.time() + SHOT_WAIT_SECONDS
        while time.time() < deadline and not (file.is_file() and file.stat().st_size > 0):
            time.sleep(0.2)
        if not file.is_file():
            return {"ok": False, "message": "找不到截圖檔案"}
        time.sleep(0.2)                      # 等檔案寫完
        raw, mime = file.read_bytes(), "image/png"
        try:                                  # 有 Pillow 就縮小成 JPEG；沒有就送原檔
            from PIL import Image
            import io
            image = Image.open(io.BytesIO(raw)).convert("RGB")
            image.thumbnail((1280, 720))
            buffer = io.BytesIO()
            image.save(buffer, "JPEG", quality=65)
            raw, mime = buffer.getvalue(), "image/jpeg"
        except Exception:
            pass
        try:                                  # 上傳前先讀進記憶體了，暫存檔用完就刪（只刪我們自己產生的）
            if file.name.startswith("farmbot_"):
                file.unlink()
        except OSError:
            pass
        return self._upload_shot(raw, mime, {"scoreboard": info.get("scoreboard")})


# ───────── 整個螢幕擷取（不需安裝任何套件）─────────
SCREEN_MAX_WIDTH = 1600
SCREEN_JPEG_QUALITY = 70

_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition 'using System.Runtime.InteropServices; public class FbDpi { [DllImport("user32.dll")] public static extern bool SetProcessDPIAware(); }'
[FbDpi]::SetProcessDPIAware() | Out-Null
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
$v = [System.Windows.Forms.SystemInformation]::VirtualScreen
$bmp = New-Object System.Drawing.Bitmap $v.Width, $v.Height
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($v.Left, $v.Top, 0, 0, $bmp.Size)
$w = [Math]::Min($v.Width, __MAXW__)
$h = [int]($v.Height * $w / $v.Width)
$out = New-Object System.Drawing.Bitmap $w, $h
$g2 = [System.Drawing.Graphics]::FromImage($out)
$g2.InterpolationMode = 'HighQualityBicubic'
$g2.DrawImage($bmp, 0, 0, $w, $h)
$enc = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object { $_.MimeType -eq 'image/jpeg' }
$p = New-Object System.Drawing.Imaging.EncoderParameters 1
$p.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter([System.Drawing.Imaging.Encoder]::Quality, [long]__Q__)
$out.Save('__OUT__', $enc, $p)
"""


def capture_screen() -> tuple[bytes, str]:
    """擷取整個桌面（含多螢幕），回傳 (JPEG bytes, mime)。Windows 用內建 PowerShell；macOS 用 screencapture。"""
    import os
    import subprocess
    import sys
    import tempfile

    fd, out = tempfile.mkstemp(suffix=".jpg", prefix="farmbot_screen_")
    os.close(fd)
    try:
        if sys.platform.startswith("win"):
            script = (_PS_SCRIPT.replace("__MAXW__", str(SCREEN_MAX_WIDTH))
                      .replace("__Q__", str(SCREEN_JPEG_QUALITY)).replace("__OUT__", out.replace("'", "''")))
            encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-EncodedCommand", encoded],
                capture_output=True, timeout=25, creationflags=0x08000000)      # CREATE_NO_WINDOW
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()[:200]
                raise RemoteError(f"PowerShell 截圖失敗：{detail}")
        elif sys.platform == "darwin":
            subprocess.run(["screencapture", "-x", "-t", "jpg", out], check=True, timeout=15)
            # 縮小並壓成 JPEG（Retina 螢幕原圖很大）；只截主螢幕。
            # 注意：macOS 需在「系統設定 → 隱私權與安全性 → 螢幕錄製」允許啟動 Minecraft 的 App，否則只會截到桌布。
            subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", str(SCREEN_JPEG_QUALITY),
                            "-Z", str(SCREEN_MAX_WIDTH), out], capture_output=True, timeout=15)
        else:
            from PIL import ImageGrab                                           # Linux：需要 Pillow
            ImageGrab.grab(all_screens=True).convert("RGB").save(out, "JPEG", quality=SCREEN_JPEG_QUALITY)
        raw = Path(out).read_bytes()
        if not raw:
            raise RemoteError("擷取到的畫面是空的")
        return raw, "image/jpeg"
    finally:
        try:
            os.remove(out)
        except OSError:
            pass
