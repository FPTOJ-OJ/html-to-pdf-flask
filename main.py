"""Flask + Playwright service: render HTML -> PDF.

Thiết kế chống rò rỉ RAM:
- Mỗi process chỉ giữ tối đa 1 Playwright driver + 1 Chromium browser.
- Browser được recycle theo TTL / số request / trạng thái lỗi / fork-reload.
- Một thread render riêng sở hữu Playwright (sync API không dùng được khác thread),
  các request Flask gửi job vào queue. Mỗi job dùng context/page riêng và luôn đóng.
- Browser chỉ được bật khi có request đầu tiên; hết BROWSER_IDLE_SECS không dùng thì
  đóng hẳn browser + driver (giải phóng RAM), request sau bật lại.
- Quét và dọn Chromium mồ côi còn sót lại của service (theo marker env) khi khởi động.
"""

import argparse
import atexit
import base64
import os
import queue
import re
import signal
import sys
import tempfile
import threading
import time
import traceback
import uuid

from bs4 import BeautifulSoup
from flask import Flask, jsonify, request
from playwright.sync_api import sync_playwright

app = Flask(__name__)

BASE_PATH = os.getenv("BASE_PATH", "")


def _parse_scale(raw: str, default: float = 0.75) -> float:
    try:
        val = float(raw)
        if 0.1 <= val <= 2.0:
            return val
    except (TypeError, ValueError):
        pass
    return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


PDF_SCALE = _parse_scale(os.getenv("PDF_SCALE", "0.75"))

# Giới hạn vòng đời browser (giây / số request).
BROWSER_MAX_AGE_SECS = max(30.0, _env_float("BROWSER_MAX_AGE_SECS", 1800.0))
BROWSER_MAX_REQUESTS = max(1, _env_int("BROWSER_MAX_REQUESTS", 100))

# Tự tắt browser khi không dùng: hết ngần này giây không có request thì đóng hẳn
# browser + Playwright driver để trả RAM. <= 0 để tắt tính năng (giữ browser nóng).
_idle_raw = _env_float("BROWSER_IDLE_SECS", 120.0)
BROWSER_IDLE_SECS = _idle_raw if _idle_raw <= 0 else max(10.0, _idle_raw)
# Khi browser đang chạy, kiểm tra thường xuyên hơn để tắt đúng hẹn.
IDLE_CHECK_SECS = 5.0
# Chu kỳ quét Chromium mồ côi (giây), tính theo thời gian thực.
ORPHAN_SWEEP_INTERVAL_SECS = 300.0

# Giới hạn request đồng thời trong 1 process + thời gian chờ ngắn.
MAX_CONCURRENT_RENDERS = max(1, _env_int("MAX_CONCURRENT_RENDERS", 2))
RENDER_QUEUE_TIMEOUT_SECS = max(0.5, _env_float("RENDER_QUEUE_TIMEOUT_SECS", 5.0))
RENDER_MAX_WAIT_SECS = max(10.0, _env_float("RENDER_MAX_WAIT_SECS", 120.0))

# Chờ HTML chạy xong (class/duration) tối đa 45s để không vượt harakiri 90s.
RENDER_TIMEOUT_MIN_SECS = 1.0
RENDER_TIMEOUT_MAX_SECS = 45.0

# Chu kỳ kiểm tra browser khi rảnh (recycle TTL / đóng do idle / dọn orphan).
IDLE_TICK_SECS = 30.0

# Chốt chặn treo: page.pdf() của Playwright không có timeout, nếu 1 render
# chạy quá lâu thì tự kill worker (uwsgi sẽ spawn lại) trước harakiri 90s.
RENDER_HANG_LIMIT_SECS = 85.0
WATCHDOG_INTERVAL_SECS = 10.0

LAUNCH_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
    "--mute-audio",
    "--js-flags=--max-old-space-size=256",
    "--renderer-process-limit=2",
]

# Marker env để nhận diện Chromium thuộc service này khi cần dọn orphan.
SERVICE_MARKER = "html-to-pdf-flask"

