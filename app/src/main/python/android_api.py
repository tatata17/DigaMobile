"""Android bridge for the DIGA mobile client. Stream-only: never invokes GET Move."""
from __future__ import annotations

import asyncio
import csv
import json
import logging
import logging.handlers
import os
import re
import threading
import time
import traceback
from pathlib import Path
from typing import Any

# Android wheels of cryptography ship without OpenSSL's legacy provider; only AES is used here.
os.environ.setdefault("CRYPTOGRAPHY_OPENSSL_NO_LEGACY", "1")

from pydtcpip import Container, DLNAClient, DTCPClient, Recording
from pydtcpip.errors import DTCPError
from pydtcpip.events import MediaInfoReceived, TransferProgressed, TransferStarted
from pydtcpip.operations import ResourceSelectionError, select_resource
from pydtcpip.sinks import FileSink
from pydtcpip.store import DeviceStore


_LOG = logging.getLogger("diga_mobile")
_CANCEL_NAME = "cancel.request"
_PROGRESS_NAME = "transfer_progress.json"


def _paths(data_dir: str) -> tuple[Path, Path]:
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    log_path = root / "diga-mobile.log"
    if not _LOG.handlers:
        handler = logging.handlers.RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        _LOG.addHandler(handler)
        _LOG.setLevel(logging.INFO)
    return root, log_path


def _result(ok: bool, **kwargs: Any) -> str:
    return json.dumps({"ok": ok, **kwargs}, ensure_ascii=False, default=str)


def _safe_error(ex: BaseException) -> dict[str, str]:
    return {"type": type(ex).__name__, "message": str(ex)[:1200], "traceback": traceback.format_exc()[-12000:]}


def _recording_entry(rec: Recording) -> dict[str, Any]:
    original = None
    try:
        original = rec.original_resource
    except Exception:
        pass
    size = None
    duration = rec.duration
    if original is not None:
        size = getattr(original, "cleartext_size", None) or getattr(original, "size", None)
        duration = duration or getattr(original, "duration", None)
    if size is None and rec.resources:
        sizes = [getattr(r, "cleartext_size", None) or getattr(r, "size", None) or 0 for r in rec.resources]
        size = max(sizes) if sizes else None
        duration = duration or getattr(rec.resources[0], "duration", None)
    copies = None
    try:
        pv = rec.protection.remaining_copy_count
        if pv.status == "known":
            copies = pv.value
    except Exception:
        pass
    quality = None
    if original is None and rec.resources:
        eligible = []
        for resource in rec.resources:
            protocol = getattr(resource, "protocol_info", None)
            variant = getattr(resource, "variant", None)
            if getattr(protocol, "is_dtcp", None) is False or (variant is not None and getattr(variant, "is_move_only", False)):
                continue
            eligible.append(resource)
        if eligible:
            best = max(eligible, key=lambda r: getattr(r, "cleartext_size", None) or getattr(r, "size", None) or 0)
            resolution = getattr(best, "resolution", None)
            bitrate = getattr(best, "bitrate", None)
            if resolution and "x" in str(resolution):
                height = str(resolution).rsplit("x", 1)[-1].strip()
                if height.isdigit(): quality = f"{height}p"
            if quality is None and bitrate: quality = f"{bitrate * 8 / 1_000_000:.0f}Mbps"
    return {
        "kind": "recording", "id": rec.id, "title": rec.title, "date": rec.date,
        "duration": duration, "channel": rec.channel_name, "size": size,
        "copies": copies, "original": original is not None,
        "quality": quality, "resource_count": len(rec.resources),
    }


def _choose_resource(recording: Recording):
    try:
        target = select_resource(recording)
        return target, recording.resources.index(target) + 1, False
    except ResourceSelectionError:
        candidates = []
        for i, resource in enumerate(recording.resources):
            protocol = getattr(resource, "protocol_info", None)
            variant = getattr(resource, "variant", None)
            if getattr(protocol, "is_dtcp", None) is False:
                continue
            if variant is not None and getattr(variant, "is_move_only", False):
                continue
            candidates.append((i + 1, resource))
        if not candidates:
            raise
        index, target = max(candidates, key=lambda pair: getattr(pair[1], "cleartext_size", None) or getattr(pair[1], "size", None) or 0)
        return target, index, True


