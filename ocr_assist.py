"""FF14「查看持有情况」截图辅助录入核心模块（纯 Python 标准库，零第三方依赖）。

职责：
1. 管理本地无注册 `ff14-ocr-helper.exe` 常驻子进程（按需拉起、CREATE_NO_WINDOW、单次超时保护、空闲 60s 自动退出）；
2. 纯标准库读写 8-bit PNG 像素，非 PNG（JPEG / BMP 或特殊编码 PNG）调用 helper `to_png` 转临时 PNG 后处理；
3. 完整实现经 7 张真图（87 行 196/196）验证的三段式解析流水线：
   - 2.0x 整图定位表头、道具名、顶部总数、搜索范围行与位置列「区块」；
   - `probe` 像素探针识别新旧情报三态图标（白 ♦ / 绿 ✔ → fresh，红 ? → stale）；
   - 逐行局部中位底色采样 + 按字高 `clamp(36.8/rh, 2.0, 3.5)` 动态放大的行锚定画布二次精读；
   - NFKC 归一、`/` 右侧 HQ 旋涡图标混淆字符剥离、陆行鸟鞍囊免区块矛盾校验、右侧黑底悬停浮层隔离与提取；
4. 合成物品库匹配候选、角色雇员名字映射（防漏行/乱序错位）与前端默认勾选建议。
"""

from __future__ import annotations

import json
import os
import queue
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import zlib
from pathlib import Path
from typing import Callable

FIXED_ROWS = ["背包", "兵装库", "装备中", "陆行鸟鞍囊", "收藏柜", "投影台"]
FIXED_SET = set(FIXED_ROWS)
LEDGER_MAP = {"背包": "背包", "陆行鸟鞍囊": "鞍囊"}
SKIP_ROWS = {"兵装库", "装备中", "收藏柜", "投影台"}
RETAINER_SLOTS = [f"雇员{i}" for i in range(1, 11)]
OCR_ALLOWED_LOCATIONS = {"背包", "鞍囊", *RETAINER_SLOTS}
HQ_ICON_GLYPHS = set("6GgC©@eé")
OCR_UPLOAD_LIMIT = 20 * 1024 * 1024

DEFAULT_RPC_TIMEOUT = 15.0
DEFAULT_IDLE_TIMEOUT = 60.0


