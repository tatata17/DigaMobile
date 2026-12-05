"""取得しながら自宅PCへ送る2方式・記録・CSV・鍵の読み込み・削除のテスト(レコーダー役は偽物)。

実行: python tests/test_live_send.py  (標準ライブラリだけで動く。失敗があれば終了コード1)
"""
import asyncio, hashlib, importlib.util, json, os, shutil, socket, subprocess, sys, threading, time, types
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent; PY = REPO / "app/src/main/python"
import tempfile
WORK = Path(tempfile.mkdtemp(prefix="rokuga-bin-test-"))

# ---- pydtcpipの代役: 本物のFileSinkだけ使い、レコーダー役は偽物にする
class Recording:
    def __init__(self, size): self.id="rec1"; self.title="テスト番組"; self.date="2026-12-05"; self.duration="0:00:10"; self.channel_name="ch"; self.resources=[types.SimpleNamespace(cleartext_size=size, size=size)]
class TransferProgressed:
    def __init__(self, n): self.written_bytes = n
class DTCPError(Exception): pass
FAKE = {"size": 0, "rate": 0.0, "fail_at": None, "short": False, "calls": 0, "sha": "", "max_buffered": 0, "uploader": None}
class DTCPClient:
    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def stream(self, target, on_data, *, on_event=None):
        FAKE["calls"] += 1
        h = hashlib.sha256(); sent = 0; total = FAKE["size"] - (1000 if FAKE["short"] else 0)
        while sent < total:
            if FAKE["fail_at"] is not None and sent >= FAKE["fail_at"]: raise DTCPError("レコーダーとの通信が切れました(テスト)")
            chunk = os.urandom(min(65536, total - sent)); h.update(chunk); sent += len(chunk)
            await on_data(chunk)
            if on_event: await on_event(TransferProgressed(sent))
            if FAKE["rate"]: await asyncio.sleep(len(chunk) / FAKE["rate"])
        FAKE["sha"] = h.hexdigest(); return sent
class DLNAClient:
    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def get_server(self, location):
        async def get_metadata(rid): return Recording(FAKE["size"])
        return types.SimpleNamespace(get_metadata=get_metadata)
class DeviceStore:
    def __init__(self, *a): pass
    def load_credentials(self, path=None):
        if path is not None:
            text = Path(path).read_text(encoding="utf-8")
            if "PYDTCPIP_CERTIFICATE=aabb" not in text or "PYDTCPIP_PRIVATE_KEY=ccdd" not in text: raise ValueError("secret-looking detail that must not leak")
        return object()
    def load_srm(self): return None
    def save_srm(self, *a): pass
spec = importlib.util.spec_from_file_location("pydtcpip.sinks", PY / "pydtcpip/sinks.py"); sinks = importlib.util.module_from_spec(spec); spec.loader.exec_module(sinks)
def mod(name, **attrs):
    m = types.ModuleType(name); m.__dict__.update(attrs); sys.modules[name] = m
mod("pydtcpip", Container=type("Container", (), {}), DLNAClient=DLNAClient, DTCPClient=DTCPClient, Recording=Recording)
mod("pydtcpip.errors", DTCPError=DTCPError)
mod("pydtcpip.events", MediaInfoReceived=type("M", (), {}), TransferProgressed=TransferProgressed, TransferStarted=type("T", (), {}))
mod("pydtcpip.operations", ResourceSelectionError=type("R", (Exception,), {}), select_resource=lambda rec: rec.resources[0])
sys.modules["pydtcpip.sinks"] = sinks
mod("pydtcpip.store", DeviceStore=DeviceStore)
sys.path.insert(0, str(PY))
import android_api as api
api._PC_MAX_RETRIES = 2
api._PC_DIRECT_BUFFER = 4 * 1024 * 1024
_orig_feed = api._PcLiveUploader.feed
def feed(self, chunk):
    _orig_feed(self, chunk); FAKE["max_buffered"] = max(FAKE["max_buffered"], self.buffered)