def discover(data_dir: str) -> str:
    root, _ = _paths(data_dir)
    _LOG.info("stage=discover start")
    try:
        async def run():
            async with DLNAClient(timeout=12.0) as dlna:
                servers = await dlna.discover(timeout=5.0)
                return [{"name": s.description.friendly_name, "manufacturer": s.description.manufacturer,
                         "model": s.description.model_name, "location": s.description.location,
                         "profile": s.profile.name, "unverified": bool(s.profile.is_unverified)} for s in servers]
        rows = asyncio.run(run())
        _LOG.info("stage=discover complete count=%d", len(rows))
        return _result(True, servers=rows)
    except Exception as ex:
        _LOG.exception("stage=discover failed")
        return _result(False, error=_safe_error(ex))


def browse(data_dir: str, location: str, object_id: str) -> str:
    _paths(data_dir)
    _LOG.info("stage=browse start object_id=%s", object_id)
    try:
        async def run():
            async with DLNAClient(timeout=15.0) as dlna:
                server = await dlna.get_server(location)
                last = None
                for attempt in range(3):
                    try:
                        objects = await server.browse_all(object_id)
                        break
                    except Exception as ex:
                        last = ex
                        if attempt < 2:
                            await asyncio.sleep(2)
                else:
                    raise RuntimeError(str(last))
                rows = []
                for obj in objects:
                    if isinstance(obj, Container):
                        rows.append({"kind": "container", "id": obj.id, "title": obj.title,
                                     "child_count": obj.child_count})
                    elif isinstance(obj, Recording):
                        rows.append(_recording_entry(obj))
                return rows
        rows = asyncio.run(run())
        _LOG.info("stage=browse complete count=%d", len(rows))
        return _result(True, entries=rows)
    except Exception as ex:
        _LOG.exception("stage=browse failed")
        return _result(False, error=_safe_error(ex))


def _detect_ts_layout(fh, size):
    head = fh.read(1 << 16)
    if len(head) < 188 * 8:
        return None
    for packet_size in (188, 192):
        for base in range(packet_size):
            if base + packet_size * 7 >= len(head):
                break
            if not all(head[base + packet_size * k] == 0x47 for k in range(8)):
                continue
            mid = size // 2
            mid -= (mid - base) % packet_size
            fh.seek(mid)
            probe = fh.read(packet_size * 4)
            n = len(probe) // packet_size
            if n >= 2 and all(probe[packet_size * k] == 0x47 for k in range(n)):
                return packet_size, base
    return None


def _verify_ts(path: Path, expected_seconds: float | None) -> list[str]:
    size = path.stat().st_size
    packets = sync_errors = tei_errors = cc_errors = 0
    last_cc = {}
    first_pcr = last_pcr = None
    with path.open("rb") as fh:
        layout = _detect_ts_layout(fh, size)
        if layout is None:
            return ["検証: TSの形式を判定できませんでした（検証をスキップしました）"]
        packet_size, sync_offset = layout
        fh.seek(sync_offset)
        while True:
            buf = fh.read(packet_size * 8192)
            if not buf:
                break
            count = len(buf) // packet_size
            for i in range(count):
                off = i * packet_size
                if buf[off] != 0x47:
                    sync_errors += 1
                    continue
                packets += 1
                tei = buf[off + 1] & 0x80
                pid = ((buf[off + 1] & 0x1F) << 8) | buf[off + 2]
                afc = (buf[off + 3] >> 4) & 0x03
                cc = buf[off + 3] & 0x0F
                if tei:
                    tei_errors += 1
                if pid != 0x1FFF:
                    if afc in (2, 3) and buf[off + 4] >= 1 and (buf[off + 5] & 0x80):
                        last_cc.pop(pid, None)
                    if afc in (1, 3):
                        prev = last_cc.get(pid)
                        if prev is not None and cc != (prev + 1) & 0x0F and cc != prev:
                            cc_errors += 1
                        last_cc[pid] = cc
                    if afc in (2, 3) and buf[off + 4] >= 7 and (buf[off + 5] & 0x10):
                        base = ((buf[off + 6] << 25) | (buf[off + 7] << 17) | (buf[off + 8] << 9)
                                | (buf[off + 9] << 1) | (buf[off + 10] >> 7))
                        if first_pcr is None:
                            first_pcr = base
                        last_pcr = base
    problems = []
    if sync_errors: problems.append(f"同期バイト異常 {sync_errors} 件")
    if tei_errors: problems.append(f"エラーパケット {tei_errors} 件")
    if cc_errors: problems.append(f"パケット欠落の疑い {cc_errors} 件")
    duration = (last_pcr - first_pcr) / 90000.0 if first_pcr is not None and last_pcr is not None and last_pcr > first_pcr else None
    if duration is not None and expected_seconds:
        if abs(duration - expected_seconds) > max(15.0, expected_seconds * 0.05):
            problems.append(f"長さが合いません (取得 {duration / 60:.0f} 分 / 番組 {expected_seconds / 60:.0f} 分)")
    if problems:
        return ["検証: " + "、".join(problems) + " — ファイルは保存してあります"]
    if duration is not None:
        return [f"検証OK: 長さ {int(duration) // 60} 分 {int(duration) % 60} 秒 / 欠落なし ({packets} パケット)"]
    return [f"検証: 欠落なし ({packets} パケット)。長さは判定できませんでした"]