# ---------------------------------------------------------------------------
# State (được bảo vệ bởi _lock). Playwright chỉ được gọi từ render thread.
# ---------------------------------------------------------------------------
_lock = threading.RLock()
_playwright = None
_browser = None
_browser_pid = None          # pid của process đã tạo driver/browser
_browser_token = None        # token duy nhất gắn vào env của Chromium
_browser_created_at = 0.0
_browser_last_used_at = 0.0    # lần cuối phục vụ request (để tự tắt khi rảnh)
_browser_requests = 0
_browser_generation = 0
_browser_dirty = False
_browser_connected = False
_browser_last_error = None
_browser_last_recycle = None
_last_orphan_sweep = 0.0

_render_thread = None
_render_thread_pid = None
_job_queue = queue.Queue()

_render_started_at = 0.0
_watchdog_thread = None
_watchdog_pid = None

_render_sem = threading.BoundedSemaphore(MAX_CONCURRENT_RENDERS)
_active_renders = 0


class RenderBusy(Exception):
    """Không nhận thêm request do quá tải / chờ quá lâu."""


def _log(msg: str) -> None:
    print(f"[html-to-pdf pid={os.getpid()}] {msg}", file=sys.stderr, flush=True)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_proc_cmdline(pid: int) -> list[bytes] | None:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    if not data:
        return None
    return [part for part in data.split(b"\0") if part]


def _cmdline_value(parts: list[bytes], prefix: str) -> str | None:
    prefix_b = prefix.encode()
    for part in parts:
        if part.startswith(prefix_b):
            return part[len(prefix_b):].decode("utf-8", "replace")
    return None


def _kill_pids_with_token(token: str) -> int:
    """Kill mọi process Chromium mang token của browser hiện tại (chống sót).

    Dùng cmdline (không dùng environ) vì Chromium thường chặn đọc /proc/*/environ.
    """
    marker = f"--htp-token={token}".encode()
    killed = 0
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return 0
    for pid in pids:
        if pid == os.getpid():
            continue
        parts = _read_proc_cmdline(pid)
        if not parts or marker not in parts:
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
        except OSError:
            pass
    return killed


def _sweep_orphan_browsers() -> int:
    """Dọn Chromium của service cũ mà owner pid đã chết (tránh rò rỉ sau reload)."""
    marker = f"--htp-service={SERVICE_MARKER}".encode()
    killed = 0
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return 0
    for pid in pids:
        if pid == os.getpid():
            continue
        parts = _read_proc_cmdline(pid)
        if not parts or marker not in parts:
            continue
        owner_raw = _cmdline_value(parts, "--htp-owner=")
        if not owner_raw:
            continue
        try:
            owner = int(owner_raw)
        except ValueError:
            continue
        # Owner còn sống -> không đụng (có thể là browser của worker khác).
        if owner == os.getpid() or _pid_alive(owner):
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
        except OSError:
            pass
    if killed:
        _log(f"[browser] đã dọn {killed} process Chromium mồ côi")
    return killed


def _reset_state_locked() -> None:
    global _playwright, _browser, _browser_pid, _browser_token
    global _browser_created_at, _browser_last_used_at, _browser_requests, _browser_dirty
    global _browser_connected, _browser_last_error

    _playwright = None
    _browser = None
    _browser_pid = None
    _browser_token = None
    _browser_created_at = 0.0
    _browser_last_used_at = 0.0
    _browser_requests = 0
    _browser_dirty = False
    _browser_connected = False
    _browser_last_error = None


def _close_browser_locked(reason: str = "") -> None:
    """Đóng browser + stop driver và reset state. Chỉ gọi khi đang giữ _lock."""
    global _browser_last_recycle

    browser = _browser
    playwright = _playwright
    token = _browser_token
    owner_pid = _browser_pid

    _reset_state_locked()
    if browser is None and playwright is None:
        return

    # Sau fork, tài nguyên thuộc process cha: không được stop() kẻo giết driver của cha.
    if owner_pid is not None and owner_pid != os.getpid():
        _log(f"[browser] bỏ qua tài nguyên kế thừa từ pid={owner_pid} (fork)")
        return

    _browser_last_recycle = reason or "unknown"
    if reason:
        _log(f"[browser] recycle ({reason}), gen cũ={_browser_generation}")

    if browser is not None:
        try:
            browser.close()
        except Exception as exc:  # noqa: BLE001 - luôn phải đi tiếp để dọn driver
            _log(f"[browser] close lỗi: {type(exc).__name__}: {exc}")
    if playwright is not None:
        try:
            playwright.stop()
        except Exception as exc:  # noqa: BLE001
            _log(f"[browser] playwright.stop lỗi: {type(exc).__name__}: {exc}")

    # Lưới an toàn: nếu còn process Chromium nào mang token này thì kill.
    if token:
        killed = _kill_pids_with_token(token)
        if killed:
            _log(f"[browser] đã kill {killed} process Chromium còn sót của token cũ")


