"""録画便 PC受信ソフト.

スマホの「録画便」アプリから送られてくる録画ファイル(.ts と .ts.diga.json)を受け取り、
指定したフォルダ(外付けHDDでも可)に保存する。Python標準ライブラリだけで動く。

使い方: このファイルをダブルクリックして起動する。
        コンソールで動かす場合は  python diga_pc_receiver.pyw --nogui
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

APP_TITLE = "録画便 PC受信"
DEFAULT_PORT = 8765
MAX_CHUNK = 64 * 1024 * 1024
MAX_CONNECTIONS = 8
PART_SUFFIX = ".part"
CONFIG_PATH = Path(os.path.abspath(sys.argv[0] if sys.argv and sys.argv[0] else __file__)).with_name("diga_pc_receiver.json")
_FORBIDDEN_CHARS = set('<>:"/\\|?*')
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


# ---------------------------------------------------------------- 設定

def new_token() -> str:
    """スマホで打ちやすい、紛らわしい文字を除いた10文字の合言葉を作る."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(10))


def _read_config_file(path: Path) -> dict | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def load_config(path: Path = CONFIG_PATH) -> dict:
    """設定を読む。本体が壊れていたら控え(.bak)から戻すので、合言葉が勝手に変わらない."""
    config = {"folder": "", "port": DEFAULT_PORT, "token": "", "listen": "tailscale"}
    loaded = _read_config_file(path)
    if loaded is None:
        loaded = _read_config_file(path.with_name(path.name + ".bak"))
    if loaded is not None:
        config.update({k: loaded[k] for k in config if k in loaded})
    try:
        config["port"] = int(config["port"])
    except (TypeError, ValueError):
        config["port"] = DEFAULT_PORT
    if not (1024 <= config["port"] <= 65535):
        config["port"] = DEFAULT_PORT
    config["folder"] = str(config["folder"] or "")
    config["token"] = str(config["token"] or "")
    if config["listen"] not in ("tailscale", "all"):
        config["listen"] = "tailscale"
    if not config["token"]:
        config["token"] = new_token()
        save_config(config, path)
    return config