async def _stream_save(client: DTCPClient, target, destination: Path, data_dir: Path) -> int:
    if destination.exists():
        raise FileExistsError(f"保存先に同じ名前のファイルがあります: {destination.name}")
    sink = FileSink(destination)
    sink.pending_path.unlink(missing_ok=True)
    expected = getattr(target, "cleartext_size", None)
    cap = expected * 3 + 256 * 1024 * 1024 if expected else None
    total = expected or getattr(target, "size", None)
    progress_path = data_dir / _PROGRESS_NAME
    state = {"last": 0.0, "written": 0}

    async def on_event(event):
        nonlocal total
        if isinstance(event, MediaInfoReceived) and event.method == "GET":
            media = event.media_info
            chunked = any(n.lower() == "transfer-encoding" and "chunked" in v.lower() for n, v in media.headers.items())
            if expected is None and media.content_length is None and not chunked:
                raise DTCPError("機器から受信完了を判断する情報が返されませんでした")
        if isinstance(event, TransferStarted):
            total = event.total_content_bytes or total
        if isinstance(event, TransferProgressed):
            now = time.monotonic()
            if now - state["last"] >= 0.4 or (total and event.written_bytes >= total):
                state["last"] = now
                progress_path.write_text(json.dumps({"written": event.written_bytes, "total": total}), encoding="utf-8")

    async def write_cb(chunk: bytes):
        if (data_dir / _CANCEL_NAME).exists():
            raise asyncio.CancelledError("ユーザー操作で中断されました")
        state["written"] += len(chunk)
        if cap is not None and state["written"] > cap:
            raise DTCPError("機器の申告サイズを大きく超えたため中止しました")
        await sink.write(chunk)

    try:
        written = await client.stream(target, write_cb, on_event=on_event)
        if written == 0 or (expected is not None and written < expected):
            raise DTCPError("受信データが機器の申告サイズより短く、録画全体を取得できていない可能性があります")
        await sink.persist()
    except BaseException:
        await sink.discard()
        raise
    task = asyncio.create_task(sink.commit())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
    return written