def _detach_inherited_state_locked() -> None:
    """Sau fork: bỏ tham chiếu tài nguyên của process cha, không gọi API của nó."""
    if _browser is None and _playwright is None:
        _browser_pid = os.getpid()
        return
    _log(f"[browser] phát hiện state kế thừa từ pid={_browser_pid}, bỏ tham chiếu")
    _reset_state_locked()
    _browser_pid = os.getpid()


def _recycle_reason_locked(now: float) -> str | None:
    """Trả lý do cần recycle; gọi is_connected() chỉ an toàn trong render thread."""
    global _browser_connected

    if _browser is None:
        return None
    if _browser_pid != os.getpid():
        return "fork/reload (pid changed)"
    if _browser_dirty:
        return f"dirty sau lỗi trước đó ({_browser_last_error or 'unknown'})"
    if _browser_requests >= BROWSER_MAX_REQUESTS:
        return f"đã phục vụ {_browser_requests} request (max {BROWSER_MAX_REQUESTS})"
    age = now - _browser_created_at
    if age >= BROWSER_MAX_AGE_SECS:
        return f"tuổi {age:.0f}s (max {BROWSER_MAX_AGE_SECS:.0f}s)"
    try:
        connected = _browser.is_connected()
    except Exception:  # noqa: BLE001
        connected = False
    _browser_connected = connected
    if not connected:
        return "browser mất kết nối"
    return None


def _launch_browser_locked():
    """Tạo mới Playwright driver + Chromium. Chỉ gọi trong render thread."""
    global _playwright, _browser, _browser_pid, _browser_token
    global _browser_created_at, _browser_last_used_at, _browser_requests, _browser_dirty
    global _browser_connected, _browser_generation, _browser_last_error

    token = uuid.uuid4().hex
    env = dict(os.environ)
    env["HTP_SERVICE"] = SERVICE_MARKER
    env["HTP_OWNER_PID"] = str(os.getpid())
    env["HTP_TOKEN"] = token

    # Marker trong cmdline để nhận diện process (environ của Chromium hay bị chặn đọc).
    args = LAUNCH_ARGS + [
        f"--htp-service={SERVICE_MARKER}",
        f"--htp-owner={os.getpid()}",
        f"--htp-token={token}",
    ]

    playwright = sync_playwright().start()
    try:
        browser = playwright.chromium.launch(headless=True, args=args, env=env)
    except Exception:
        try:
            playwright.stop()
        except Exception:  # noqa: BLE001
            pass
        raise

    _playwright = playwright
    _browser = browser
    _browser_pid = os.getpid()
    _browser_token = token
    _browser_created_at = time.monotonic()
    _browser_last_used_at = _browser_created_at
    _browser_requests = 0
    _browser_dirty = False
    _browser_connected = True
    _browser_last_error = None
    _browser_generation += 1
    _log(f"[browser] launched gen={_browser_generation} token={token[:8]}")
    return browser, _browser_generation


def _acquire_browser():
    """Lấy browser dùng cho 1 request; recycle nếu cần. Chỉ gọi trong render thread."""
    global _browser_requests, _browser_last_used_at
    with _lock:
        if _browser_pid is not None and _browser_pid != os.getpid():
            _detach_inherited_state_locked()

        reason = _recycle_reason_locked(time.monotonic())
        if reason:
            _close_browser_locked(reason)

        if _browser is None:
            _launch_browser_locked()

        _browser_requests += 1
        _browser_last_used_at = time.monotonic()
        return _browser, _browser_generation


def _touch_browser(generation: int | None) -> None:
    """Ghi nhận browser vừa dùng xong (giữ nó khỏi bị coi là rảnh)."""
    global _browser_last_used_at
    with _lock:
        if _browser is not None and (
            generation is None or _browser_generation == generation
        ):
            _browser_last_used_at = time.monotonic()