api._PcLiveUploader.feed = feed

RECV = WORK / "recv"; RECV.mkdir(); shutil.copy(REPO / "pc_receiver/diga_pc_receiver.pyw", RECV / "r.pyw")
DEST = WORK / "pc_hdd"; DEST.mkdir(); PHONE = WORK / "phone_recordings"; DATA = WORK / "data"
PORT, TOKEN = 18775, "testtoken23"
(RECV / "diga_pc_receiver.json").write_text(json.dumps({"folder": str(DEST), "port": PORT, "token": TOKEN, "listen": "all"}))
proc = None
def start():
    global proc
    proc = subprocess.Popen([sys.executable, "-I", str(RECV / "r.pyw"), "--nogui"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try: socket.create_connection(("127.0.0.1", PORT), 0.2).close(); return
        except OSError: time.sleep(0.1)
    raise SystemExit("server did not start")
def stop(): proc.terminate(); proc.wait()
def sha(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def fetch(name, mode, mb, delete=False, port=PORT, rate=0.0, fail_at=None, short=False):
    FAKE.update(size=mb * 1024 * 1024 + 4321, rate=rate, fail_at=fail_at, short=short, sha="", max_buffered=0)
    return json.loads(api.save(str(DATA), "http://x", "rec1", str(PHONE / name), True, mode, "127.0.0.1", str(port), TOKEN, delete))
ok = True
def check(label, cond, extra=""):
    global ok; ok &= bool(cond); print(("PASS " if cond else "FAIL ") + label, extra if not cond else "", flush=True)
def leftovers(): return sorted(p.name for p in DEST.iterdir() if p.name.endswith(".part"))
def proxy(listen_port, cut_after=None, rate=None):
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); srv.bind(("127.0.0.1", listen_port)); srv.listen()
    state = {"first": True}
    def pump(src, dst, limit, rate):
        n = 0
        try:
            while True:
                data = src.recv(65536)
                if not data: break
                if limit is not None and n + len(data) > limit: dst.sendall(data[:limit - n]); break
                dst.sendall(data); n += len(data)
                if rate: time.sleep(len(data) / rate)
        except OSError: pass
        for s in (src, dst):
            try: s.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            try: s.close()
            except OSError: pass
    def loop():
        while True:
            c, _ = srv.accept(); u = socket.create_connection(("127.0.0.1", PORT))
            limit = cut_after if state["first"] else None; state["first"] = False
            threading.Thread(target=pump, args=(c, u, limit, rate), daemon=True).start()
            threading.Thread(target=pump, args=(u, c, None, None), daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()

start()
r = fetch("plain.ts", "", 3); check("mode off: saved on phone only", r["ok"] and r["pc"] is None and (PHONE / "plain.ts").is_file() and sha(PHONE / "plain.ts") == FAKE["sha"] and not (DEST / "plain.ts").exists(), r)

r = fetch("tee.ts", "tee", 20, rate=40e6); check("tee: ok", r["ok"] and r["pc"]["sent"] and not r["pc"]["deleted"], r)
check("tee: phone and PC identical to source", sha(PHONE / "tee.ts") == FAKE["sha"] == sha(DEST / "tee.ts"))
check("tee: sidecar on both", (PHONE / "tee.ts.diga.json").is_file() and (DEST / "tee.ts.diga.json").read_bytes() == (PHONE / "tee.ts.diga.json").read_bytes())

r = fetch("teedel.ts", "tee", 12, delete=True, rate=40e6); check("tee+delete: ok", r["ok"] and r["pc"]["sent"] and r["pc"]["deleted"], r)
check("tee+delete: PC has it, phone copy removed", sha(DEST / "teedel.ts") == FAKE["sha"] and (DEST / "teedel.ts.diga.json").is_file() and not list(PHONE.glob("*teedel*")), list(PHONE.glob("*teedel*")))

r = fetch("direct.ts", "direct", 20, rate=40e6); check("direct: ok", r["ok"] and r["pc"]["sent"] and r["path"] == "", r)
check("direct: PC identical, nothing on phone", sha(DEST / "direct.ts") == FAKE["sha"] and (DEST / "direct.ts.diga.json").is_file() and not list(PHONE.glob("*direct*")) and not list((DATA / "pc_tmp").glob("*")))
check("no .part left on PC", leftovers() == [], leftovers())

proxy(18776, cut_after=6 * 1024 * 1024 + 555)
r = fetch("directcut.ts", "direct", 16, port=18776, rate=20e6); check("direct: connection cut mid-way -> resumed, identical", r["ok"] and sha(DEST / "directcut.ts") == FAKE["sha"], r)
proxy(18777, cut_after=5 * 1024 * 1024 + 99)
r = fetch("teecut.ts", "tee", 16, delete=True, port=18777, rate=20e6); check("tee: connection cut mid-way -> resumed, identical, deleted", r["ok"] and r["pc"]["deleted"] and sha(DEST / "teecut.ts") == FAKE["sha"], r)

proxy(18778, rate=4e6)  # PCへの回線が遅く、レコーダーのほうが速い
t = time.time(); r = fetch("slow.ts", "direct", 14, port=18778, rate=40e6)
check("direct: slow uplink -> completes, identical", r["ok"] and sha(DEST / "slow.ts") == FAKE["sha"], r)
check("direct: memory stays bounded by backpressure (max %.1f MB)" % (FAKE["max_buffered"] / 1e6), FAKE["max_buffered"] <= api._PC_DIRECT_BUFFER + 2 * 65536, FAKE["max_buffered"]); print("   took %.1fs" % (time.time() - t))

for mode in ("tee", "direct"):
    r = fetch(f"recfail_{mode}.ts", mode, 10, rate=20e6, fail_at=4 * 1024 * 1024)
    check(f"{mode}: recorder fails mid-way -> error, nothing kept anywhere", not r["ok"] and not list(PHONE.glob("*recfail*")) and not list(DEST.glob("*recfail*")), (r, list(DEST.glob("*recfail*"))))
    r = fetch(f"short_{mode}.ts", mode, 6, short=True)
    check(f"{mode}: short data -> error, nothing kept anywhere", not r["ok"] and not list(PHONE.glob("*short*")) and not list(DEST.glob("*short*")), (r, list(DEST.glob("*short*"))))

threading.Timer(0.6, lambda: (DATA / "cancel.request").write_text("cancel")).start()
r = fetch("cancel.ts", "direct", 30, rate=10e6); check("direct: cancel mid-fetch -> stopped, nothing kept", not r["ok"] and not list(DEST.glob("*cancel*")) and not (DATA / "cancel.request").exists(), (r, list(DEST.glob("*cancel*"))))

# PCが途中で落ちる
threading.Timer(0.7, stop).start()
r = fetch("pcdown_tee.ts", "tee", 20, delete=True, rate=10e6)
check("tee: PC goes down mid-way -> recording still saved on phone, not deleted", r["ok"] and not r["pc"]["sent"] and not r["pc"]["deleted"] and sha(PHONE / "pcdown_tee.ts") == FAKE["sha"], r)
src_sha = FAKE["sha"]; calls = FAKE["calls"]
for mode in ("tee", "direct"):
    r = fetch(f"unreach_{mode}.ts", mode, 3)
    check(f"{mode}: PC unreachable at start -> fails before fetching", not r["ok"] and "Tailscale" in r["error"]["message"] and not list(PHONE.glob("*unreach*")), r)
check("recorder was not contacted when PC unreachable", FAKE["calls"] == calls)
start()
part = DEST / "pcdown_tee.ts.part"; print("   PC kept partial: %s" % (part.stat().st_size if part.exists() else None))
r = json.loads(api.pc_send(str(DATA), "127.0.0.1", str(PORT), TOKEN, str(PHONE / "pcdown_tee.ts"))); check("tee: later manual send completes (resuming)", r["ok"] and sha(DEST / "pcdown_tee.ts") == src_sha, r)
threading.Timer(0.7, stop).start()
r = fetch("pcdown_direct.ts", "direct", 20, rate=10e6)
check("direct: PC goes down mid-way -> reported as failure, nothing on phone", not r["ok"] and not list(PHONE.glob("*pcdown_direct*")) and not (DEST / "pcdown_direct.ts").exists(), r)
start(); os.rename(DEST, WORK / "away")
r = fetch("nohdd.ts", "tee", 3); check("HDD missing -> fails before fetching", not r["ok"] and "外付けHDD" in r["error"]["message"] and not list(PHONE.glob("*nohdd*")), r)
os.rename(WORK / "away", DEST); stop()
print("leftover .part on PC:", leftovers())
print("ALL PASS" if ok else "SOME FAILED")

# ---- 記録とCSV
import csv as _csv
scan = json.loads(api.scan_saved(str(DATA), str(PHONE)))
names_phone = {r["name"]: r for r in scan["rows"]}; names_sent = {r["name"] for r in scan["sent_rows"]}
ok2 = True
def check2(label, cond, extra=""):
    global ok2; ok2 &= bool(cond); print(("PASS " if cond else "FAIL ") + label, extra if not cond else "", flush=True)
check2("scan: phone files flagged pc_sent correctly", names_phone["tee.ts"]["pc_sent"] and not names_phone["plain.ts"]["pc_sent"] and names_phone["pcdown_tee.ts"]["pc_sent"], names_phone)
check2("scan: deleted/direct recordings listed as sent-only", {"teedel.ts", "direct.ts", "directcut.ts", "teecut.ts", "slow.ts"} <= names_sent and "plain.ts" not in names_sent and "pcdown_direct.ts" not in names_sent, names_sent)
r = json.loads(api.export_csv(str(DATA), str(PHONE), str(WORK / "out.csv")))
rows = list(_csv.DictReader(open(WORK / "out.csv", encoding="utf-8-sig")))
by = {r_["ファイル名"]: r_ for r_ in rows}
check2("csv: written", r["ok"] and r["count"] == len(rows) == len(names_phone) + len(names_sent), r)
check2("csv: direct recording row", by["direct.ts"]["スマホにある"] == "いいえ" and by["direct.ts"]["自宅PCへ送信済み"] == "はい" and by["direct.ts"]["タイトル"] == "テスト番組" and by["direct.ts"]["PC送信日時"], by["direct.ts"])
check2("csv: phone-only row", by["plain.ts"]["スマホにある"] == "はい" and by["plain.ts"]["自宅PCへ送信済み"] == "いいえ", by["plain.ts"])
check2("csv: failed recordings not listed", not any("recfail" in n or "short" in n or "unreach" in n for n in by))

# ---- CSV: 数式として扱われる文字で始まる値を無害化
api._history_add(DATA, event="send", name="=evil.ts", title="=HYPERLINK(1)", date="", channel="+ch", duration="", size=5, recording_id="@id", pc=True)
api.export_csv(str(DATA), str(PHONE), str(WORK / "out2.csv")); row = [r_ for r_ in _csv.DictReader(open(WORK / "out2.csv", encoding="utf-8-sig")) if "evil" in r_["ファイル名"]][0]
check2("csv: formula-like cells are neutralised", row["タイトル"] == "'=HYPERLINK(1)" and row["チャンネル"] == "'+ch" and row["録画ID"] == "'@id" and row["ファイル名"] == "'=evil.ts", row)

# ---- 鍵の読み込み: だめなファイルでは今の鍵を壊さない
good = "PYDTCPIP_CERTIFICATE=aabb\nPYDTCPIP_PRIVATE_KEY=ccdd\n"; keyfile = DATA / "pydtcpip" / "credentials.env"
r = json.loads(api.import_credentials(str(DATA), good)); check2("credentials: valid file accepted", r["ok"] and keyfile.read_text(encoding="utf-8") == good, r)
r = json.loads(api.import_credentials(str(DATA), "PYDTCPIP_CERTIFICATE=zz\nSECRETVALUE"))
check2("credentials: invalid file rejected, existing key kept", not r["ok"] and r["kept_existing"] and keyfile.read_text(encoding="utf-8") == good, r)
check2("credentials: no temp file left, nothing secret in message or log", not (DATA / "pydtcpip" / "credentials.env.new").exists() and "secret-looking" not in json.dumps(r) and "SECRETVALUE" not in json.dumps(r) and "secret-looking" not in (DATA / "diga-mobile.log").read_text(encoding="utf-8"), r)
r = json.loads(api.import_credentials(str(DATA), "x" * 70000)); check2("credentials: oversized input rejected", not r["ok"] and keyfile.read_text(encoding="utf-8") == good)

# ---- 取得前のスマホ空き容量確認
real_shutil = api.shutil; calls_before = FAKE["calls"]
api.shutil = types.SimpleNamespace(disk_usage=lambda p: types.SimpleNamespace(free=1024 * 1024, total=1, used=1))
r = fetch("nospace.ts", "", 8); check2("phone full: refused before fetching", not r["ok"] and "スマホの空き容量" in r["error"]["message"] and FAKE["calls"] == calls_before and not list(PHONE.glob("*nospace*")), r)
start(); r = fetch("nospace_direct.ts", "direct", 3); stop()
check2("phone full: direct mode is not blocked by phone space", r["ok"], r)
api.shutil = real_shutil

# ---- 保存済みの削除
outside = WORK / "outside.ts"; outside.write_bytes(b"keep"); victim = PHONE / "tee.ts"; size = victim.stat().st_size
r = json.loads(api.delete_saved(str(DATA), str(PHONE), json.dumps([str(victim), str(outside), str(PHONE / ".." / "outside.ts"), str(PHONE / "tee.ts.diga.json"), str(PHONE / "missing.ts")])))
check2("delete: removes recording and its sidecar only", r["ok"] and r["deleted"] == 1 and r["freed"] == size and not victim.exists() and not (PHONE / "tee.ts.diga.json").exists(), r)
check2("delete: files outside the recordings folder are untouched", outside.read_bytes() == b"keep" and len(r["skipped"]) == 4, r)
scan = json.loads(api.scan_saved(str(DATA), str(PHONE))); check2("delete: sent recording moves to the sent-only list", "tee.ts" in {x["name"] for x in scan["sent_rows"]} and "tee.ts" not in {x["name"] for x in scan["rows"]})

# ---- 選んだ保存先フォルダへの直接保存(画面側の役を、ここでは普通のファイル操作でまねる)
SAF = WORK / "usb_hdd"; SAF.mkdir()
def closed(fd):
    try: os.fstat(fd); return False
    except OSError: return True
def fetch_fd(name, mode, mb, delete=False, **kw):
    part = SAF / (name + ".part"); part.write_bytes(b"")
    wfd = os.open(part, os.O_WRONLY); rfd = os.open(part, os.O_RDONLY)
    FAKE.update(size=mb * 1024 * 1024 + 4321, rate=kw.get("rate", 0.0), fail_at=kw.get("fail_at"), short=False, sha="", max_buffered=0)
    r = json.loads(api.save(str(DATA), "http://x", "rec1", name, True, mode, "127.0.0.1", str(PORT), TOKEN, delete, wfd, rfd))
    if r["ok"]: os.rename(part, SAF / name)          # 画面側: 確定時に名前を変える
    else: part.unlink()                               # 画面側: 失敗したら消す
    return r, wfd, rfd
r, wfd, rfd = fetch_fd("fd_plain.ts", "", 6)
check2("folder save: ok, content identical", r["ok"] and r["path"] == "" and r["name"] == "fd_plain.ts" and sha(SAF / "fd_plain.ts") == FAKE["sha"], r)
check2("folder save: sidecar text returned for the screen side to write", json.loads(r["sidecar_text"])["title"] == "テスト番組" and not list((DATA / "pc_tmp").glob("*")))
check2("folder save: descriptors closed, nothing written to the app folder", closed(wfd) and closed(rfd) and not list(PHONE.glob("*fd_plain*")))
check2("folder save: TS check ran on the read-back", isinstance(r["verification"], list) and len(r["verification"]) >= 1, r["verification"])
start()
r, wfd, rfd = fetch_fd("fd_tee.ts", "tee", 14, delete=True, rate=30e6)
check2("folder save + send: PC copy identical, file kept for the screen side to delete", r["ok"] and r["pc"]["sent"] and not r["pc"]["deleted"] and sha(SAF / "fd_tee.ts") == FAKE["sha"] == sha(DEST / "fd_tee.ts") and (DEST / "fd_tee.ts.diga.json").is_file(), r)
check2("folder save + send: descriptors closed", closed(wfd) and closed(rfd))
r, wfd, rfd = fetch_fd("fd_fail.ts", "tee", 8, rate=20e6, fail_at=3 * 1024 * 1024)
check2("folder save: recorder failure -> error, descriptors closed, PC partial removed", not r["ok"] and closed(wfd) and closed(rfd) and not list(DEST.glob("*fd_fail*")), (r, list(DEST.glob("*fd_fail*"))))
# あとから送る(記述子から読む)
fd = os.open(SAF / "fd_plain.ts", os.O_RDONLY)
r = json.loads(api.pc_send(str(DATA), "127.0.0.1", str(PORT), TOKEN, "", fd, "fd_plain.ts", '{"title":"あとから"}'))
check2("send from folder by descriptor", r["ok"] and sha(DEST / "fd_plain.ts") == sha(SAF / "fd_plain.ts") and (DEST / "fd_plain.ts.diga.json").read_text(encoding="utf-8") == '{"title":"あとから"}' and closed(fd), r)
stop()
# 一覧: 画面側が渡すフォルダの中身と、記録を突き合わせる
listing = [{"name": "fd_plain.ts", "size": (SAF / "fd_plain.ts").stat().st_size, "modified": 1, "uri": "content://x/1"},
           {"name": "fd_plain.ts.diga.json", "size": 10, "uri": "content://x/2"},
           {"name": "old_from_other_install.ts", "size": 5, "uri": "content://x/3", "sidecar": '{"title":"昔の録画","date":"2020-01-01"}'}]
scan = json.loads(api.scan_saved(str(DATA), str(PHONE), json.dumps(listing))); by_name = {x["name"]: x for x in scan["rows"]}
check2("list: folder items appear with uri, history fills in details", by_name["fd_plain.ts"]["uri"] == "content://x/1" and by_name["fd_plain.ts"]["title"] == "あとから" and by_name["fd_plain.ts"]["date"] == "2026-12-05" and by_name["fd_plain.ts"]["pc_sent"] and "fd_plain.ts.diga.json" not in by_name, by_name.get("fd_plain.ts"))
check2("list: unknown file uses its own programme info", by_name["old_from_other_install.ts"]["title"] == "昔の録画" and by_name["old_from_other_install.ts"]["date"] == "2020-01-01")
check2("list: names known to history", "fd_plain.ts" in json.loads(api.history_names(str(DATA))) and "old_from_other_install.ts" not in json.loads(api.history_names(str(DATA))))
check2("list: recording deleted from the folder after sending shows as sent-only", "fd_tee.ts" in {x["name"] for x in scan["sent_rows"]})
api.export_csv(str(DATA), str(PHONE), str(WORK / "out3.csv"), json.dumps(listing)); crow = [x for x in _csv.DictReader(open(WORK / "out3.csv", encoding="utf-8-sig")) if x["ファイル名"] == "fd_plain.ts"][0]
check2("csv: folder items included", crow["スマホにある"] == "はい" and crow["パス"] == "保存先フォルダ", crow)
print("HISTORY PASS" if ok2 else "HISTORY FAILED")
shutil.rmtree(WORK, ignore_errors=True)
sys.exit(0 if (ok and ok2) else 1)