def save(data_dir: str, location: str, recording_id: str, output_path: str, write_sidecar: bool = True) -> str:
    root, _ = _paths(data_dir)
    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    (root / _CANCEL_NAME).unlink(missing_ok=True)
    (root / _PROGRESS_NAME).write_text(json.dumps({"written": 0, "total": None}), encoding="utf-8")
    _LOG.info("stage=save start recording_id=%s", recording_id)
    try:
        async def run():
            store = DeviceStore(root / "pydtcpip")
            credentials = store.load_credentials()
            async with DLNAClient(timeout=30.0) as dlna:
                server = await dlna.get_server(location)
                recording = await server.get_metadata(recording_id)
                if not isinstance(recording, Recording):
                    raise RuntimeError("指定されたIDは録画ではありません")
                target, resource_index, fallback = _choose_resource(recording)
                async with DTCPClient(credentials, srm=store.load_srm(), on_srm_update=store.save_srm) as client:
                    written = await _stream_save(client, target, destination, root)
                return recording, resource_index, fallback, written
        recording, resource_index, fallback, written = asyncio.run(run())
        expected = None
        try:
            raw = getattr(recording, "duration", None)
            if raw and ":" in str(raw):
                parts = [float(x) for x in str(raw).split(":")]
                expected = sum(v * (60 ** i) for i, v in enumerate(reversed(parts)))
        except Exception:
            pass
        report = _verify_ts(destination, expected)
        if write_sidecar:
            sidecar = {
                "schema": 1, "title": recording.title, "program_name": recording.title,
                "date": recording.date, "broadcast_date": recording.date,
                "duration": recording.duration, "channel": recording.channel_name,
                "recording_id": recording.id, "resource_index": resource_index,
                "fallback_resource": fallback, "saved_bytes": written,
                "verification": report, "source_location": location,
            }
            destination.with_suffix(destination.suffix + ".diga.json").write_text(
                json.dumps(sidecar, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        _LOG.info("stage=save complete bytes=%d resource=%d fallback=%s", written, resource_index, fallback)
        (root / _PROGRESS_NAME).write_text(json.dumps({"written": written, "total": written, "done": True}), encoding="utf-8")
        return _result(True, path=str(destination), written=written, resource_index=resource_index,
                       fallback=fallback, verification=report, title=recording.title)
    except BaseException as ex:
        _LOG.exception("stage=save failed")
        return _result(False, error=_safe_error(ex))
    finally:
        (root / _CANCEL_NAME).unlink(missing_ok=True)


def cancel(data_dir: str) -> str:
    root, _ = _paths(data_dir)
    (root / _CANCEL_NAME).write_text("cancel", encoding="ascii")
    _LOG.warning("stage=cancel requested")
    return _result(True)


def progress(data_dir: str) -> str:
    root, _ = _paths(data_dir)
    p = root / _PROGRESS_NAME
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return json.dumps({"written": 0, "total": None})


def scan_saved(data_dir: str, recordings_dir: str) -> str:
    root, _ = _paths(data_dir)
    folder = Path(recordings_dir)
    rows = []
    for path in sorted(folder.rglob("*.ts"), key=lambda p: (p.parent.as_posix(), p.name)):
        side = Path(str(path) + ".diga.json")
        metadata = {}
        if side.is_file():
            try:
                metadata = json.loads(side.read_text(encoding="utf-8"))
            except Exception:
                _LOG.exception("stage=scan sidecar parse failed path=%s", side.name)
        stat = path.stat()
        title = metadata.get("program_name") or metadata.get("title") or path.stem
        date = metadata.get("broadcast_date") or metadata.get("date") or ""
        rows.append({"path": str(path), "name": path.name, "title": title,
                     "date": date, "duration": metadata.get("duration", ""),
                     "channel": metadata.get("channel", ""), "size": stat.st_size,
                     "modified": stat.st_mtime, "recording_id": metadata.get("recording_id", ""),
                     "verification": metadata.get("verification", [])})
    rows.sort(key=lambda r: (str(r.get("date") or ""), str(r.get("title") or "")))
    _LOG.info("stage=scan complete count=%d", len(rows))
    return _result(True, rows=rows)


def export_csv(data_dir: str, recordings_dir: str, csv_path: str) -> str:
    response = json.loads(scan_saved(data_dir, recordings_dir))
    if not response.get("ok"):
        return _result(False, error=response.get("error"))
    rows = response["rows"]
    try:
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["タイトル", "放送日", "チャンネル", "サイズ (GB)", "サイズ (バイト)", "ファイル名", "パス", "録画ID"])
            for row in rows:
                size = row.get("size") or 0
                writer.writerow([row.get("title", ""), row.get("date", ""), row.get("channel", ""),
                                 f"{size / (1024 ** 3):.2f}", size, row.get("name", ""), row.get("path", ""),
                                 row.get("recording_id", "")])
        _LOG.info("stage=csv export count=%d", len(rows))
        return _result(True, path=csv_path, count=len(rows))
    except Exception as ex:
        _LOG.exception("stage=csv failed")
        return _result(False, error=_safe_error(ex))


def log_path(data_dir: str) -> str:
    _, path = _paths(data_dir)
    return str(path)


def self_test(data_dir: str) -> str:
    root, _ = _paths(data_dir)
    checks = {"python": __import__("sys").version, "pydtcpip": True,
              "credentials": (root / "pydtcpip" / "credentials.env").is_file(),
              "srm": (root / "pydtcpip" / "srm.bin").is_file()}
    try:
        import cryptography, aiohttp, ecdsa, pydantic
        checks["libraries"] = {"cryptography": cryptography.__version__, "aiohttp": aiohttp.__version__,
                               "ecdsa": ecdsa.__version__, "pydantic": pydantic.__version__}
    except Exception as ex:
        return _result(False, checks=checks, error=_safe_error(ex))
    return _result(True, checks=checks)


# ---------------------------------------------------------------- 自宅PCへの送信
# pc_receiver/diga_pc_receiver.pyw が相手。Tailscale経由のHTTPで、途中から再開できる形で送る。

_PC_CHUNK = 2 * 1024 * 1024
_PC_MAX_RETRIES = 8


class _PcError(Exception):
    pass


class _PcCancelled(Exception):
    pass


def _pc_port(port: str) -> int:
    try:
        value = int(str(port).strip())
    except ValueError:
        raise _PcError("ポート番号が数字ではありません") from None
    if not (1 <= value <= 65535):
        raise _PcError("ポート番号が範囲外です")
    return value


class _PcLink:
    """PC受信ソフトとの接続。切れたら次の要求で自動的につなぎ直す."""

    def __init__(self, host: str, port: str, token: str):
        self.host, self.port, self.token = host.strip(), _pc_port(port), token.strip()
        if not self.host:
            raise _PcError("PCのアドレスが設定されていません")
        self.conn = None

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def request(self, method: str, path: str, params: dict[str, Any], body: bytes = b"", timeout: float = 60.0) -> dict[str, Any]:
        import http.client
        from urllib.parse import urlencode
        if self.conn is None:
            self.conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            self.conn.timeout = timeout
            if self.conn.sock is not None:
                self.conn.sock.settimeout(timeout)
            headers = {"X-Diga-Token": self.token, "Content-Length": str(len(body))}
            self.conn.request(method, path + ("?" + urlencode(params) if params else ""), body=body, headers=headers)
            response = self.conn.getresponse()
            raw = response.read()
            if response.will_close:
                self.close()
        except BaseException:
            self.close()
            raise
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise _PcError(f"PCからの応答を読めません (HTTP {response.status})。アドレスとポートがPC受信ソフトのものか確認してください") from None
        payload["_status"] = response.status
        return payload


def _pc_check(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("ok"):
        return payload
    raise _PcError(str(payload.get("message") or payload.get("error") or f"HTTP {payload.get('_status')}"))


def _pc_network_message(ex: BaseException) -> str:
    return ("自宅PCに接続できません。スマホとPCの両方でTailscaleが接続中か、"
            f"PC受信ソフトが起動しているか確認してください ({type(ex).__name__}: {ex})")


def pc_ping(data_dir: str, host: str, port: str, token: str) -> str:
    import http.client
    _paths(data_dir)
    link = None
    try:
        link = _PcLink(host, port, token)
        state = _pc_check(link.request("GET", "/ping", {}, timeout=15.0))
        return _result(True, folder_ok=bool(state.get("folder_ok")), folder=state.get("folder", ""),
                       free=state.get("free", 0), message=state.get("message", ""))
    except (OSError, http.client.HTTPException) as ex:
        _LOG.warning("stage=pc_ping network error %s", type(ex).__name__)
        return _result(False, error={"type": "接続エラー", "message": _pc_network_message(ex), "traceback": ""})
    except Exception as ex:
        return _result(False, error=_safe_error(ex))
    finally:
        if link is not None:
            link.close()


def _pc_wait(root: Path, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if (root / _CANCEL_NAME).exists():
            raise _PcCancelled("ユーザー操作で中断されました")
        time.sleep(0.25)


def _pc_send_one(link: _PcLink, root: Path, path: Path, base: int, grand_total: int) -> str:
    """1ファイルを送る。戻り値は 'sent' か 'already'."""
    import hashlib
    import http.client
    size = path.stat().st_size
    name = path.name
    progress_path = root / _PROGRESS_NAME
    last = 0.0

    def report(sent: int, force: bool = False) -> None:
        nonlocal last
        now = time.monotonic()
        if force or now - last >= 0.4:
            last = now
            progress_path.write_text(json.dumps({"written": base + sent, "total": grand_total}), encoding="utf-8")

    def query() -> dict[str, Any]:
        return _pc_check(link.request("GET", "/status", {"name": name, "size": size}, timeout=30.0))

    failures = 0
    offset = None
    with open(path, "rb") as fh:
        while True:
            if (root / _CANCEL_NAME).exists():
                raise _PcCancelled("ユーザー操作で中断されました")
            try:
                if offset is None:
                    state = query()
                    if state.get("done"):
                        report(size, force=True)
                        return "already"
                    if state.get("final_size") is not None:
                        raise _PcError(f"同じ名前でサイズの違うファイルがPC側に既にあります: {name}")
                    offset = int(state.get("received") or 0)
                    if offset > size:
                        _pc_check(link.request("POST", "/reset", {"name": name}, timeout=30.0))
                        offset = 0
                    if int(state.get("free") or 0) < (size - offset) + 64 * 1024 * 1024:
                        raise _PcError("PC側の保存先の空き容量が足りません")
                    report(offset, force=True)
                if offset >= size:
                    break
                fh.seek(offset)
                chunk = fh.read(_PC_CHUNK)
                if not chunk:
                    raise _PcError("送信中にスマホ側のファイルが短くなりました")
                reply = link.request("PUT", "/chunk", {"name": name, "offset": offset}, body=chunk, timeout=180.0)
                if reply.get("error") in ("offset_mismatch", "short_body"):
                    offset = None  # PC側の受信済みサイズを聞き直して続きから
                    continue
                offset = int(_pc_check(reply)["received"])
                failures = 0
                report(offset)
            except (OSError, http.client.HTTPException) as ex:
                failures += 1
                _LOG.warning("stage=pc_send network error attempt=%d %s", failures, type(ex).__name__)
                if failures > _PC_MAX_RETRIES:
                    raise _PcError(_pc_network_message(ex)) from None
                offset = None
                _pc_wait(root, min(2.0 ** failures, 30.0))
        link.close()  # 照合用の計算に時間がかかるので、いったん接続を閉じておく
        digest = hashlib.sha256()
        fh.seek(0)
        for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            if (root / _CANCEL_NAME).exists():
                raise _PcCancelled("ユーザー操作で中断されました")
            digest.update(block)
    report(size, force=True)
    for attempt in range(1, 4):
        try:
            _pc_check(link.request("POST", "/finish", {"name": name, "size": size, "sha256": digest.hexdigest()}, timeout=1800.0))
            return "sent"
        except (OSError, http.client.HTTPException) as ex:
            _LOG.warning("stage=pc_send finish network error attempt=%d %s", attempt, type(ex).__name__)
            if attempt == 3:
                raise _PcError(_pc_network_message(ex)) from None
            _pc_wait(root, 5.0 * attempt)
    return "sent"


def pc_send(data_dir: str, host: str, port: str, token: str, file_path: str) -> str:
    """保存済みTSと、あれば番組情報(.diga.json)を自宅PCへ送る。スマホ側のファイルは消さない."""
    root, _ = _paths(data_dir)
    source = Path(file_path)
    (root / _CANCEL_NAME).unlink(missing_ok=True)
    (root / _PROGRESS_NAME).write_text(json.dumps({"written": 0, "total": None}), encoding="utf-8")
    _LOG.info("stage=pc_send start name=%s", source.name)
    link = None
    try:
        if not source.is_file():
            raise _PcError(f"ファイルが見つかりません: {source.name}")
        files = [source]
        sidecar = Path(str(source) + ".diga.json")
        if sidecar.is_file():
            files.append(sidecar)
        grand_total = sum(f.stat().st_size for f in files)
        link = _PcLink(host, port, token)
        outcomes = []
        base = 0
        for f in files:
            outcomes.append(_pc_send_one(link, root, f, base, grand_total))
            base += f.stat().st_size
        (root / _PROGRESS_NAME).write_text(json.dumps({"written": grand_total, "total": grand_total, "done": True}), encoding="utf-8")
        _LOG.info("stage=pc_send complete name=%s bytes=%d outcome=%s", source.name, grand_total, outcomes[0])
        return _result(True, name=source.name, bytes=grand_total, already=outcomes[0] == "already")
    except _PcCancelled as ex:
        _LOG.warning("stage=pc_send cancelled")
        return _result(False, cancelled=True, error={"type": "中断", "message": str(ex), "traceback": ""})
    except _PcError as ex:
        _LOG.warning("stage=pc_send failed %s", ex)
        return _result(False, error={"type": "送信エラー", "message": str(ex), "traceback": ""})
    except BaseException as ex:
        _LOG.exception("stage=pc_send failed")
        return _result(False, error=_safe_error(ex))
    finally:
        if link is not None:
            link.close()
        (root / _CANCEL_NAME).unlink(missing_ok=True)