def _mark_browser_dirty(generation: int, reason: str) -> None:
    """Đánh dấu browser hỏng để request sau đóng hẳn và tạo lại."""
    global _browser_dirty, _browser_last_error
    with _lock:
        if _browser is None or _browser_generation != generation:
            return
        if not _browser_dirty:
            _log(f"[browser] đánh dấu dirty (gen={generation}): {reason[:200]}")
        _browser_dirty = True
        _browser_last_error = reason


# ---------------------------------------------------------------------------
# Render worker thread
# ---------------------------------------------------------------------------
# Dấu hiệu browser/driver đã chết (không phải lỗi HTML) -> đáng thử lại 1 lần.
_BROWSER_DEAD_HINTS = (
    "has been closed",
    "browser closed",
    "connection closed",
    "target closed",
    "browser has been closed",
    "browser process",
    "econnreset",
    "epipe",
)


def _is_browser_dead_error(exc: BaseException) -> bool:
    """True nếu lỗi do browser/driver chết, có thể phục hồi bằng browser mới."""
    name = type(exc).__name__.lower()
    if "targetclosed" in name or "browserclosed" in name or "connectionclosed" in name:
        return True
    msg = str(exc).lower()
    return any(hint in msg for hint in _BROWSER_DEAD_HINTS)


def _render_once(browser, generation: int, job: dict, tmp_path: str) -> bytes:
    """Render 1 lần trên browser hiện tại. Lỗi -> đánh dấu dirty rồi raise."""
    timeout_ms = int(job["timeout"] * 1000)
    context = None
    page = None
    try:
        # Mỗi request 1 context riêng, không dùng chung giữa các thread.
        context = browser.new_context(viewport={"width": 1024, "height": 1440})
        context.set_default_timeout(timeout_ms)
        context.set_default_navigation_timeout(timeout_ms)

        page = context.new_page()
        page.goto(f"file://{tmp_path}", wait_until="load", timeout=timeout_ms)

        # Chờ font load xong (có giới hạn, lỗi không làm hỏng render).
        try:
            page.wait_for_function(
                "() => !document.fonts || document.fonts.status === 'loaded'",
                timeout=min(3000, timeout_ms),
            )
        except Exception:  # noqa: BLE001
            pass

        if job["wait_class"]:
            try:
                page.wait_for_selector(
                    f".{job['wait_class']}", timeout=min(1500, timeout_ms)
                )
            except Exception:  # noqa: BLE001
                pass

        page.wait_for_timeout(150)

        pdf_kwargs = {
            "format": "A4",
            "scale": PDF_SCALE,
            "print_background": True,
            "margin": {"top": "14mm", "bottom": "16mm", "left": "14mm", "right": "14mm"},
            # page.pdf() không hỗ trợ timeout; harakiri của uwsgi là chốt chặn cuối.
        }
        if job["footer"]:
            footer = job["footer"]
            footer = footer.replace("{page_number}", '<span class="pageNumber"></span>')
            footer = footer.replace("{total_pages}", '<span class="totalPages"></span>')
            pdf_kwargs["display_header_footer"] = True
            pdf_kwargs["header_template"] = "<span></span>"
            pdf_kwargs["footer_template"] = footer

        return page.pdf(**pdf_kwargs)
    except Exception as exc:
        # Bất kỳ lỗi nào liên quan browser/page -> recycle lần sau.
        _mark_browser_dirty(generation, f"{type(exc).__name__}: {exc}")
        raise
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass
        if context is not None:
            try:
                context.close()
            except Exception:  # noqa: BLE001
                pass


def _run_render_job(job: dict) -> None:
    """Render 1 job trong render thread; luôn đóng page/context và xoá file tạm."""
    global _render_started_at

    tmp_path = None
    generation = None

    with _lock:
        _render_started_at = time.monotonic()
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", suffix=".html", delete=False
        ) as tf:
            tf.write(job["html"])
            tmp_path = tf.name

        # Thử tối đa 2 lần: nếu browser chết giữa chừng (crash/OOM) thì lần sau
        # dùng browser mới thay vì trả lỗi cho người dùng.
        attempts = 2
        for attempt in range(attempts):
            browser, generation = _acquire_browser()
            try:
                job["pdf"] = _render_once(browser, generation, job, tmp_path)
                break
            except Exception as exc:  # noqa: BLE001
                if attempt + 1 >= attempts or not _is_browser_dead_error(exc):
                    raise
                _log(
                    f"[render] browser chết ({type(exc).__name__}: {exc}) "
                    f"-> thử lại lần {attempt + 2} với browser mới"
                )
    except Exception as exc:  # noqa: BLE001 - trả lỗi qua job
        job["error"] = exc
        job["traceback"] = traceback.format_exc()
    finally:
        with _lock:
            _render_started_at = 0.0
        _touch_browser(generation)
        job["html"] = None
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        job["event"].set()