class OcrHelperError(Exception):
    """可向用户直接展示原因的本地 OCR 组件异常。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _UnsupportedPngVariant(Exception):
    """非标准 8-bit 非交错 PNG 子类型，交由 helper `to_png` 统一解码转写。"""


# --------------------------------------------------------------------------
# 图像头校验与纯标准库 PNG 编解码
# --------------------------------------------------------------------------

def detect_image_format(header: bytes) -> str | None:
    """根据前 16 字节文件头识别 PNG / JPEG / BMP。"""
    if len(header) >= 8 and header[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if len(header) >= 3 and header[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if len(header) >= 14 and header[:2] == b"BM":
        return "bmp"
    return None


def load_png_rgb(path: Path) -> tuple[int, int, list[bytearray]]:
    """纯标准库解码 8-bit 非交错 PNG 为每行 `width * 3` 的 RGB bytearray。"""
    data = path.read_bytes()
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("不是有效的 PNG 文件")

    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    palette: bytes = b""
    idat_chunks: list[bytes] = []

    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk_end = pos + 8 + length
        if chunk_end + 4 > len(data):
            raise ValueError("PNG 数据块不完整")
        chunk = data[pos + 8 : chunk_end]
        pos = chunk_end + 4
        if ctype == b"IHDR":
            if len(chunk) < 13:
                raise ValueError("PNG IHDR 损坏")
            width, height, bit_depth, color_type, _comp, _flt, interlace = struct.unpack(
                ">IIBBBBB", chunk[:13]
            )
        elif ctype == b"PLTE":
            palette = chunk
        elif ctype == b"IDAT":
            idat_chunks.append(chunk)
        elif ctype == b"IEND":
            break

    if width <= 0 or height <= 0 or width > 8192 or height > 8192:
        raise ValueError(f"PNG 尺寸超出支持范围：{width}x{height}")
    if interlace != 0 or bit_depth != 8 or color_type not in (0, 2, 3, 4, 6):
        raise _UnsupportedPngVariant(f"depth={bit_depth} color_type={color_type} interlace={interlace}")
    if color_type == 3 and not palette:
        raise _UnsupportedPngVariant("missing PLTE")

    bpp_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    bpp = bpp_map[color_type]
    stride = width * bpp
    raw = zlib.decompress(b"".join(idat_chunks))
    if len(raw) < height * (1 + stride):
        raise ValueError("PNG 像素解压长度不足")

    rows: list[bytearray] = []
    offset = 0
    prev = bytearray(stride)
    for _ in range(height):
        ftype = raw[offset]
        offset += 1
        cur = bytearray(raw[offset : offset + stride])
        offset += stride
        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                cur[i] = (cur[i] + cur[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                cur[i] = (cur[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = cur[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                cur[i] = (cur[i] + pr) & 0xFF
        elif ftype != 0:
            raise _UnsupportedPngVariant(f"filter={ftype}")
        rows.append(cur)
        prev = cur

    if color_type == 2:
        return width, height, rows

    rgb_rows: list[bytearray] = []
    for r in rows:
        out = bytearray(width * 3)
        if color_type == 6:
            for x in range(width):
                out[x * 3 : x * 3 + 3] = r[x * 4 : x * 4 + 3]
        elif color_type == 0:
            for x in range(width):
                v = r[x]
                out[x * 3] = out[x * 3 + 1] = out[x * 3 + 2] = v
        elif color_type == 4:
            for x in range(width):
                v = r[x * 2]
                out[x * 3] = out[x * 3 + 1] = out[x * 3 + 2] = v
        elif color_type == 3:
            pal_len = len(palette) // 3
            for x in range(width):
                idx = r[x]
                if idx < pal_len:
                    out[x * 3 : x * 3 + 3] = palette[idx * 3 : idx * 3 + 3]
        rgb_rows.append(out)
    return width, height, rgb_rows


def save_png_rgb(path: Path, width: int, height: int, rgb_rows: list[bytearray]) -> None:
    """将每行 `width * 3` 的 RGB bytearray 写成标准 8-bit PNG。"""
    def chunk(ctype: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = bytearray()
    for r in rgb_rows:
        raw.append(0)
        raw.extend(r)
    idat = zlib.compress(bytes(raw), level=6)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    )


# --------------------------------------------------------------------------
# OCR 组件路径探测与常驻进程池管理
# --------------------------------------------------------------------------

def find_helper_path(res_dir: Path, app_dir: Path) -> tuple[Path | None, list[Path]]:
    """按固定优先级探测 ff14-ocr-helper：
    1. 环境变量 FF14_OCR_HELPER（非空时独占生效，便于单测注入或显式覆盖）
    2. RES_DIR / "ocr" / "ff14-ocr-helper.exe"
    3. APP_DIR / "ocr" / "ff14-ocr-helper.exe"
    4. APP_DIR / "build" / "ocr" / "ff14-ocr-helper.exe"
    """
    env_override = os.environ.get("FF14_OCR_HELPER", "").strip()
    if env_override:
        target = Path(env_override).expanduser()
        return (target if target.is_file() else None), [target]

    candidates: list[Path] = []
    for cand in (
        res_dir / "ocr" / "ff14-ocr-helper.exe",
        app_dir / "ocr" / "ff14-ocr-helper.exe",
        app_dir / "build" / "ocr" / "ff14-ocr-helper.exe",
    ):
        if cand not in candidates:
            candidates.append(cand)
    for cand in candidates:
        if cand.is_file():
            return cand, candidates
    return None, candidates


def _helper_command(helper_path: Path) -> list[str]:
    if helper_path.suffix.lower() == ".py":
        return [sys.executable, "-u", str(helper_path)]
    return [str(helper_path)]


def _friendly_os_error(exc: OSError) -> str:
    winerr = getattr(exc, "winerror", None)
    if isinstance(exc, PermissionError) or winerr in (5, 193, 225, 1260):
        return (
            "OCR 组件启动被系统拦截或无执行权限（可能被 Windows SmartScreen 或安全软件拦截），"
            "请右键 ff14-ocr-helper.exe → 属性 → 勾选「解除锁定」后重试"
        )
    return f"OCR 组件无法启动：{exc}"


def _friendly_rpc_error(code: str, raw_msg: str) -> str:
    if code == "language_unavailable":
        return (
            "系统未安装「简体中文」光学字符识别（OCR）功能。"
            "请在 Windows 设置 → 时间和语言 → 语言和区域 → 简体中文（选项）中安装「光学字符识别」"
        )
    if code == "too_large":
        return "截图文件体积或尺寸超出上限"
    if code == "bad_request":
        return f"截图无法解码或格式无效（{raw_msg}）"
    if code == "file_not_found":
        return "临时截图文件读取失败，请重试"
    return f"OCR 组件处理失败：{raw_msg}"


class OcrHelperManager:
    """线程安全的常驻 helper 进程管理器（单锁串行 RPC + 超时强杀 + 空闲自动回收）。"""

    def __init__(
        self,
        rpc_timeout: float = DEFAULT_RPC_TIMEOUT,
        idle_timeout: float = DEFAULT_IDLE_TIMEOUT,
    ) -> None:
        self.rpc_timeout = rpc_timeout
        self.idle_timeout = idle_timeout
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._proc_path: Path | None = None
        self._out_queue: queue.Queue[str | None] | None = None
        self._idle_timer: threading.Timer | None = None
        self._last_used: float = 0.0
        self._req_seq: int = 0
        self._mock_handler: Callable[[dict], dict] | None = None

    def set_mock_handler(self, handler: Callable[[dict], dict] | None) -> None:
        """仅供单元测试注入内存 RPC 替身。"""
        with self._lock:
            self._shutdown_locked()
            self._mock_handler = handler

    def close(self) -> None:
        with self._lock:
            self._shutdown_locked()

    def _cancel_timer_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _arm_idle_timer_locked(self) -> None:
        self._cancel_timer_locked()
        if self._proc is None or self.idle_timeout <= 0:
            return
        timer = threading.Timer(self.idle_timeout, self._on_idle_timeout)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _on_idle_timeout(self) -> None:
        with self._lock:
            if self._proc is None:
                return
            if time.monotonic() - self._last_used < self.idle_timeout - 0.05:
                self._arm_idle_timer_locked()
                return
            self._shutdown_locked()

    def _shutdown_locked(self) -> None:
        self._cancel_timer_locked()
        proc = self._proc
        self._proc = None
        self._proc_path = None
        self._out_queue = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write('{"id":"q","type":"quit"}\n')
                proc.stdin.flush()
                proc.wait(timeout=1.5)
        except Exception:  # noqa: BLE001
            pass
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=1.5)
            except Exception:  # noqa: BLE001
                pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass

    def _ensure_proc_locked(self, helper_path: Path) -> None:
        if (
            self._proc is not None
            and self._proc.poll() is None
            and self._proc_path == helper_path
            and self._out_queue is not None
        ):
            return
        self._shutdown_locked()

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                _helper_command(helper_path),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
        except OSError as exc:
            raise OcrHelperError("blocked", _friendly_os_error(exc)) from exc

        out_q: queue.Queue[str | None] = queue.Queue()

        def _reader() -> None:
            assert proc.stdout is not None
            try:
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        out_q.put(None)
                        break
                    out_q.put(line)
            except Exception:  # noqa: BLE001
                out_q.put(None)

        threading.Thread(target=_reader, name="ff14-ocr-stdout", daemon=True).start()

        def _drain_stderr() -> None:
            """helper 的 stderr 必须有人读，否则写满管道缓冲会把它自己卡死。"""
            assert proc.stderr is not None
            try:
                for _line in proc.stderr:
                    pass
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=_drain_stderr, name="ff14-ocr-stderr", daemon=True).start()
        self._proc = proc
        self._proc_path = helper_path
        self._out_queue = out_q

    def rpc(
        self,
        payload: dict,
        *,
        res_dir: Path,
        app_dir: Path,
        timeout: float | None = None,
    ) -> dict:
        eff_timeout = self.rpc_timeout if timeout is None else timeout
        with self._lock:
            self._req_seq += 1
            req = dict(payload)
            req.setdefault("id", f"r{self._req_seq}")

            if self._mock_handler is not None:
                resp = self._mock_handler(req)
                if not resp.get("ok"):
                    err = resp.get("error") or {}
                    code = str(err.get("code") or "internal")
                    msg = str(err.get("message") or "mock error")
                    raise OcrHelperError(code, _friendly_rpc_error(code, msg))
                return resp

            helper_path, _ = find_helper_path(res_dir, app_dir)
            if helper_path is None:
                if sys.platform != "win32" and not os.environ.get("FF14_OCR_HELPER", "").strip():
                    raise OcrHelperError("unsupported_os", "截图辅助录入依赖 Windows 系统内置 OCR，当前系统不支持")
                raise OcrHelperError(
                    "missing_helper",
                    "未找到本地 OCR 组件（ff14-ocr-helper.exe），请使用完整发布包或将组件放入 ocr 目录",
                )

            self._ensure_proc_locked(helper_path)
            assert self._proc is not None and self._proc.stdin is not None and self._out_queue is not None

            # 清空可能残留的旧队列项
            while not self._out_queue.empty():
                try:
                    self._out_queue.get_nowait()
                except queue.Empty:
                    break

            try:
                self._proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
            except OSError as exc:
                self._shutdown_locked()
                raise OcrHelperError("crashed", f"OCR 组件通信中断，已自动重置，请重试（{exc}）") from exc

            try:
                raw_line = self._out_queue.get(timeout=eff_timeout)
            except queue.Empty as exc:
                self._shutdown_locked()
                raise OcrHelperError("timeout", "OCR 识别超时，已自动重置组件，请重试") from exc

            if raw_line is None:
                self._shutdown_locked()
                raise OcrHelperError("crashed", "OCR 组件意外退出，已自动重置，请重试")

            self._last_used = time.monotonic()
            self._arm_idle_timer_locked()

            try:
                resp = json.loads(raw_line)
            except ValueError as exc:
                self._shutdown_locked()
                raise OcrHelperError("protocol", "OCR 组件返回格式异常，已自动重置，请重试") from exc

            if not resp.get("ok"):
                err = resp.get("error") or {}
                code = str(err.get("code") or "internal")
                msg = str(err.get("message") or "unknown error")
                raise OcrHelperError(code, _friendly_rpc_error(code, msg))
            return resp

    def status(self, *, res_dir: Path, app_dir: Path) -> dict:
        """检查 OCR 组件与简体中文语言包就绪状态（供 GET /api/ocr/status 调用）。"""
        with self._lock:
            if self._mock_handler is not None:
                diag = self._mock_handler({"id": "diag", "type": "diagnose"})
                return _format_diagnose_status(diag, helper_found=True)

            helper_path, _ = find_helper_path(res_dir, app_dir)
            if helper_path is None:
                msg = (
                    "截图辅助录入依赖 Windows 系统内置 OCR，当前系统不支持"
                    if (sys.platform != "win32" and not os.environ.get("FF14_OCR_HELPER", "").strip())
                    else "未找到本地 OCR 组件（ff14-ocr-helper.exe），请使用完整发布包或将组件放入 ocr 目录"
                )
                return {
                    "ok": True,
                    "available": False,
                    "helper_found": False,
                    "zh_hans_ready": False,
                    "languages": [],
                    "version": "",
                    "message": msg,
                }

            # 若常驻进程已启动，直接通过 RPC 诊断，免去重复冷启动
            if self._proc is not None and self._proc.poll() is None and self._proc_path == helper_path and self._out_queue is not None:
                try:
                    self._proc.stdin.write('{"id":"diag","type":"diagnose"}\n')  # type: ignore[union-attr]
                    self._proc.stdin.flush()  # type: ignore[union-attr]
                    line = self._out_queue.get(timeout=8.0)
                    if line:
                        self._last_used = time.monotonic()
                        self._arm_idle_timer_locked()
                        return _format_diagnose_status(json.loads(line), helper_found=True)
                except Exception:  # noqa: BLE001
                    self._shutdown_locked()

        # 冷态诊断：单次执行 --diagnose 后退出，不无故驻留内存
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            completed = subprocess.run(
                [*_helper_command(helper_path), "--diagnose"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8.0,
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": True,
                "available": False,
                "helper_found": True,
                "zh_hans_ready": False,
                "languages": [],
                "version": "",
                "message": "OCR 组件诊断响应超时，请稍后重试",
            }
        except OSError as exc:
            return {
                "ok": True,
                "available": False,
                "helper_found": True,
                "zh_hans_ready": False,
                "languages": [],
                "version": "",
                "message": _friendly_os_error(exc),
            }

        stdout_line = (completed.stdout or "").strip().splitlines()
        if not stdout_line:
            err_tail = (completed.stderr or "").strip()[:160]
            return {
                "ok": True,
                "available": False,
                "helper_found": True,
                "zh_hans_ready": False,
                "languages": [],
                "version": "",
                "message": f"OCR 组件诊断未返回结果（退出码 {completed.returncode}）"
                + (f"：{err_tail}" if err_tail else ""),
            }
        try:
            diag = json.loads(stdout_line[-1])
        except ValueError:
            return {
                "ok": True,
                "available": False,
                "helper_found": True,
                "zh_hans_ready": False,
                "languages": [],
                "version": "",
                "message": "OCR 组件诊断输出无法解析",
            }
        return _format_diagnose_status(diag, helper_found=True)


def _format_diagnose_status(diag: dict, *, helper_found: bool) -> dict:
    languages = [str(x) for x in (diag.get("languages") or []) if x]
    zh_ready = bool(diag.get("zhHansReady"))
    if "zhHansReady" not in diag:
        zh_ready = any(
            x.lower() in ("zh-hans", "zh-cn", "zh-sg", "zh-chs") or x.lower().startswith("zh-hans-")
            for x in languages
        )
    api_status = str(diag.get("apiStatus") or "")
    available = bool(helper_found and zh_ready and (diag.get("ok") or api_status == "ready"))
    version = str(diag.get("version") or "")
    raw_msg = str(diag.get("message") or "").strip()

    if available:
        msg = ""
    elif not zh_ready:
        msg = (
            "系统未安装「简体中文」光学字符识别（OCR）功能。"
            "请在 Windows 设置 → 时间和语言 → 语言和区域 → 简体中文（选项）中安装「光学字符识别」"
        )
    else:
        msg = raw_msg or "本地 OCR 组件当前不可用"

    return {
        "ok": True,
        "available": available,
        "helper_found": helper_found,
        "zh_hans_ready": zh_ready,
        "languages": languages,
        "version": version,
        "message": msg,
    }


HELPER_POOL = OcrHelperManager()


# --------------------------------------------------------------------------
# 版式解析核心（完整继承阶段 A 7 张真图 196/196 验证逻辑）
# --------------------------------------------------------------------------

def norm_ocr_text(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))


def parse_qty(raw: str) -> dict:
    """解析搜索结果数量格：
    - `'211 / 60'` → `nq=211, hq=0, hq_icon_stripped=True`
    - `'999+'` → `nq=None, plus=True, plus_nq=True`（带 `+` 号时前缀必须严格为 `999`）
    - `'0'` → `nq=0, hq=None, plus=False`
    """
    t = norm_ocr_text(raw).replace("，", "").replace(",", "")
    out = {
        "nq": None,
        "hq": None,
        "plus": False,
        "plus_nq": False,
        "plus_hq": False,
        "has_hq_col": False,
        "raw": raw,
        "ok": False,
        "hq_icon_stripped": False,
    }
    if "/" in t:
        out["has_hq_col"] = True
        left, right = t.split("/", 1)
        if right and right[0] in HQ_ICON_GLYPHS and len(right) >= 2:
            right = right[1:]
            out["hq_icon_stripped"] = True
        m1, m2 = re.fullmatch(r"(\d+)(\+?)", left), re.fullmatch(r"(\d+)(\+?)", right)
        if m1 and m2:
            if (m1.group(2) and m1.group(1) != "999") or (m2.group(2) and m2.group(1) != "999"):
                return out
            plus_nq = bool(m1.group(2))
            plus_hq = bool(m2.group(2))
            out.update(
                nq=None if plus_nq else int(m1.group(1)),
                hq=None if plus_hq else int(m2.group(1)),
                plus=bool(plus_nq or plus_hq),
                plus_nq=plus_nq,
                plus_hq=plus_hq,
                ok=True,
            )
        return out

    m = re.fullmatch(r"(\d+)(\+?)", t)
    if m:
        if m.group(2) and m.group(1) != "999":
            return out
        plus_nq = bool(m.group(2))
        out.update(
            nq=None if plus_nq else int(m.group(1)),
            plus=plus_nq,
            plus_nq=plus_nq,
            ok=True,
        )
    return out


def _median_int(vals: list[int], fallback: int) -> int:
    if not vals:
        return fallback
    s = sorted(vals)
    return s[len(s) // 2]


def build_adaptive_anchored_canvas(
    rgb_rows: list[bytearray],
    img_w: int,
    img_h: int,
    scope_lines: list[dict],
    x_result: float,
    x_pos: float | None = None,
) -> dict:
    """按检测字高 `rh` 与行距 `row_step` 全比例自适应生成行锚定画布，逐行采样局部中位底色消除拼接竖边。"""
    if not scope_lines:
        return {
            "width": 16,
            "height": 16,
            "rows": [bytearray(48) for _ in range(16)],
            "rh": 14.0,
            "row_step": 26.0,
            "pad_y": 8,
            "band_h": 26,
            "dst_rx0": 100,
        }

    rhs = sorted(float(ln["box"][3]) for ln in scope_lines)
    rh = rhs[len(rhs) // 2]
    if len(scope_lines) >= 2:
        steps = sorted(
            float(scope_lines[i + 1]["box"][1] - scope_lines[i]["box"][1])
            for i in range(len(scope_lines) - 1)
        )
        row_step = steps[len(steps) // 2]
    else:
        row_step = rh * 1.85

    half_h = max(9, int(round(row_step * 0.38)))
    patch_h = half_h * 2
    band_pad = max(6, int(round(rh * 0.45)))
    band_h = patch_h + band_pad
    pad_y = max(8, int(round(rh * 0.6)))
    pad_x = max(8, int(round(rh * 0.6)))
    bridge_w = max(7, int(round(rh * 0.52)))

    max_sw = max(
        min(img_w, int(round(ln["box"][0] + ln["box"][2])) + 2) - max(0, int(ln["box"][0]) - 2)
        for ln in scope_lines
    )
    anchor_right = pad_x + max_sw
    dst_rx0 = anchor_right + bridge_w

    rx0 = max(0, int(round(x_result - 0.2 * rh)))
    max_rw = int(round(6.8 * rh))
    rx1_limit = int(round(x_pos - 0.8 * rh)) if x_pos else rx0 + max_rw
    rx1 = min(img_w, rx0 + max_rw, max(rx0 + 16, rx1_limit))
    rw = max(1, rx1 - rx0)

    out_w = dst_rx0 + rw + pad_x
    out_h = pad_y * 2 + len(scope_lines) * band_h

    row_bgs: list[tuple[int, int, int]] = []
    bg_x0 = max(0, int(round(x_result - 0.78 * rh)))
    bg_x1 = max(bg_x0 + 1, min(img_w, rx0))
    for ln in scope_lines:
        cy = ln["box"][1] + ln["box"][3] / 2.0
        sy0 = max(0, min(img_h - 1, int(round(cy)) - half_h))
        sy1 = min(img_h, sy0 + patch_h)
        rs, gs, bs = [], [], []
        for yy in range(sy0, sy1):
            rline = rgb_rows[yy]
            for xx in range(bg_x0, bg_x1):
                rs.append(rline[xx * 3])
                gs.append(rline[xx * 3 + 1])
                bs.append(rline[xx * 3 + 2])
        row_bgs.append((_median_int(rs, 45), _median_int(gs, 50), _median_int(bs, 60)))

    global_bg = (
        _median_int([c[0] for c in row_bgs], 45),
        _median_int([c[1] for c in row_bgs], 50),
        _median_int([c[2] for c in row_bgs], 60),
    )
    canvas = [bytearray(bytes(global_bg) * out_w) for _ in range(out_h)]

    for idx, ln in enumerate(scope_lines):
        bx = ln["box"]
        sx0 = max(0, int(bx[0]) - 2)
        sx1 = min(img_w, int(round(bx[0] + bx[2])) + 2)
        sw = sx1 - sx0
        cy = bx[1] + bx[3] / 2.0
        sy0 = max(0, min(max(0, img_h - patch_h), int(round(cy)) - half_h))
        sy1 = min(img_h, sy0 + patch_h)

        band_y0 = pad_y + idx * band_h
        dst_y0 = band_y0 + band_pad // 2
        r_bg = bytes(row_bgs[idx]) * out_w
        for by in range(band_y0, min(out_h, band_y0 + band_h)):
            canvas[by][:] = r_bg

        dst_sx0 = max(2, anchor_right - sw)
        for dy in range(sy1 - sy0):
            if dst_y0 + dy >= out_h:
                break
            src = rgb_rows[sy0 + dy]
            dst = canvas[dst_y0 + dy]
            if sw > 0:
                dst[dst_sx0 * 3 : (dst_sx0 + sw) * 3] = src[sx0 * 3 : sx1 * 3]
            dst[dst_rx0 * 3 : (dst_rx0 + rw) * 3] = src[rx0 * 3 : rx1 * 3]

    return {
        "width": out_w,
        "height": out_h,
        "rows": canvas,
        "rh": rh,
        "row_step": row_step,
        "pad_y": pad_y,
        "band_h": band_h,
        "dst_rx0": dst_rx0,
    }


def extract_table_structure(lines: list[dict], img_h: int) -> dict | None:
    """从 scale=2.0 整图识别结果定位「查看持有情况」表头与行几何结构。"""
    def find(text: str) -> dict | None:
        return next((ln for ln in lines if norm_ocr_text(ln.get("text", "")) == text), None)

    h_name, h_total = find("道具名"), find("总数")
    h_scope, h_result = find("搜索范围"), find("搜索结果")
    h_pos = find("位置")
    if not (h_name and h_total and h_scope and h_result):
        return None

    hdr_h = max(8.0, float(h_scope["box"][3]))
    x_scope = float(h_scope["box"][0])
    x_result = float(h_result["box"][0])
    col_gap = max(60.0, x_result - x_scope)
    x_pos = float(h_pos["box"][0]) if h_pos else x_result + 0.78 * col_gap

    ny_min = h_name["box"][1] + h_name["box"][3] - 0.35 * hdr_h
    ny_max = h_scope["box"][1] - 0.2 * hdr_h
    name_ln = min(
        (
            ln
            for ln in lines
            if ny_min <= ln["box"][1] <= ny_max and abs(ln["box"][0] - h_name["box"][0]) < 0.45 * col_gap
        ),
        key=lambda ln: ln["box"][1],
        default=None,
    )
    total_right = h_total["box"][0] + h_total["box"][2]
    total_ln = min(
        (
            ln
            for ln in lines
            if ny_min <= ln["box"][1] <= ny_max
            and abs((ln["box"][0] + ln["box"][2]) - total_right) < 0.45 * col_gap
        ),
        key=lambda ln: ln["box"][1],
        default=None,
    )

    y_top = h_scope["box"][1] + h_scope["box"][3] + 0.2 * hdr_h
    footer = next(
        (
            ln
            for ln in lines
            if norm_ocr_text(ln.get("text", "")).startswith("部分位置")
            or "旧情报" in norm_ocr_text(ln.get("text", ""))
        ),
        None,
    )
    y_bot = footer["box"][1] - 0.4 * hdr_h if footer else float(img_h)

    scope_lines = sorted(
        [ln for ln in lines if abs(ln["box"][0] - x_scope) < 1.8 * hdr_h and y_top <= ln["box"][1] < y_bot],
        key=lambda ln: ln["box"][1],
    )
    rhs = sorted(float(ln["box"][3]) for ln in scope_lines) if scope_lines else [hdr_h]
    rh = rhs[len(rhs) // 2]
    if len(scope_lines) >= 2:
        steps = sorted(
            float(scope_lines[i + 1]["box"][1] - scope_lines[i]["box"][1])
            for i in range(len(scope_lines) - 1)
        )
        row_step = steps[len(steps) // 2]
    else:
        row_step = rh * 1.85

    pos_rows = [
        ln
        for ln in lines
        if y_top <= ln["box"][1] < y_bot
        and abs(ln["box"][0] - x_pos) < 2.5 * rh
        and norm_ocr_text(ln.get("text", "")).startswith("区块")
    ]
    return {
        "hdr_h": hdr_h,
        "rh": rh,
        "row_step": row_step,
        "x_scope": x_scope,
        "x_result": x_result,
        "x_pos": x_pos,
        "y_top": y_top,
        "y_bot": y_bot,
        "name": norm_ocr_text(name_ln["text"]) if name_ln else "",
        "total": parse_qty(total_ln["text"]) if total_ln else {"ok": False, "raw": "", "nq": None, "hq": None, "plus": False},
        "scope_lines": scope_lines,
        "pos_rows": pos_rows,
    }


def select_contiguous_qty_words(words: list[dict], dst_rx0: int, rh: float) -> list[dict]:
    """仅保留左边缘对齐结果列首（dst_rx0）且词间距连续的词链，截断右侧漂浮的悬停提示框。"""
    if not words:
        return []
    words = sorted(words, key=lambda wd: wd["box"][0])
    if words[0]["box"][0] > dst_rx0 + 1.25 * rh:
        return []
    chain = [words[0]]
    prev_right = words[0]["box"][0] + words[0]["box"][2]
    for wd in words[1:]:
        if wd["box"][0] - prev_right > 1.35 * rh:
            break
        chain.append(wd)
        prev_right = max(prev_right, wd["box"][0] + wd["box"][2])
    return chain


def classify_probe_status(pr: dict) -> tuple[str, str]:
    """根据图标区域像素统计分类三态情报状态。"""
    if pr.get("redWarmCount", 0) >= 6 and pr.get("maxRedOverBlue", 0) >= 80:
        return "stale", "stale_question"
    if pr.get("greenCheckCount", 0) >= 8 and pr.get("maxGreenOverRed", 0) >= 60:
        return "fresh", "fresh_check"
    if pr.get("whiteNeutralCount", 0) >= 8:
        return "fresh", "fresh_diamond"
    return "unknown", "unknown"


def _build_tooltip_strip_canvas(
    rgb_rows: list[bytearray],
    img_w: int,
    img_h: int,
    anchor_box: list[float],
    tip_box: list[float],
) -> tuple[int, int, list[bytearray], int]:
    """在纯黑底画布左侧贴入汉字锚点、右侧贴入悬停浮层，用于 3x 局部重读（如将误读 '乙 987' 还原为 '2, 987'）。"""
    ax = max(0, int(anchor_box[0]) - 2)
    ay = max(0, int(anchor_box[1]) - 2)
    aw = max(1, min(img_w - ax, int(round(anchor_box[2])) + 4))
    ah = max(1, min(img_h - ay, int(round(anchor_box[3])) + 4))

    sx = max(0, int(tip_box[0]) - 10)
    sy = max(0, int(tip_box[1]) - 6)
    sw = max(1, min(img_w - sx, int(round(tip_box[2])) + 20))
    sh = max(1, min(img_h - sy, int(round(tip_box[3])) + 12))

    dst_tx = 10 + aw + 10
    cw = dst_tx + sw + 16
    ch = max(ah, sh) + 28
    bg_row = bytes((18, 18, 20)) * cw
    canvas = [bytearray(bg_row) for _ in range(ch)]

    for dy in range(ah):
        if 14 + dy < ch:
            canvas[14 + dy][10 * 3 : (10 + aw) * 3] = rgb_rows[ay + dy][ax * 3 : (ax + aw) * 3]
    for dy in range(sh):
        if 12 + dy < ch:
            canvas[12 + dy][dst_tx * 3 : (dst_tx + sw) * 3] = rgb_rows[sy + dy][sx * 3 : (sx + sw) * 3]

    return cw, ch, canvas, dst_tx


def _detect_hover_tooltips(
    rpc_fn: Callable[[dict], dict],
    lines: list[dict],
    rgb_rows: list[bytearray] | None,
    img_w: int,
    img_h: int,
    st: dict,
    parsed_rows: list[dict],
    temp_files: list[Path],
) -> list[dict]:
    """检测结果列右侧的黑底白字悬停浮层（如鼠标停在 999+ 上弹出的真实数值提示框）。"""
    if rgb_rows is None:
        return []
    rh = st["rh"]
    row_step = st["row_step"]
    tooltips: list[dict] = []
    for t_idx, ln in enumerate(lines):
        bx = ln["box"]
        if not (st["y_top"] - 0.5 * rh <= bx[1] < st["y_bot"]):
            continue
        if not (st["x_result"] + 1.6 * rh <= bx[0] < st["x_pos"] - 0.5 * rh):
            continue
        x0 = max(0, int(bx[0]) - 4)
        y0 = max(0, int(bx[1]) - 3)
        x1 = min(img_w, int(round(bx[0] + bx[2])) + 4)
        y1 = min(img_h, int(round(bx[1] + bx[3])) + 3)
        if x1 <= x0 or y1 <= y0:
            continue
        total_px = max(1, (x1 - x0) * (y1 - y0))
        dark_px = 0
        for yy in range(y0, y1):
            rline = rgb_rows[yy]
            for xx in range(x0, x1):
                if max(rline[xx * 3], rline[xx * 3 + 1], rline[xx * 3 + 2]) <= 38:
                    dark_px += 1
        if dark_px / total_px < 0.25:
            continue

        raw_txt = ln.get("text", "")
        q_val = parse_qty(raw_txt)
        if (not q_val["ok"] or q_val["nq"] is None) and st["scope_lines"]:
            cw, ch, tip_canvas, dst_tx = _build_tooltip_strip_canvas(
                rgb_rows, img_w, img_h, st["scope_lines"][0]["box"], bx
            )
            tip_png = Path(tempfile.gettempdir()) / f"ff14_ocr_tip_{os.getpid()}_{time.time_ns()}_{t_idx}.png"
            temp_files.append(tip_png)
            save_png_rgb(tip_png, cw, ch, tip_canvas)
            sub = rpc_fn({"id": f"tip{t_idx}", "type": "recognize", "path": str(tip_png), "scale": 3.0, "lang": "zh-Hans"})
            tip_words = [
                wd
                for sl in sub.get("lines", [])
                for wd in sl.get("words", [])
                if wd["box"][0] >= dst_tx - 4
            ]
            tip_words.sort(key=lambda wd: wd["box"][0])
            if tip_words:
                raw_txt = " ".join(wd["text"] for wd in tip_words)
                q_val = parse_qty(raw_txt)
        if not q_val["ok"] or q_val["nq"] is None:
            continue

        tip_cy = bx[1] + bx[3] / 2.0
        target_row: str | None = None
        target_index: int | None = None
        for idx, sc in enumerate(st["scope_lines"]):
            rcy = sc["box"][1] + sc["box"][3] / 2.0
            if -0.2 * row_step <= (rcy - tip_cy) <= 1.55 * row_step and parsed_rows[idx]["qty"]["plus"]:
                target_row = parsed_rows[idx]["label"]
                target_index = idx
                break
        tooltips.append(
            {
                "raw": raw_txt,
                "nq": q_val["nq"],
                "box": bx,
                "dark_ratio": round(dark_px / total_px, 3),
                "for_row": target_row,
                "for_row_index": target_index,
            }
        )
    return tooltips


def parse_ocr_passes(
    *,
    st: dict,
    probes: list[dict],
    anch_lines: list[dict],
    band_h: int,
    pad_y: int,
    dst_rx0: int,
) -> list[dict]:
    """将整图结构 `st`、图标探针 `probes` 与行锚定二次识别 `anch_lines` 合成为原始行列表。"""
    scope_lines = st["scope_lines"]
    rh, row_step = st["rh"], st["row_step"]

    raw_labels: list[str] = []
    pass1_labels: list[str] = []
    row_words_by_idx: list[list[dict]] = []

    for i, ln in enumerate(scope_lines):
        pass1_lbl = norm_ocr_text(ln.get("text", ""))
        pass1_labels.append(pass1_lbl)
        band_cy = pad_y + i * band_h + band_h / 2.0
        rwords = [
            wd
            for a in anch_lines
            for wd in a.get("words", [])
            if abs((wd["box"][1] + wd["box"][3] / 2.0) - band_cy) <= band_h * 0.46
        ]
        row_words_by_idx.append(rwords)
        lbl_words = sorted(
            [wd for wd in rwords if wd["box"][0] + wd["box"][2] <= dst_rx0 - 2],
            key=lambda wd: wd["box"][0],
        )
        anch_lbl = norm_ocr_text("".join(wd["text"] for wd in lbl_words))
        raw_labels.append(anch_lbl or pass1_lbl)

    # 仅当前 6 行整体确实呈现系统固定仓位特征（至少 4 行已命中）时，对单字笔画粘连（如 '陆行鸟鞍蠹'）做容错归一
    exact_fixed_hits = sum(
        1 for idx in range(min(len(raw_labels), len(FIXED_ROWS))) if raw_labels[idx] == FIXED_ROWS[idx]
    )

    rows: list[dict] = []
    for i, ln in enumerate(scope_lines):
        raw_label = raw_labels[i]
        label = raw_label
        if exact_fixed_hits >= 4 and i < len(FIXED_ROWS) and label != FIXED_ROWS[i]:
            exp_fixed = FIXED_ROWS[i]
            common = sum(1 for ch in set(exp_fixed) if ch in label)
            if abs(len(label) - len(exp_fixed)) <= 1 and common >= max(2, int(len(exp_fixed) * 0.6)):
                label = exp_fixed

        rwords = row_words_by_idx[i]
        cand_qty_words = [wd for wd in rwords if wd["box"][0] >= dst_rx0 - 0.25 * rh]
        words = select_contiguous_qty_words(cand_qty_words, dst_rx0, rh)
        raw_qty = " ".join(wd["text"] for wd in words)
        qty = parse_qty(raw_qty)

        pr = probes[i] if i < len(probes) else {}
        status, status_detail = classify_probe_status(pr)

        cy = ln["box"][1] + ln["box"][3] / 2.0
        has_block = any(
            abs((p["box"][1] + p["box"][3] / 2.0) - cy) < 0.45 * row_step for p in st["pos_rows"]
        )
        nonzero = bool(qty["plus"] or qty["nq"] or qty["hq"])
        is_saddlebag = label == "陆行鸟鞍囊"

        flags: list[str] = []
        if not qty["ok"]:
            flags.append("数量未识别")
        elif is_saddlebag:
            if has_block and not nonzero:
                flags.append("区块与数量矛盾")
        elif has_block != nonzero:
            flags.append("区块与数量矛盾")

        if qty["plus"]:
            flags.append("999+需补填")
        if status == "stale":
            flags.append("旧情报")
        elif status == "unknown":
            flags.append("状态待核对")

        rows.append(
            {
                "index": i,
                "label": label,
                "raw_label": raw_label,
                "pass1_label": pass1_labels[i],
                "status": status,
                "status_detail": status_detail,
                "qty": qty,
                "has_block": has_block,
                "flags": flags,
            }
        )
    return rows


# --------------------------------------------------------------------------
# 雇员映射、物品匹配与前端核对表合成
# --------------------------------------------------------------------------

def synthesize_rows_for_character(
    parsed_rows: list[dict],
    saved_retainer_map: dict[str, str],
    hover_tooltips: list[dict] | None = None,
    current_stock: dict[tuple[str, int], int] | None = None,
) -> tuple[list[dict], bool, list[str]]:
    """结合角色已存 `retainer_map` 生成每行目标位置、映射来源与默认勾选建议。"""
    hover_tooltips = hover_tooltips or []
    current_stock = current_stock or {}
    warnings: list[str] = []

    tooltip_by_row: dict[int, int] = {}
    for tip in hover_tooltips:
        ridx = tip.get("for_row_index")
        if isinstance(ridx, int) and tip.get("nq") is not None and ridx not in tooltip_by_row:
            tooltip_by_row[ridx] = int(tip["nq"])

    fixed_complete = (
        len(parsed_rows) >= len(FIXED_ROWS)
        and [r["label"] for r in parsed_rows[: len(FIXED_ROWS)]] == FIXED_ROWS
    )
    has_saved = bool(saved_retainer_map)

    if not fixed_complete and not has_saved:
        warnings.append("截图前 6 个系统固定仓位不完整，雇员行未自动按顺序预填，请手动选择对应雇员槽位")

    out_rows: list[dict] = []
    retainer_seq = 0
    unmapped_names: list[str] = []

    for r in parsed_rows:
        idx = int(r["index"])
        label = r["label"]
        qty = r["qty"]
        flags = list(r["flags"])

        if label in LEDGER_MAP:
            row_kind = "fixed"
            supported = True
            skip_reason = ""
            location = LEDGER_MAP[label]
            mapping_source = "fixed"
            needs_mapping = False
        elif label in SKIP_ROWS:
            row_kind = "fixed_skip"
            supported = False
            skip_reason = "unsupported_location"
            location = ""
            mapping_source = "skip"
            needs_mapping = False
        else:
            row_kind = "retainer"
            supported = True
            skip_reason = ""
            retainer_seq += 1
            if has_saved:
                mapped_loc = saved_retainer_map.get(label, "")
                if mapped_loc:
                    location = mapped_loc
                    mapping_source = "saved"
                    needs_mapping = False
                else:
                    location = ""
                    mapping_source = "unmapped"
                    needs_mapping = True
                    unmapped_names.append(label)
            elif fixed_complete and 1 <= retainer_seq <= len(RETAINER_SLOTS):
                location = f"雇员{retainer_seq}"
                mapping_source = "auto_order"
                needs_mapping = False
            else:
                location = ""
                mapping_source = "unmapped"
                needs_mapping = True
                unmapped_names.append(label)

        if needs_mapping and "雇员待绑定" not in flags:
            flags.append("雇员待绑定")

        safe_base = (
            supported
            and bool(location)
            and not needs_mapping
            and bool(qty["ok"])
            and r["status"] == "fresh"
            and "区块与数量矛盾" not in flags
        )
        default_checked_nq = bool(
            safe_base and not qty["plus_nq"] and qty["nq"] is not None and int(qty["nq"]) > 0
        )
        default_checked_hq = bool(
            safe_base
            and qty["has_hq_col"]
            and not qty["plus_hq"]
            and qty["hq"] is not None
            and int(qty["hq"]) > 0
        )
        default_checked = bool(default_checked_nq or default_checked_hq)

        cur_nq = int(current_stock.get((location, 0), 0)) if location else 0
        cur_hq = int(current_stock.get((location, 1), 0)) if location else 0

        out_rows.append(
            {
                "index": idx,
                "label": label,
                "raw_label": r["raw_label"],
                "row_kind": row_kind,
                "supported": supported,
                "skip_reason": skip_reason,
                "location": location,
                "mapping_source": mapping_source,
                "needs_mapping": needs_mapping,
                "status": r["status"],
                "status_detail": r["status_detail"],
                "has_block": r["has_block"],
                "raw_qty": qty["raw"],
                "qty_ok": qty["ok"],
                "nq": qty["nq"],
                "hq": qty["hq"],
                "has_hq_col": qty["has_hq_col"],
                "plus": qty["plus"],
                "plus_nq": qty["plus_nq"],
                "plus_hq": qty["plus_hq"],
                "tooltip_nq": tooltip_by_row.get(idx),
                "current_nq": cur_nq,
                "current_hq": cur_hq,
                "flags": flags,
                "default_checked": default_checked,
                "default_checked_nq": default_checked_nq,
                "default_checked_hq": default_checked_hq,
            }
        )

    if has_saved and unmapped_names:
        warnings.append("发现尚未绑定槽位的雇员：" + "、".join(unmapped_names) + "，请下拉选择对应雇员槽位")

    return out_rows, fixed_complete, warnings


def compute_total_check(total: dict, parsed_rows: list[dict]) -> tuple[str, int, int, int, list[str]]:
    """交叉核对各行合计与顶部总数（含全部 6 行固定仓位与雇员行）。"""
    known_nq = sum(int(r["qty"]["nq"] or 0) for r in parsed_rows)
    known_hq = sum(int(r["qty"]["hq"] or 0) for r in parsed_rows)
    plus_rows = sum(1 for r in parsed_rows if r["qty"]["plus"])
    plus_hq_rows = sum(1 for r in parsed_rows if r["qty"].get("plus_hq"))
    warnings: list[str] = []

    if not total.get("ok"):
        return "unknown", known_nq, known_hq, plus_rows, warnings

    if plus_rows == 0:
        nq_ok = known_nq == (total.get("nq") or 0)
        hq_ok = (total.get("hq") is None) or (known_hq == (total.get("hq") or 0))
        if nq_ok and hq_ok:
            return "ok", known_nq, known_hq, plus_rows, warnings
        if not hq_ok:
            warnings.append(
                f"各行 HQ 数量合计（{known_hq}）与顶部总数 HQ（{total.get('hq')}）不一致，请仔细核对 HQ 列"
            )
        else:
            warnings.append(
                f"各行数量合计（{known_nq}）与顶部总数（{total.get('nq')}）不一致，可能存在漏截或误读，请逐行核对"
            )
        return "mismatch", known_nq, known_hq, plus_rows, warnings

    # 存在 999+ 行时做下界校验（每处 999+ 至少为 1000）
    plus_nq_rows = sum(1 for r in parsed_rows if r["qty"].get("plus_nq"))
    nq_lb_ok = total.get("nq") is None or (known_nq + 1000 * plus_nq_rows <= int(total["nq"]))
    hq_lb_ok = (
        total.get("hq") is None
        or (known_hq == int(total["hq"]) if plus_hq_rows == 0 else known_hq + 1000 * plus_hq_rows <= int(total["hq"]))
    )
    if nq_lb_ok and hq_lb_ok:
        return "lower_bound_ok", known_nq, known_hq, plus_rows, warnings

    warnings.append("各行数量下界与顶部总数矛盾，请核对 999+ 与各行识别数字")
    return "lower_bound_fail", known_nq, known_hq, plus_rows, warnings


def recognize_holding_image(
    image_path: Path,
    *,
    res_dir: Path,
    app_dir: Path,
    character_id: int = 0,
    saved_retainers: list[dict] | None = None,
    item_matcher: Callable[[str], dict] | None = None,
    stock_reader: Callable[[str], dict[tuple[str, int], int]] | None = None,
    helper: OcrHelperManager | None = None,
) -> dict:
    """端到端识别单张截图并输出前端待核对结构。保证任何临时图片均在 finally 中删除。"""
    t0 = time.perf_counter()
    mgr = helper or HELPER_POOL
    temp_files: list[Path] = []

    try:
        if image_path.is_file():
            with image_path.open("rb") as fh:
                head = fh.read(16)
        else:
            head = b""
    except OSError:
        return {"ok": False, "error": "无法读取上传的截图文件"}

    if not head:
        return {"ok": False, "invalid": True, "error": "图片内容为空"}

    img_fmt = detect_image_format(head)
    if img_fmt is None:
        return {"ok": False, "invalid": True, "error": "仅支持 PNG、JPEG 或 BMP 格式的游戏截图"}

    def _rpc(payload: dict) -> dict:
        return mgr.rpc(payload, res_dir=res_dir, app_dir=app_dir)

    def _load_rgb(path: Path) -> tuple[int, int, list[bytearray]]:
        """把解码期的各类异常统一成 ValueError，避免 zlib/struct 错误穿透成 500。"""
        try:
            return load_png_rgb(path)
        except _UnsupportedPngVariant:
            raise
        except (ValueError, zlib.error, struct.error) as exc:
            raise ValueError(str(exc)) from exc

    try:
        working_png = image_path
        if img_fmt != "png":
            conv_png = Path(tempfile.gettempdir()) / f"ff14_ocr_conv_{os.getpid()}_{time.time_ns()}.png"
            temp_files.append(conv_png)
            _rpc({"id": "conv", "type": "to_png", "path": str(image_path), "outPath": str(conv_png)})
            working_png = conv_png

        try:
            img_w, img_h, rgb_rows = _load_rgb(working_png)
        except _UnsupportedPngVariant:
            conv_png = Path(tempfile.gettempdir()) / f"ff14_ocr_norm_{os.getpid()}_{time.time_ns()}.png"
            temp_files.append(conv_png)
            _rpc({"id": "conv_png", "type": "to_png", "path": str(working_png), "outPath": str(conv_png)})
            working_png = conv_png
            img_w, img_h, rgb_rows = _load_rgb(working_png)
        except ValueError:
            return {"ok": False, "invalid": True, "error": "截图文件损坏或无法解析，请重新截图后再试"}

        full = _rpc({"id": "full", "type": "recognize", "path": str(working_png), "scale": 2.0, "lang": "zh-Hans"})
        st = extract_table_structure(full.get("lines", []), img_h)
        if not st or not st["scope_lines"]:
            return {
                "ok": False,
                "error": "未识别到游戏「查看持有情况」窗口，请确认截图清晰且包含「道具名 / 总数 / 搜索范围 / 搜索结果」表头",
            }

        scope_lines = st["scope_lines"]
        rh = st["rh"]
        x_result, x_pos = st["x_result"], st["x_pos"]

        boxes = []
        for i, ln in enumerate(scope_lines):
            cy = ln["box"][1] + ln["box"][3] / 2.0
            boxes.append({"id": f"r{i}", "box": [x_result - 2.50 * rh, cy - 0.68 * rh, 1.55 * rh, 1.36 * rh]})
        probes = _rpc({"id": "probe", "type": "probe", "path": str(working_png), "boxes": boxes}).get("probes", [])

        anc = build_adaptive_anchored_canvas(rgb_rows, img_w, img_h, scope_lines, x_result, x_pos=x_pos)
        anch_png = Path(tempfile.gettempdir()) / f"ff14_ocr_anch_{os.getpid()}_{time.time_ns()}.png"
        temp_files.append(anch_png)
        save_png_rgb(anch_png, anc["width"], anc["height"], anc["rows"])
        anch_scale = round(min(3.5, max(2.0, 36.8 / max(rh, 8.0))), 2)
        anch = _rpc({"id": "anch", "type": "recognize", "path": str(anch_png), "scale": anch_scale, "lang": "zh-Hans"})

        parsed_rows = parse_ocr_passes(
            st=st,
            probes=probes,
            anch_lines=anch.get("lines", []),
            band_h=anc["band_h"],
            pad_y=anc["pad_y"],
            dst_rx0=anc["dst_rx0"],
        )
        hover_tooltips = _detect_hover_tooltips(
            _rpc, full.get("lines", []), rgb_rows, img_w, img_h, st, parsed_rows, temp_files
        )

        ocr_name = st["name"]
        item_info = (
            item_matcher(ocr_name)
            if item_matcher is not None
            else {
                "matched": False,
                "match_type": "unmatched",
                "item_id": 0,
                "item_name": ocr_name,
                "ocr_name": ocr_name,
                "icon": "",
                "can_hq": -1,
                "stack": 0,
                "candidates": [],
            }
        )

        current_stock: dict[tuple[str, int], int] = {}
        if stock_reader is not None and item_info.get("item_name"):
            current_stock = stock_reader(str(item_info["item_name"]))

        saved_list = saved_retainers or []
        saved_map = {str(r["game_name"]): str(r["location"]) for r in saved_list if r.get("game_name") and r.get("location")}

        rows_out, fixed_complete, map_warnings = synthesize_rows_for_character(
            parsed_rows, saved_map, hover_tooltips=hover_tooltips, current_stock=current_stock
        )
        total_check, known_nq, known_hq, plus_rows, check_warnings = compute_total_check(st["total"], parsed_rows)

        warnings = []
        if not item_info.get("matched"):
            warnings.append(f"物品库未精确匹配「{ocr_name or '?'}」，请在顶部搜索框确认或改绑正确材料名")
        warnings.extend(map_warnings)
        warnings.extend(check_warnings)

        has_hq_col = bool(st["total"].get("has_hq_col") or any(r["has_hq_col"] for r in rows_out))
        total_raw = st["total"]
        return {
            "ok": True,
            "character_id": character_id,
            "ocr_name": ocr_name,
            "item": item_info,
            "total": {
                "raw": total_raw.get("raw", ""),
                "ok": bool(total_raw.get("ok")),
                "nq": total_raw.get("nq"),
                "hq": total_raw.get("hq"),
                "plus": bool(total_raw.get("plus")),
            },
            "total_check": total_check,
            "known_nq": known_nq,
            "known_hq": known_hq,
            "plus_rows": plus_rows,
            "fixed_rows_complete": fixed_complete,
            "has_hq_col": has_hq_col,
            "rows": rows_out,
            "hover_tooltips": hover_tooltips,
            "warnings": warnings,
            "retainer_slots": list(RETAINER_SLOTS),
            "saved_retainers": saved_list,
            "image_size": [img_w, img_h],
            "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    except OcrHelperError as exc:
        return {"ok": False, "code": exc.code, "error": exc.message}
    finally:
        for tmp_p in temp_files:
            try:
                tmp_p.unlink(missing_ok=True)
            except OSError:
                pass