def save_config(config: dict, path: Path = CONFIG_PATH) -> None:
    """一時ファイルに書いてから入れ替える(書いている途中で落ちても元の設定が壊れない)."""
    text = json.dumps(config, ensure_ascii=False, indent=2)
    try:
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
        path.with_name(path.name + ".bak").write_text(text, encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------- 受信処理(GUIなしで動く部分)

class ReceiverError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


def safe_name(name: str) -> str:
    """フォルダの外へ出られない、Windowsで使えるファイル名だけを通す."""
    name = (name or "").strip()
    if not name or len(name) > 200 or name.startswith(".") or name.endswith((".", " ")):
        raise ReceiverError(400, "bad_name", "ファイル名が不正です")
    if any(c in _FORBIDDEN_CHARS or ord(c) < 32 for c in name):
        raise ReceiverError(400, "bad_name", "ファイル名に使えない文字があります")
    if name.split(".")[0].upper() in _RESERVED_NAMES or name.lower().endswith(PART_SUFFIX):
        raise ReceiverError(400, "bad_name", "このファイル名は使えません")
    return name


class Receiver:
    def __init__(self, config: dict, log=None):
        self.config = config
        self.log = log or (lambda message: None)
        self.lock = threading.Lock()

    # -- 保存先
    def folder(self) -> Path:
        raw = self.config.get("folder") or ""
        path = Path(raw)
        if not raw or not path.is_dir():
            raise ReceiverError(503, "folder_unavailable",
                                "PC側の保存先フォルダが見つかりません(外付けHDDが接続されているか確認してください)")
        return path

    def free_bytes(self) -> int:
        return shutil.disk_usage(self.folder()).free

    # -- API
    def ping(self) -> dict:
        try:
            folder = self.folder()
            return {"ok": True, "folder_ok": True, "folder": str(folder), "free": shutil.disk_usage(folder).free}
        except ReceiverError as ex:
            return {"ok": True, "folder_ok": False, "folder": str(self.config.get("folder") or ""), "free": 0,
                    "message": ex.message}

    def status(self, name: str, size: int | None) -> dict:
        folder = self.folder()
        name = safe_name(name)
        final, part = folder / name, folder / (name + PART_SUFFIX)
        final_size = final.stat().st_size if final.is_file() else None
        received = part.stat().st_size if part.is_file() else 0
        return {"ok": True, "received": received, "final_size": final_size,
                "done": final_size is not None and size is not None and final_size == size,
                "free": shutil.disk_usage(folder).free}

    def reset(self, name: str) -> dict:
        folder = self.folder()
        name = safe_name(name)
        with self.lock:
            (folder / (name + PART_SUFFIX)).unlink(missing_ok=True)
        return {"ok": True, "received": 0}

    def write_chunk(self, name: str, offset: int, stream, length: int) -> dict:
        folder = self.folder()
        name = safe_name(name)
        part = folder / (name + PART_SUFFIX)
        with self.lock:
            current = part.stat().st_size if part.is_file() else 0
            if offset != current:
                _drain(stream, length)
                raise ReceiverError(409, "offset_mismatch", "送信位置がPC側の受信済みサイズと合いません", received=current)
            if (folder / name).exists():
                _drain(stream, length)
                raise ReceiverError(409, "exists", "同じ名前のファイルがPC側に既にあります")
            if shutil.disk_usage(folder).free < length + 16 * 1024 * 1024:
                _drain(stream, length)
                raise ReceiverError(507, "disk_full", "PC側の保存先の空き容量が足りません")
            if current == 0:
                self.log(f"受信開始: {name}")
            remaining = length
            with open(part, "ab") as fh:
                while remaining > 0:
                    block = stream.read(min(1024 * 1024, remaining))
                    if not block:
                        break  # 通信が途中で切れた。書けた分は残し、続きから再開させる
                    fh.write(block)
                    remaining -= len(block)
                fh.flush()
            received = part.stat().st_size
        if remaining:
            raise ReceiverError(400, "short_body", "通信が途中で切れました", received=received)
        return {"ok": True, "received": received}

    def finish(self, name: str, size: int, sha256: str) -> dict:
        folder = self.folder()
        name = safe_name(name)
        final, part = folder / name, folder / (name + PART_SUFFIX)
        with self.lock:
            if not part.is_file():
                if final.is_file() and final.stat().st_size == size:
                    return {"ok": True, "name": name, "already": True}
                raise ReceiverError(404, "no_part", "PC側に受信途中のファイルがありません")
            received = part.stat().st_size
            if received != size:
                raise ReceiverError(409, "size_mismatch", "受信サイズが元のファイルと合いません", received=received)
            digest = hashlib.sha256()
            with open(part, "rb") as fh:
                for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                    digest.update(block)
            if not hmac.compare_digest(digest.hexdigest(), (sha256 or "").lower()):
                part.unlink(missing_ok=True)
                self.log(f"検証失敗(破棄しました): {name}")
                raise ReceiverError(422, "hash_mismatch", "受信したファイルの内容が元と一致しませんでした。送り直してください")
            if final.exists():
                raise ReceiverError(409, "exists", "同じ名前のファイルがPC側に既にあります")
            os.replace(part, final)
        self.log(f"保存完了: {name} ({size / (1024 ** 3):.2f} GB)")
        return {"ok": True, "name": name}


def _drain(stream, length: int) -> None:
    remaining = length
    while remaining > 0:
        block = stream.read(min(1024 * 1024, remaining))
        if not block:
            return
        remaining -= len(block)


# ---------------------------------------------------------------- HTTPサーバー

_BAD_TOKEN_LOCK = threading.Lock()


def make_handler(receiver: Receiver):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "DigaPcReceiver/1"
        timeout = 30  # 通信が黙って止まった接続を待ち続けない(待つ間ほかの送信を止めてしまうため)

        def log_message(self, *args):  # pythonw には標準エラーが無いので何も書かない
            pass

        def _reply(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if status >= 400:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(body)

        def _handle(self, method: str) -> None:
            try:
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0 or length > MAX_CHUNK:
                    self.close_connection = True
                    raise ReceiverError(413, "too_large", "1回の送信サイズが大きすぎます")
                token = self.headers.get("X-Diga-Token") or ""
                if not hmac.compare_digest(token.encode("utf-8"), receiver.config["token"].encode("utf-8")):
                    _drain(self.rfile, length)
                    with _BAD_TOKEN_LOCK:  # 同時に何本つながれても、合言葉の試行は全体で1秒に1回まで
                        time.sleep(1.0)
                    raise ReceiverError(401, "bad_token", "合言葉がPC側と一致しません")
                route = (method, url.path)
                if route == ("GET", "/ping"):
                    result = receiver.ping()
                elif route == ("GET", "/status"):
                    size = int(query["size"]) if "size" in query else None
                    result = receiver.status(query.get("name", ""), size)
                elif route == ("POST", "/reset"):
                    _drain(self.rfile, length)
                    result = receiver.reset(query.get("name", ""))
                elif route == ("PUT", "/chunk"):
                    result = receiver.write_chunk(query.get("name", ""), int(query.get("offset", "-1")), self.rfile, length)
                elif route == ("POST", "/finish"):
                    _drain(self.rfile, length)
                    result = receiver.finish(query.get("name", ""), int(query.get("size", "-1")), query.get("sha256", ""))
                else:
                    _drain(self.rfile, length)
                    raise ReceiverError(404, "not_found", "不明な要求です")
                self._reply(200, result)
            except ReceiverError as ex:
                self._reply(ex.status, {"ok": False, "error": ex.code, "message": ex.message, **ex.extra})
            except (ValueError, KeyError):
                self.close_connection = True
                self._reply(400, {"ok": False, "error": "bad_request", "message": "要求の形式が不正です"})
            except OSError as ex:
                self.close_connection = True
                receiver.log(f"エラー: {ex}")
                try:
                    self._reply(500, {"ok": False, "error": "io_error", "message": f"PC側の書き込みエラー: {ex}"})
                except OSError:
                    pass

        def do_GET(self):
            self._handle("GET")

        def do_PUT(self):
            self._handle("PUT")

        def do_POST(self):
            self._handle("POST")

    return Handler


class _LimitedServer(ThreadingHTTPServer):
    """同時接続数に上限のあるHTTPサーバー."""

    daemon_threads = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)  # 上限を超えた接続はすぐ切る
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class ReceiverServer:
    def __init__(self, receiver: Receiver):
        self.receiver = receiver
        self.httpd: ThreadingHTTPServer | None = None
        self.address = ""   # いま待ち受けているアドレス("" は停止中)

    def wanted_address(self) -> str:
        """設定に従って、待ち受けるべきアドレスを返す。Tailscaleのみの設定で未接続なら空文字."""
        if self.receiver.config.get("listen") == "all":
            return "0.0.0.0"
        return tailscale_address()

    def start(self) -> bool:
        self.stop()
        address = self.wanted_address()
        if not address:
            return False
        self.httpd = _LimitedServer((address, int(self.receiver.config["port"])), make_handler(self.receiver))
        self.address = address
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return True

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        self.address = ""


# ---------------------------------------------------------------- Tailscaleアドレス

def _is_tailscale_ip(address: str) -> bool:
    try:
        a, b = (int(x) for x in address.split(".")[:2])
    except ValueError:
        return False
    return a == 100 and 64 <= b <= 127


def tailscale_address() -> str:
    """このPCのTailscaleアドレス(100.x.y.z)を返す。見つからなければ空文字."""
    candidates = ["tailscale", r"C:\Program Files\Tailscale\tailscale.exe"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for exe in candidates:
        try:
            out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=5, creationflags=flags).stdout
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
        for line in out.split():
            if _is_tailscale_ip(line.strip()):
                return line.strip()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            if _is_tailscale_ip(info[4][0]):
                return info[4][0]
    except OSError:
        pass
    return ""


def format_size(size: int) -> str:
    return f"{size / (1024 ** 3):.1f} GB"


# ---------------------------------------------------------------- 画面

def run_gui(config: dict) -> None:
    import queue
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    messages: "queue.Queue[str]" = queue.Queue()
    receiver = Receiver(config, log=lambda m: messages.put(f"{time.strftime('%H:%M:%S')}  {m}"))
    server = ReceiverServer(receiver)

    root = tk.Tk()
    root.title(APP_TITLE)
    root.geometry("640x500")
    frame = ttk.Frame(root, padding=12)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(1, weight=1)

    address_var = tk.StringVar()
    folder_var = tk.StringVar(value=config["folder"])
    folder_state_var = tk.StringVar()
    port_var = tk.StringVar(value=str(config["port"]))
    token_var = tk.StringVar(value=config["token"])
    server_var = tk.StringVar()
    listen_all_var = tk.BooleanVar(value=config["listen"] == "all")

    ttk.Label(frame, text="スマホのアプリの「PC設定」に、下の3つを入力してください。").grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
    ttk.Label(frame, text="PCのアドレス").grid(row=1, column=0, sticky="w")
    ttk.Entry(frame, textvariable=address_var, state="readonly").grid(row=1, column=1, sticky="ew", padx=6)
    ttk.Label(frame, text="ポート").grid(row=2, column=0, sticky="w")
    ttk.Entry(frame, textvariable=port_var, width=8).grid(row=2, column=1, sticky="w", padx=6)
    ttk.Label(frame, text="合言葉").grid(row=3, column=0, sticky="w")
    ttk.Entry(frame, textvariable=token_var, state="readonly").grid(row=3, column=1, sticky="ew", padx=6)
    ttk.Separator(frame).grid(row=4, column=0, columnspan=3, sticky="ew", pady=8)
    ttk.Label(frame, text="保存先フォルダ").grid(row=5, column=0, sticky="w")
    ttk.Entry(frame, textvariable=folder_var).grid(row=5, column=1, sticky="ew", padx=6)
    ttk.Label(frame, textvariable=folder_state_var).grid(row=6, column=1, sticky="w", padx=6)
    ttk.Checkbutton(frame, text="同じLAN内からの接続も受け付ける(通常はオフ。Tailscale経由だけで受け付けます)",
                    variable=listen_all_var, command=lambda: toggle_listen()).grid(row=7, column=0, columnspan=3, sticky="w", pady=(6, 0))
    ttk.Label(frame, textvariable=server_var, wraplength=580).grid(row=8, column=0, columnspan=3, sticky="w", pady=(6, 0))
    log_box = tk.Text(frame, height=10, state="disabled")
    log_box.grid(row=9, column=0, columnspan=3, sticky="nsew", pady=(8, 0))
    frame.rowconfigure(9, weight=1)

    def start_server() -> None:
        try:
            if server.start():
                where = "すべてのネットワーク" if server.address == "0.0.0.0" else f"Tailscale {server.address}"
                server_var.set(f"受信待機中({where} / ポート {config['port']})。このウィンドウを開いたままにしてください。")
            else:
                server_var.set("Tailscaleが接続されていないため、受信を待機できません。Tailscaleを起動すると自動で始まります。")
        except OSError as ex:
            server_var.set(f"受信を開始できません: {ex}(ポート番号を変えてみてください)")

    def toggle_listen() -> None:
        config["listen"] = "all" if listen_all_var.get() else "tailscale"
        save_config(config)
        start_server()

    def apply_settings() -> None:
        try:
            port = int(port_var.get())
            if not (1024 <= port <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_TITLE, "ポートは1024〜65535の数字で入力してください。")
            return
        port_changed = port != config["port"]
        config["folder"], config["port"] = folder_var.get().strip(), port
        save_config(config)
        if port_changed or server.httpd is None:
            start_server()
        refresh()

    def choose_folder() -> None:
        chosen = filedialog.askdirectory(title="保存先フォルダを選ぶ", initialdir=folder_var.get() or None)
        if chosen:
            folder_var.set(os.path.normpath(chosen))
            apply_settings()

    def renew_token() -> None:
        if messagebox.askyesno(APP_TITLE, "合言葉を作り直しますか?\nスマホ側の設定も新しい合言葉に変える必要があります。"):
            config["token"] = new_token()
            token_var.set(config["token"])
            save_config(config)

    def refresh() -> None:
        address_var.set(tailscale_address() or "(Tailscaleのアドレスが見つかりません。Tailscaleを起動してください)")
        if server.address != server.wanted_address():
            start_server()  # Tailscaleがあとからつながった、アドレスが変わった、などに追従する
        state = receiver.ping()
        if state["folder_ok"]:
            folder_state_var.set(f"保存できます(空き {format_size(state['free'])})")
        elif config["folder"]:
            folder_state_var.set("フォルダが見つかりません。外付けHDDの接続を確認してください")
        else:
            folder_state_var.set("保存先フォルダを選んでください")

    def tick() -> None:
        while True:
            try:
                message = messages.get_nowait()
            except queue.Empty:
                break
            log_box.configure(state="normal")
            log_box.insert("end", message + "\n")
            log_box.see("end")
            log_box.configure(state="disabled")
        tick.count = getattr(tick, "count", 0) + 1
        if tick.count % 20 == 0:
            refresh()
        root.after(500, tick)

    ttk.Button(frame, text="適用", command=apply_settings).grid(row=2, column=2, sticky="e")
    ttk.Button(frame, text="作り直す", command=renew_token).grid(row=3, column=2, sticky="e")
    ttk.Button(frame, text="参照…", command=choose_folder).grid(row=5, column=2, sticky="e")
    ttk.Button(frame, text="適用", command=apply_settings).grid(row=6, column=2, sticky="e")

    start_server()
    refresh()
    tick()
    if os.environ.get("DIGA_RECEIVER_GUI_SELFTEST"):
        root.after(1500, root.destroy)
    root.mainloop()
    server.stop()


def run_console(config: dict) -> None:
    receiver = Receiver(config, log=lambda m: print(f"{time.strftime('%H:%M:%S')}  {m}", flush=True))
    server = ReceiverServer(receiver)
    print(f"ポート {config['port']} / 合言葉 {config['token']} / 保存先: {config['folder'] or '(未設定)'}", flush=True)
    try:
        while True:
            if server.address != server.wanted_address():
                if server.start():
                    print(f"受信待機中: {server.address}", flush=True)
                else:
                    print("Tailscaleが接続されていないため待機できません。接続されるまで待ちます。", flush=True)
            time.sleep(10)
    except KeyboardInterrupt:
        server.stop()


def main() -> None:
    config = load_config()
    args = sys.argv[1:]
    if "--folder" in args:
        config["folder"] = args[args.index("--folder") + 1]
        save_config(config)
    if "--listen-all" in args:
        config["listen"] = "all"
    if "--nogui" in args:
        run_console(config)
    else:
        run_gui(config)


if __name__ == "__main__":
    main()