def _idle_maintenance() -> None:
    """Khi rảnh: tự tắt browser nếu quá lâu không dùng, recycle theo TTL, dọn orphan."""
    global _last_orphan_sweep

    now = time.monotonic()
    with _lock:
        if (
            _browser is not None
            and BROWSER_IDLE_SECS > 0
            and (now - _browser_last_used_at) >= BROWSER_IDLE_SECS
        ):
            idle = now - _browser_last_used_at
            _close_browser_locked(
                f"rảnh {idle:.0f}s không dùng (>{BROWSER_IDLE_SECS:.0f}s) - tắt browser"
            )
        else:
            reason = _recycle_reason_locked(now)
            if reason:
                _close_browser_locked(f"idle: {reason}")

    if (now - _last_orphan_sweep) >= ORPHAN_SWEEP_INTERVAL_SECS:
        _last_orphan_sweep = now
        _sweep_orphan_browsers()


def _next_idle_timeout() -> float:
    """Chu kỳ chờ job: ngắn khi browser đang chạy để tắt đúng hẹn, dài khi đã tắt."""
    with _lock:
        has_browser = _browser is not None
    return IDLE_CHECK_SECS if has_browser else IDLE_TICK_SECS


def _reset_stale_owner_state_locked() -> None:
    """Render thread mới thay thread cũ đã chết: dọn browser cũ bằng token."""
    global _render_started_at

    _render_started_at = 0.0
    token = _browser_token
    if token:
        killed = _kill_pids_with_token(token)
        if killed:
            _log(f"[browser] đã dọn {killed} process của thread cũ")
    if _browser is not None or _playwright is not None:
        _reset_state_locked()


def _render_worker_loop() -> None:
    _log(
        "[worker] render thread started "
        f"(max_age={BROWSER_MAX_AGE_SECS:.0f}s, max_requests={BROWSER_MAX_REQUESTS}, "
        f"idle_shutdown={BROWSER_IDLE_SECS:.0f}s, "
        f"max_concurrent={MAX_CONCURRENT_RENDERS})"
    )
    with _lock:
        _reset_stale_owner_state_locked()

    idle_logged = False
    while True:
        try:
            job = _job_queue.get(timeout=_next_idle_timeout())
        except queue.Empty:
            if not idle_logged:
                with _lock:
                    idle_logged = _browser is not None
                if idle_logged:
                    _log(
                        f"[browser] đang chạy không tải, sẽ tự tắt sau "
                        f"{BROWSER_IDLE_SECS:.0f}s rảnh"
                    )
            try:
                _idle_maintenance()
            except Exception:  # noqa: BLE001
                _log("[worker] lỗi idle maintenance:\n" + traceback.format_exc())
            continue

        idle_logged = False
        if job is None:  # sentinel shutdown
            with _lock:
                _close_browser_locked("shutdown")
            _log("[worker] render thread stopped")
            return

        try:
            _run_render_job(job)
        except BaseException:  # noqa: BLE001 - không để thread chết im lặng
            job["error"] = RuntimeError("render worker bị lỗi không mong đợi")
            job["traceback"] = traceback.format_exc()
            job["event"].set()
            _log("[worker] lỗi không mong đợi:\n" + job["traceback"])


def _watchdog_loop() -> None:
    """Tự kill worker nếu 1 render bị treo quá lâu (page.pdf không có timeout)."""
    while True:
        time.sleep(WATCHDOG_INTERVAL_SECS)
        if _watchdog_pid != os.getpid():
            return
        with _lock:
            started = _render_started_at
        if started and (time.monotonic() - started) > RENDER_HANG_LIMIT_SECS:
            _log(
                f"[watchdog] render treo > {RENDER_HANG_LIMIT_SECS:.0f}s, "
                "kill worker để uwsgi spawn lại"
            )
            os.kill(os.getpid(), signal.SIGKILL)


def _ensure_worker_thread() -> None:
    global _render_thread, _render_thread_pid, _watchdog_thread, _watchdog_pid
    pid = os.getpid()
    with _lock:
        if (
            _render_thread is not None
            and _render_thread_pid == pid
            and _render_thread.is_alive()
        ):
            return
        _render_thread_pid = pid
        thread = threading.Thread(
            target=_render_worker_loop, name="htp-render", daemon=True
        )
        _render_thread = thread
        thread.start()

        if _watchdog_thread is None or not _watchdog_thread.is_alive():
            _watchdog_pid = pid
            watchdog = threading.Thread(
                target=_watchdog_loop, name="htp-watchdog", daemon=True
            )
            _watchdog_thread = watchdog
            watchdog.start()


def _shutdown_browser() -> None:
    """Đóng browser + stop Playwright khi process thoát (atexit/signal)."""
    global _active_renders

    with _lock:
        thread = _render_thread
        thread_pid = _render_thread_pid

    if thread is not None and thread_pid == os.getpid() and thread.is_alive():
        _job_queue.put(None)
        thread.join(timeout=5.0)

    # Nếu thread đã chết bất thường, close() có thể lỗi greenlet; khi đó token kill
    # bên trong _close_browser_locked() vẫn đảm bảo không còn Chromium sót.
    with _lock:
        if _browser is not None or _playwright is not None:
            _close_browser_locked("process exit")
        _active_renders = 0


atexit.register(_shutdown_browser)

# Quét Chromium mồ côi ngay khi worker load app (không đụng tới Playwright).
try:
    _sweep_orphan_browsers()
except Exception:  # noqa: BLE001 - không được làm chết app vì bước dọn dẹp
    _log("[browser] lỗi khi quét orphan:\n" + traceback.format_exc())


def _install_signal_handlers() -> None:
    """uwsgi tự quản lý signal; chỉ cài handler khi chạy standalone."""
    if "uwsgi" in sys.modules:
        return

    def _handler(signum, _frame):
        _log(f"[shutdown] nhận signal {signum}")
        _shutdown_browser()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            pass


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def _render_html(
    html_content: str,
    footer_template: str | None,
    wait_for_class: str | None,
    timeout_secs: float,
) -> bytes:
    """Đưa job sang render thread và chờ kết quả (có timeout ngắn)."""
    global _active_renders

    if not _render_sem.acquire(timeout=RENDER_QUEUE_TIMEOUT_SECS):
        raise RenderBusy("Server đang bận, vui lòng thử lại sau")

    job = {
        "html": html_content,
        "footer": footer_template,
        "wait_class": wait_for_class,
        "timeout": timeout_secs,
        "event": threading.Event(),
        "pdf": None,
        "error": None,
        "traceback": None,
    }
    with _lock:
        _active_renders += 1

    try:
        _ensure_worker_thread()
        _job_queue.put(job)
        wait_secs = min(RENDER_MAX_WAIT_SECS, timeout_secs + 30.0)
        if not job["event"].wait(wait_secs):
            raise RenderBusy("Hết thời gian chờ render PDF")
        if job["error"] is not None:
            raise job["error"]
        if not job["pdf"]:
            raise RuntimeError("Failed to generate PDF")
        return job["pdf"]
    finally:
        with _lock:
            _active_renders = max(0, _active_renders - 1)
        _render_sem.release()


def rewrite_html_paths(html_content: str) -> str:
    soup = BeautifulSoup(html_content, "html.parser")

    def to_local_uri(url: str) -> str:
        if re.match(r"^(?:https?:|data:|file:|//)", url):
            return url
        if BASE_PATH and url.startswith("/"):
            return f"file://{BASE_PATH}{url}"
        return url

    for tag in soup.find_all(src=True):
        src = tag["src"]
        if src:
            tag["src"] = to_local_uri(src)

    for tag in soup.find_all(href=True):
        href = tag["href"]
        if href and tag.name == "link":
            tag["href"] = to_local_uri(href)

    for tag in soup.find_all(style=True):
        style = tag["style"]

        def repl(match):
            url = match.group(1).strip("'\"")
            if url:
                return f"url({to_local_uri(url)})"
            return match.group(0)

        tag["style"] = re.sub(r"url\((.*?)\)", repl, style)

    return str(soup)


def _parse_timeout(raw: str | None) -> float:
    try:
        value = float(raw) if raw else 15.0
    except (TypeError, ValueError):
        value = 15.0
    return max(RENDER_TIMEOUT_MIN_SECS, min(value, RENDER_TIMEOUT_MAX_SECS))


@app.route("/", methods=["POST"])
def create_pdf():
    try:
        title = request.form.get("title")
        html_content = request.form.get("html")
        footer_template = request.form.get("footer-template") or None
        wait_for_class = request.form.get("wait-for-class") or None
        timeout_secs = _parse_timeout(request.form.get("wait-for-duration-secs"))

        if not title or not html_content:
            return (
                jsonify(
                    {
                        "success": False,
                        "message": "Missing required parameters",
                        "reason": "missing_parameters",
                    }
                ),
                400,
            )

        pdf_output = _render_html(
            rewrite_html_paths(html_content),
            footer_template=footer_template,
            wait_for_class=wait_for_class,
            timeout_secs=timeout_secs,
        )

        if pdf_output:
            pdf_base64 = base64.b64encode(pdf_output).decode("utf-8")
            return jsonify({"success": True, "pdf": pdf_base64})
        return (
            jsonify(
                {
                    "success": False,
                    "message": "Failed to generate PDF",
                    "reason": "empty_pdf",
                }
            ),
            500,
        )

    except RenderBusy as exc:
        return (
            jsonify({"success": False, "message": str(exc), "reason": "server_busy"}),
            503,
        )
    except ModuleNotFoundError as exc:
        traceback.print_exc(file=sys.stderr)
        return (
            jsonify(
                {
                    "success": False,
                    "message": f"ModuleNotFoundError: {exc}",
                    "reason": "module_not_found",
                }
            ),
            500,
        )
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)
        return (
            jsonify(
                {"success": False, "message": f"Error: {exc}", "reason": "render_error"}
            ),
            500,
        )


@app.route("/healthz", methods=["GET"])
def healthz():
    """Trạng thái browser/worker, không gọi Playwright (an toàn đa thread)."""
    with _lock:
        age = (
            round(time.monotonic() - _browser_created_at, 1)
            if _browser is not None
            else 0.0
        )
        idle = (
            round(time.monotonic() - _browser_last_used_at, 1)
            if _browser is not None
            else 0.0
        )
        data = {
            "success": True,
            "pid": os.getpid(),
            "browser": {
                "running": _browser is not None,
                "connected": _browser_connected,
                "age_secs": age,
                "idle_secs": idle,
                "requests_served": _browser_requests,
                "generation": _browser_generation,
                "dirty": _browser_dirty,
                "last_error": _browser_last_error,
                "last_recycle": _browser_last_recycle,
            },
            "limits": {
                "max_age_secs": BROWSER_MAX_AGE_SECS,
                "max_requests": BROWSER_MAX_REQUESTS,
                "idle_shutdown_secs": BROWSER_IDLE_SECS,
                "max_concurrent_renders": MAX_CONCURRENT_RENDERS,
            },
            "render": {
                "active": _active_renders,
                "queued": _job_queue.qsize(),
                "started_age_secs": (
                    round(time.monotonic() - _render_started_at, 1)
                    if _render_started_at
                    else 0.0
                ),
            },
            "worker_thread_alive": bool(
                _render_thread is not None
                and _render_thread_pid == os.getpid()
                and _render_thread.is_alive()
            ),
        }
    return jsonify(data)


def safe_run_app(host, port):
    """Chạy Flask app, tự khởi động lại nếu crash (giữ hành vi cũ)."""
    while True:
        try:
            print(f"Starting Flask app on {host}:{port}...", file=sys.stderr, flush=True)
            app.run(host=host, port=port, threaded=True, use_reloader=False)
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] Flask app crashed: {exc}", file=sys.stderr, flush=True)
            traceback.print_exc(file=sys.stderr)
            print("Restarting Flask app...", file=sys.stderr, flush=True)


if __name__ == "__main__":
    try:
        parser = argparse.ArgumentParser(description="Flask app to generate PDF")
        parser.add_argument("host", type=str, help="Host IP address")
        parser.add_argument("port", type=int, help="Port number")
        args = parser.parse_args()

        _install_signal_handlers()
        safe_run_app(args.host, args.port)

    except Exception as exc:  # noqa: BLE001
        print(f"[FATAL ERROR] {exc}", file=sys.stderr, flush=True)
        traceback.print_exc(file=sys.stderr)
