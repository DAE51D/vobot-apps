import lvgl as lv
import peripherals
import urequests as requests
import utime
import _thread

# Note the case-sensitivity of this {NAME} when constructing the f'A:apps/{NAME}/resources/
# https://dock.myvobot.com/developer/getting_started/#important-resource-file-path-configuration
NAME = "nvtop"
VERSION = "1.3.2"
__version__ = VERSION
GIT_COMMIT = "unknown"  # stamped at deploy time from `git rev-parse --short HEAD`
ICON = "A:apps/nvtop/resources/icon.png"
CAN_BE_AUTO_SWITCHED = True

_SCR_WIDTH, _SCR_HEIGHT = peripherals.screen.screen_resolution
_HIST_SLOT_W = (_SCR_WIDTH - 12) // 6  # legend slots: GPU GTT TMP PWR CPU, plus NPU when the host has one

# Default settings (see get_settings_json / .github/prompts/nvtop.prompt.md)
SERVER = "http://proxmox.home.lan:8039"  # nvstats-service HTTP API (https://github.com/DAE51D/nvstats-service)
API_PATH = "/api/v1/sample"  # minimal view; the GPU is chosen by the service (NVSTATS_GPU_INDEX)
POLL_INTERVAL = 5  # seconds between fetches
PAGE_CYCLE_SECONDS = 5  # seconds the gauges page stays up in the auto-cycle
GRAPH_CYCLE_SECONDS = 15  # seconds the history graph stays up (longer: a line needs time to read; same 15 s / 5 s split as turzx-nvtop)
AUTO_CYCLE = True

HISTORY_POINTS = 30  # ~150s of history at the default 5s poll interval
CHART_ANIM_STEPS = 6  # foreground ticks (~200ms each) to ease the history lines to a new sample
NUM_PAGES = 4
AUTO_CYCLE_PAGES = 2

PROCESS_HEADER_TEXT = "Processes (Top GPU Mem)"
PROCESS_HEADER_SCROLL_TEXT = "Processes - ENTER/ESC to exit scroll"
PROCESS_SCROLL_STEP = 60  # px per encoder click while scrolling the process list
MAX_CMD_CHARS = 400  # cap raw command length before tokenizing (e.g. ffmpeg filter graphs can run 2000+ chars)

# Globals
_scr = None
_app_mgr = None
_last_fetch_time = -999
_last_page_cycle_time = -999
_current_page = 0  # 0=gauges, 1=history chart, 2=details, 3=processes
_process_scroll_mode = False  # ENTER on page 3 toggles: encoder scrolls the arg list instead of paging apps
_ui = None  # Cached LVGL widget references for fast updates/page switches
_styles = None  # Cached LVGL styles to avoid recreating (and GC issues)
_worker_busy = False  # a fetch thread is running
_fetch_done = False  # worker finished; _fetch_data is waiting for the UI loop
_fetch_data = None
_fetch_ok = False  # result of the most recent single poll (not debounced)
_consec_fail = 0  # consecutive failed polls in a row
_show_offline = False  # debounced flag that actually drives the OFFLINE indicator
OFFLINE_FAIL_THRESHOLD = 2  # consecutive failures required before showing OFFLINE; a lone blip shouldn't flash it
_hist_util = []
_hist_mem = []
_hist_temp = []
_hist_power = []
_hist_cpu = []
_hist_npu = []
_chart_prev = {}  # chart rows as they were before the newest sample, the start of the ease
_chart_anim_progress = 1.0  # 0..1 from the previous rows to the current ones
_metrics = {
    'name': '',
    'driver': '',
    'util': 0,
    'mem_pct': 0,
    'mem_activity': 0,
    'cpu': 0,
    'mem_used_gb': 0.0,
    'mem_total_gb': 0.0,
    'temp': 0,
    'power_draw': 0.0,
    'power_limit': 0.0,
    'fan': 0,
    'clock_gfx': 0,
    'clock_gfx_max': 0,
    'clock_mem': 0,
    'clock_mem_max': 0,
    'pcie_gen': '?',
    'pcie_gen_max': '?',
    'pcie_width': '?',
    'pcie_width_max': '?',
    'pstate': '?',
    'throttle': 'None',
    'processes': [],
    'npu_present': False,
    'npu_readable': False,
    'npu_name': '',
    'npu_reason': '',
    'npu_util': 0,
    'npu_clock_mhz': 0,
    'npu_clock_max_mhz': 0,
    'daemon_commit': '?',
    'daemon_version': '?',
    'daemon_backend': '?',
}


def get_settings_json():
    return {
        "title": "nvtop / GPU Monitor Configuration",
        "form": [
            {
                "type": "input",
                "default": "http://proxmox.home.lan:8039",
                "caption": "nvstats Server",
                "name": "server",
                "attributes": {"maxLength": 100, "placeholder": "http://proxmox.home.lan:8039"},
                "tip": "Base URL of the nvstats-service HTTP API on the GPU host ",
                "hint": {
                    "url": "https://github.com/DAE51D/nvstats-service",
                    "label": "Get nvstats-service on GitHub"
                }
            },
            {
                "type": "input",
                "default": "5",
                "caption": "Poll Interval (seconds)",
                "name": "poll_interval",
                "attributes": {"maxLength": 3, "placeholder": "5"},
                "tip": "How often to fetch GPU stats (1-60 seconds). Lower values poll more often but each failed/slow request can briefly freeze the UI."
            },
            {
                "type": "input",
                "default": "5",
                "caption": "Gauges Page Time (seconds)",
                "name": "page_cycle_seconds",
                "attributes": {"maxLength": 3, "placeholder": "5"},
                "tip": "How long the gauges page stays up before auto-advancing (2-60 seconds)"
            },
            {
                "type": "input",
                "default": "15",
                "caption": "Graph Page Time (seconds)",
                "name": "graph_cycle_seconds",
                "attributes": {"maxLength": 3, "placeholder": "15"},
                "tip": "How long the history graph stays up before auto-advancing (2-60 seconds)"
            },
            {
                "type": "switch",
                "default": True,
                "caption": "Auto-Cycle Pages",
                "name": "auto_cycle",
                "tip": "Automatically cycle between Gauges / History / Details pages"
            }
        ]
    }


def _load_settings():
    """Read settings from app_mgr.config() into module globals."""
    global SERVER, POLL_INTERVAL, PAGE_CYCLE_SECONDS, GRAPH_CYCLE_SECONDS, AUTO_CYCLE

    if not _app_mgr:
        return
    cfg = _app_mgr.config()
    if not isinstance(cfg, dict):
        return

    srv = cfg.get("server")
    if isinstance(srv, str) and srv:
        SERVER = srv.rstrip("/")

    poll = cfg.get("poll_interval")
    if poll:
        try:
            poll = int(poll)
            if 1 <= poll <= 60:
                POLL_INTERVAL = poll
        except ValueError:
            print(f"Invalid poll_interval: {poll}")

    cycle = cfg.get("page_cycle_seconds")
    if cycle:
        try:
            cycle = int(cycle)
            if 2 <= cycle <= 60:
                PAGE_CYCLE_SECONDS = cycle
        except ValueError:
            print(f"Invalid page_cycle_seconds: {cycle}")

    graph = cfg.get("graph_cycle_seconds")
    if graph:
        try:
            graph = int(graph)
            if 2 <= graph <= 60:
                GRAPH_CYCLE_SECONDS = graph
        except ValueError:
            print(f"Invalid graph_cycle_seconds: {graph}")

    auto = cfg.get("auto_cycle")
    if isinstance(auto, bool):
        AUTO_CYCLE = auto


def _mark_fetch_result(ok):
    """Record a single poll's outcome and update the debounced OFFLINE display flag.

    A lone failed poll doesn't flip the indicator -- only OFFLINE_FAIL_THRESHOLD
    consecutive failures do. Any success clears it immediately. This exists because
    single blips (a slow daemon response, a transient network hiccup) were flashing
    OFFLINE on/off every poll cycle, which read as the app being broken.
    """
    global _fetch_ok, _consec_fail, _show_offline
    _fetch_ok = ok
    if ok:
        _consec_fail = 0
        _show_offline = False
    else:
        _consec_fail += 1
        if _consec_fail >= OFFLINE_FAIL_THRESHOLD:
            _show_offline = True
        _clear_telemetry()


def _clear_telemetry():
    """Drop stale values so charts and gauges never imply an offline GPU is active."""
    _hist_util.clear()
    _hist_mem.clear()
    _hist_temp.clear()
    _hist_power.clear()
    _hist_cpu.clear()
    _hist_npu.clear()
    _chart_prev.clear()
    _metrics['npu_readable'] = False
    _metrics['npu_util'] = 0
    _metrics['util'] = 0
    _metrics['mem_pct'] = 0
    _metrics['mem_activity'] = 0
    _metrics['cpu'] = 0
    _metrics['mem_used_gb'] = 0.0
    _metrics['mem_total_gb'] = 0.0
    _metrics['temp'] = 0
    _metrics['power_draw'] = 0.0
    _metrics['power_limit'] = 0.0
    _metrics['fan'] = 0
    _metrics['clock_gfx'] = 0
    _metrics['clock_gfx_max'] = 0
    _metrics['clock_mem'] = 0
    _metrics['clock_mem_max'] = 0
    _metrics['processes'] = []


def _start_worker(fn):
    """Run blocking network code on a thread so the UI loop (encoder, ESC / exit
    button) never waits on a socket. The worker must not touch LVGL or _metrics;
    it hands its result to the UI loop through module globals. Falls back to running
    inline if a thread can't be started."""
    global _worker_busy
    if _worker_busy:
        return
    _worker_busy = True

    def _run():
        global _worker_busy
        try:
            fn()
        except Exception as e:
            print(f"worker error: {e}")
        finally:
            _worker_busy = False

    try:
        try:
            _thread.stack_size(20 * 1024)  # TLS/JSON need more than the default
        except Exception:
            pass
        _thread.start_new_thread(_run, ())
    except Exception as e:
        print(f"worker start failed ({e}); fetching inline")
        _run()


def _fetch_worker():
    """Worker thread: the blocking GET + JSON decode only."""
    global _fetch_data, _fetch_done
    headers = {
        "Accept": "application/json",
        "Connection": "close",  # Helps avoid socket/resource leaks on MicroPython
    }
    resp = None
    data = None
    try:
        resp = requests.get(f"{SERVER}{API_PATH}", headers=headers, timeout=5)
        if resp.status_code == 200:
            data = resp.json()
    except Exception as e:
        print(f"Fetch error: {e}")
    finally:
        if resp is not None:
            resp.close()
    _fetch_data = data
    _fetch_done = True


def _request_fetch():
    global _last_fetch_time
    _last_fetch_time = utime.time()
    _start_worker(_fetch_worker)


def apply_fetch_result(data):
    """UI loop: fold one fetched sample (or None for a failed poll) into the metrics."""
    global _metrics, _hist_util, _hist_mem, _hist_temp, _hist_power, _hist_cpu, _hist_npu
    global _chart_prev, _chart_anim_progress

    if not data:
        _mark_fetch_result(False)
        return False
    try:
        _metrics['daemon_commit'] = str(data.get('git_commit') or '?')
        _metrics['daemon_version'] = str(data.get('version') or '?')
        g = data.get('gpu') or {}
        if not g:
            _mark_fetch_result(False)
            return False
        _metrics['daemon_backend'] = str(g.get('backend') or '?')

        _metrics['name'] = g.get('name') or _metrics['name']
        _metrics['driver'] = g.get('driver') or _metrics['driver']
        _metrics['util'] = int(g.get('util') or 0)
        mem_used_mib = float(g.get('mem_used') or 0)
        mem_total_mib = float(g.get('mem_total') or 0)
        if mem_total_mib > 0:
            mem_pct_used = int((mem_used_mib * 100) / mem_total_mib)
        else:
            mem_pct_used = int(g.get('mem_util') or 0)
        _metrics['mem_pct'] = max(0, min(100, mem_pct_used))
        _metrics['mem_activity'] = int(g.get('mem_util') or 0)
        _metrics['mem_used_gb'] = mem_used_mib / 1024.0
        _metrics['mem_total_gb'] = mem_total_mib / 1024.0
        _metrics['temp'] = int(g.get('temp') or 0)
        _metrics['power_draw'] = float(g.get('power_w') or 0)
        _metrics['power_limit'] = float(g.get('power_cap_w') or 0)
        _metrics['fan'] = int(g.get('fan_pct') or 0)
        _metrics['clock_gfx'] = int(g.get('clock_gfx') or 0)
        _metrics['clock_gfx_max'] = int(g.get('clock_gfx_max') or 0)
        _metrics['clock_mem'] = int(g.get('clock_mem') or 0)
        _metrics['clock_mem_max'] = int(g.get('clock_mem_max') or 0)
        _metrics['pcie_gen'] = str(g.get('pcie_gen') or '?')
        _metrics['pcie_gen_max'] = str(g.get('pcie_gen_max') or '?')
        _metrics['pcie_width'] = str(g.get('pcie_width') or '?')
        _metrics['pcie_width_max'] = str(g.get('pcie_width_max') or '?')
        _metrics['pstate'] = str(g.get('pstate') or '?')
        _metrics['throttle'] = str(g.get('throttle') or 'None')

        norm = []
        for p in data.get('gpu_procs') or []:
            if not isinstance(p, dict):
                continue
            name = str(p.get('name') or '?')
            norm.append({
                'pid': str(p.get('pid') or '?'),
                'name': name,
                'gpu_mem_mib': float(p.get('vram_kb') or 0) / 1024.0,
                'cpu_percent': p.get('cpu_pct'),
                'command': str(p.get('cmdline') or name),
                'is_npu': 'npu' in (p.get('type') or []),
            })
        norm.sort(key=lambda item: item.get('gpu_mem_mib') or 0, reverse=True)
        # NPU processes often report no memory and would sort last, so one of the
        # four rows is reserved for them (same idea as nvstats' own minimal view).
        npu_procs = [p for p in norm if p['is_npu']][:1]
        _metrics['processes'] = [p for p in norm if not p['is_npu']][:4 - len(npu_procs)] + npu_procs

        # npu is null/absent on hosts without one; every NPU element stays hidden then.
        npu = data.get('npu')
        if isinstance(npu, dict):
            _metrics['npu_present'] = True
            _metrics['npu_readable'] = bool(npu.get('readable'))
            _metrics['npu_name'] = str(npu.get('name') or 'NPU')
            _metrics['npu_reason'] = str(npu.get('reason') or '')
            _metrics['npu_util'] = float(npu.get('util') or 0) if _metrics['npu_readable'] else 0
            _metrics['npu_clock_mhz'] = int(npu.get('clock_mhz') or 0)
            _metrics['npu_clock_max_mhz'] = int(npu.get('clock_max_mhz') or 0)
        else:
            _metrics['npu_present'] = False
            _metrics['npu_readable'] = False

        _metrics['cpu'] = float((data.get('sys') or {}).get('cpu') or 0)
        # Same five series and scales as knvtop/onvtop: GPU %, MEM %, temp (0-100 C),
        # power as % of the power cap (of 100 W when there is no cap), host CPU %.
        pwr_pct = _metrics['power_draw'] * 100 / (_metrics['power_limit'] or 100)
        # Remember the rows as drawn now so the chart can ease to the new sample.
        _chart_prev = {
            'util': _chart_row(_hist_util), 'mem': _chart_row(_hist_mem),
            'temp': _chart_row(_hist_temp), 'power': _chart_row(_hist_power),
            'cpu': _chart_row(_hist_cpu), 'npu': _chart_row(_hist_npu),
        }
        _chart_anim_progress = 0.0
        series_vals = [
            (_hist_util, _metrics['util']),
            (_hist_mem, _metrics['mem_pct']),
            (_hist_temp, _metrics['temp']),
            (_hist_power, min(100, pwr_pct)),
            (_hist_cpu, _metrics['cpu']),
        ]
        if _metrics['npu_present']:
            series_vals.append((_hist_npu, _metrics['npu_util']))
        for hist, v in series_vals:
            hist.append(v)
            if len(hist) > HISTORY_POINTS:
                hist.pop(0)
        _ensure_npu_ui()

        _mark_fetch_result(True)
        return True
    except Exception as e:
        print(f"Parse error: {e}")
        _mark_fetch_result(False)
        return False


def _set_process_scroll_mode(active):
    """Toggle between paging apps with the encoder and scrolling the process
    list's text (long argv lists). Resets scroll position back to the top
    whenever the mode is turned off, so re-entering it always starts fresh."""
    global _process_scroll_mode
    _process_scroll_mode = active
    if _ui is None:
        return
    if active:
        _ui['process_header'].set_text(PROCESS_HEADER_SCROLL_TEXT)
        _ui['process_header'].set_style_text_color(_styles['c_blue'], 0)
    else:
        _ui['process_header'].set_text(PROCESS_HEADER_TEXT)
        _ui['process_header'].set_style_text_color(_styles['c_accent'], 0)
        _ui['process_scroll'].scroll_to(0, 0, lv.ANIM.OFF)


def event_handler(e):
    """Handle encoder/button events"""
    global _current_page, _last_page_cycle_time
    e_code = e.get_code()

    if e_code == lv.EVENT.FOCUSED:
        # Some app-switch paths clear group edit mode; restore it whenever
        # this screen regains focus so encoder KEY events continue arriving.
        group = lv.group_get_default()
        if group:
            group.set_editing(True)

    if e_code == lv.EVENT.KEY:
        e_key = e.get_key()

        if e_key == lv.KEY.ENTER:
            # Only the processes page has content worth scrolling in place.
            if _current_page == 3:
                _set_process_scroll_mode(not _process_scroll_mode)
            return

        if e_key == lv.KEY.ESC and _process_scroll_mode:
            # Exit scroll mode instead of whatever ESC would otherwise do.
            _set_process_scroll_mode(False)
            return

        if _process_scroll_mode and _current_page == 3:
            # ANIM.OFF: an animated scroll per encoder click queues/eases and
            # feels sluggish under rapid rotation - jump instantly instead.
            if e_key == lv.KEY.LEFT:
                _ui['process_scroll'].scroll_by(0, -PROCESS_SCROLL_STEP, lv.ANIM.OFF)
            elif e_key == lv.KEY.RIGHT:
                _ui['process_scroll'].scroll_by(0, PROCESS_SCROLL_STEP, lv.ANIM.OFF)
            return

        old_page = _current_page
        if e_key == lv.KEY.LEFT:  # Scroll down = next page
            _current_page = (_current_page + 1) % NUM_PAGES
        elif e_key == lv.KEY.RIGHT:  # Scroll up = previous page
            _current_page = (_current_page - 1) % NUM_PAGES

        if _current_page != old_page:
            # Manual navigation resets the auto-cycle timer so it doesn't
            # immediately flip the page again out from under the user.
            _last_page_cycle_time = utime.time()
            if old_page == 3:
                _set_process_scroll_mode(False)  # leaving the page always resets scroll mode
            show_current_page()


def show_current_page():
    """Display the current page"""
    _set_page_visible(_current_page)
    _update_ui_for_current_page()


def _ensure_styles():
    """Create and retain LVGL styles (kept global so GC doesn't collect them)."""
    global _styles
    if _styles is not None:
        return

    container_style = lv.style_t()
    container_style.init()
    container_style.set_pad_all(8)
    container_style.set_border_width(0)
    container_style.set_bg_color(lv.color_hex(0x2D2D2D))
    container_style.set_radius(10)

    _styles = {
        'container': container_style,
        'c_white': lv.color_hex(0xFFFFFF),
        'c_gray': lv.color_hex(0x808080),
        'c_dark': lv.color_hex(0x404040),
        'c_gridline': lv.color_hex(0x606060),  # subtle 25/50/75% chart gridlines
        'c_accent': lv.color_hex(0x76B900),  # NVIDIA-ish green, matches the app icon
        'c_orange': lv.color_hex(0xFFA500),
        'c_blue': lv.color_hex(0x58A6FF),
        # History line colors, shared with knvtop and onvtop
        'h_gpu': lv.color_hex(0x4D9FFF),
        'h_mem': lv.color_hex(0xE8C33A),
        'h_temp': lv.color_hex(0xB07FE8),
        'h_power': lv.color_hex(0x3DDC84),
        'h_cpu': lv.color_hex(0xFF8C42),
        'h_npu': lv.color_hex(0xEC60A0),
        'c_red': lv.color_hex(0xFF6B6B),
    }


def _make_page(parent):
    page = lv.obj(parent)
    page.set_size(_SCR_WIDTH, _SCR_HEIGHT)
    page.align(lv.ALIGN.TOP_LEFT, 0, 0)
    page.set_style_bg_opa(0, lv.PART.MAIN)
    page.set_style_border_width(0, lv.PART.MAIN)
    page.set_style_pad_all(0, lv.PART.MAIN)
    page.clear_flag(lv.obj.FLAG.SCROLLABLE)
    return page


def _make_arc(parent, color):
    arc = lv.arc(parent)
    arc.set_size(102, 102)
    arc.align(lv.ALIGN.TOP_MID, 0, 2)
    arc.set_range(0, 100)
    arc.set_bg_angles(0, 360)
    arc.set_rotation(270)
    arc.set_style_arc_width(7, lv.PART.MAIN)
    arc.set_style_arc_width(7, lv.PART.INDICATOR)
    arc.set_style_arc_color(_styles['c_dark'], lv.PART.MAIN)
    arc.set_style_arc_color(color, lv.PART.INDICATOR)
    arc.set_style_bg_opa(0, lv.PART.KNOB)
    arc.set_style_pad_all(0, lv.PART.KNOB)
    arc.clear_flag(lv.obj.FLAG.CLICKABLE)
    return arc


def _make_tile(parent, align, x, y, w, h):
    tile = lv.obj(parent)
    tile.set_size(w, h)
    tile.align(align, x, y)
    tile.add_style(_styles['container'], lv.PART.MAIN)
    tile.clear_flag(lv.obj.FLAG.SCROLLABLE)
    if hasattr(tile, "set_scrollbar_mode"):
        tile.set_scrollbar_mode(lv.SCROLLBAR_MODE.OFF)
    return tile


def _ensure_ui():
    """Build all pages once and cache widget references.

    Page switches become a cheap hide/show instead of scr.clean() + rebuild.
    """
    global _ui
    if _ui is not None or _scr is None:
        return

    _ensure_styles()

    page_gauges = _make_page(_scr)
    page_history = _make_page(_scr)
    page_details = _make_page(_scr)
    page_processes = _make_page(_scr)

    # --- Page 0: Gauges (2x2, same tile layout as the proxmox app) ---
    tl = _make_tile(page_gauges, lv.ALIGN.TOP_LEFT, 2, 2, 155, 115)
    util_arc = _make_arc(tl, _styles['c_accent'])
    util_pct_label = lv.label(tl)
    util_pct_label.align(lv.ALIGN.TOP_MID, 0, 28)
    util_pct_label.set_style_text_color(_styles['c_white'], 0)
    util_text_label = lv.label(tl)
    util_text_label.set_text("GPU")
    util_text_label.align(lv.ALIGN.TOP_MID, 0, 48)
    util_text_label.set_style_text_color(_styles['c_accent'], 0)

    tr = _make_tile(page_gauges, lv.ALIGN.TOP_RIGHT, -2, 2, 155, 115)
    mem_arc = _make_arc(tr, _styles['c_accent'])
    mem_pct_label = lv.label(tr)
    mem_pct_label.align(lv.ALIGN.TOP_MID, 0, 28)
    mem_pct_label.set_style_text_color(_styles['c_white'], 0)
    mem_text_label = lv.label(tr)
    mem_text_label.set_text("GTT")
    mem_text_label.align(lv.ALIGN.TOP_MID, 0, 48)
    mem_text_label.set_style_text_color(_styles['c_accent'], 0)

    bl = _make_tile(page_gauges, lv.ALIGN.BOTTOM_LEFT, 2, -2, 155, 118)
    temp_arc = _make_arc(bl, _styles['c_accent'])
    temp_pct_label = lv.label(bl)
    temp_pct_label.align(lv.ALIGN.TOP_MID, 0, 28)
    temp_pct_label.set_style_text_color(_styles['c_white'], 0)
    temp_text_label = lv.label(bl)
    temp_text_label.set_text("TEMP")
    temp_text_label.align(lv.ALIGN.TOP_MID, 0, 48)
    temp_text_label.set_style_text_color(_styles['c_accent'], 0)

    br = _make_tile(page_gauges, lv.ALIGN.BOTTOM_RIGHT, -2, -2, 155, 118)
    power_label = lv.label(br)
    power_label.align(lv.ALIGN.TOP_LEFT, 6, 4)
    power_label.set_style_text_color(_styles['c_white'], 0)
    power_bar = lv.bar(br)
    power_bar.set_size(135, 12)
    power_bar.align(lv.ALIGN.TOP_LEFT, 10, 28)
    power_bar.set_style_bg_color(_styles['c_dark'], lv.PART.MAIN)
    power_bar.set_style_bg_color(_styles['c_accent'], lv.PART.INDICATOR)
    mem_usage_label = lv.label(br)
    mem_usage_label.align(lv.ALIGN.TOP_LEFT, 0, 52)
    mem_usage_label.set_style_text_color(_styles['c_white'], 0)
    mem_usage_bar = lv.bar(br)
    mem_usage_bar.set_size(135, 12)
    mem_usage_bar.align(lv.ALIGN.TOP_LEFT, 10, 76)
    mem_usage_bar.set_style_bg_color(_styles['c_dark'], lv.PART.MAIN)
    mem_usage_bar.set_style_bg_color(_styles['c_accent'], lv.PART.INDICATOR)

    # --- Page 1: History chart ---
    for _i, (_txt, _key) in enumerate((("GPU", 'h_gpu'), ("GTT", 'h_mem'), ("TMP", 'h_temp'),
                                      ("PWR", 'h_power'), ("CPU", 'h_cpu'))):
        _lbl = lv.label(page_history)
        _lbl.set_text(_txt)
        _lbl.align(lv.ALIGN.TOP_LEFT, 6 + _i * _HIST_SLOT_W, 4)
        _lbl.set_style_text_color(_styles[_key], 0)

    chart = lv.chart(page_history)
    chart.set_pos(2, 25)
    chart.set_size(_SCR_WIDTH - 4, _SCR_HEIGHT - 27)
    chart.clear_flag(lv.obj.FLAG.SCROLLABLE)
    chart.clear_flag(lv.obj.FLAG.CLICKABLE)
    chart.set_style_bg_color(_styles['c_dark'], lv.PART.MAIN)
    chart.set_style_bg_opa(lv.OPA.COVER, lv.PART.MAIN)
    chart.set_style_border_width(1, lv.PART.MAIN)  # frames the 0%/100% edges
    chart.set_style_border_color(_styles['c_gridline'], lv.PART.MAIN)
    chart.set_style_border_opa(lv.OPA.COVER, lv.PART.MAIN)
    chart.set_style_pad_all(4, lv.PART.MAIN)
    chart.set_type(lv.chart.TYPE.LINE)
    try:
        chart.set_style_line_rounded(True, lv.PART.ITEMS)  # rounded joins, like the other nvtop clients
    except Exception:
        pass
    chart.set_point_count(HISTORY_POINTS)
    try:
        chart.set_axis_range(lv.chart.AXIS.PRIMARY_Y, 0, 100)
    except Exception:
        chart.set_range(lv.chart.AXIS.PRIMARY_Y, 0, 100)

    # lv_chart's own div lines (set_div_line_count) proved unreliable on this
    # firmware -- only the 50% line ever rendered. Draw the 25/50/75% marks as
    # explicit 1px bars instead, as children of the chart so they always paint
    # on top of its background/series regardless of that quirk. The border
    # above already frames the 0%/100% edges.
    _chart_inset = 1 + 4  # border_width + pad_all, both sides
    _plot_w = (_SCR_WIDTH - 4) - 2 * _chart_inset
    _plot_h = (_SCR_HEIGHT - 27) - 2 * _chart_inset
    for _pct in (25, 50, 75):
        gridline = lv.obj(chart)
        gridline.set_size(_plot_w, 1)
        gridline.set_pos(_chart_inset, _chart_inset + int((100 - _pct) * _plot_h / 100))
        gridline.set_style_bg_color(_styles['c_gridline'], lv.PART.MAIN)
        gridline.set_style_bg_opa(lv.OPA.COVER, lv.PART.MAIN)
        gridline.set_style_border_width(0, lv.PART.MAIN)
        gridline.set_style_radius(0, lv.PART.MAIN)
        gridline.clear_flag(lv.obj.FLAG.SCROLLABLE)
        gridline.clear_flag(lv.obj.FLAG.CLICKABLE)

    util_series = chart.add_series(_styles['h_gpu'], lv.chart.AXIS.PRIMARY_Y)
    mem_series = chart.add_series(_styles['h_mem'], lv.chart.AXIS.PRIMARY_Y)
    temp_series = chart.add_series(_styles['h_temp'], lv.chart.AXIS.PRIMARY_Y)
    power_series = chart.add_series(_styles['h_power'], lv.chart.AXIS.PRIMARY_Y)
    cpu_series = chart.add_series(_styles['h_cpu'], lv.chart.AXIS.PRIMARY_Y)

    # --- Page 2: Details ---
    details_header = lv.label(page_details)
    details_header.align(lv.ALIGN.TOP_LEFT, 6, 4)
    details_header.set_style_text_color(_styles['c_accent'], 0)
    details_header.set_long_mode(lv.label.LONG.WRAP)
    details_header.set_width(_SCR_WIDTH - 12)

    details_body = lv.label(page_details)
    details_body.align(lv.ALIGN.TOP_LEFT, 6, 54)
    details_body.set_style_text_color(_styles['c_white'], 0)
    details_body.set_long_mode(lv.label.LONG.WRAP)
    details_body.set_width(_SCR_WIDTH - 12)

    # --- Page 3: Processes. ENTER toggles content-scroll mode (encoder scrolls the
    # arg list instead of paging apps); ESC or ENTER again exits back to page nav. ---
    process_header = lv.label(page_processes)
    process_header.set_text(PROCESS_HEADER_TEXT)
    process_header.align(lv.ALIGN.TOP_LEFT, 6, 4)
    process_header.set_style_text_color(_styles['c_accent'], 0)
    process_header.set_long_mode(lv.label.LONG.WRAP)
    process_header.set_width(_SCR_WIDTH - 12)

    process_rule = lv.obj(page_processes)
    process_rule.set_size(_SCR_WIDTH - 12, 2)
    process_rule.align(lv.ALIGN.TOP_LEFT, 6, 24)
    process_rule.set_style_bg_color(_styles['c_gridline'], lv.PART.MAIN)
    process_rule.set_style_bg_opa(lv.OPA.COVER, lv.PART.MAIN)
    process_rule.set_style_border_width(0, lv.PART.MAIN)
    process_rule.set_style_radius(0, lv.PART.MAIN)
    process_rule.clear_flag(lv.obj.FLAG.SCROLLABLE)
    process_rule.clear_flag(lv.obj.FLAG.CLICKABLE)

    process_scroll = lv.obj(page_processes)
    process_scroll.set_pos(0, 30)
    process_scroll.set_size(_SCR_WIDTH, _SCR_HEIGHT - 30)
    process_scroll.set_style_bg_opa(0, lv.PART.MAIN)
    process_scroll.set_style_border_width(0, lv.PART.MAIN)
    process_scroll.set_style_pad_all(0, lv.PART.MAIN)
    process_scroll.add_flag(lv.obj.FLAG.SCROLLABLE)
    process_scroll.set_scroll_dir(lv.DIR.VER)
    if hasattr(process_scroll, "set_scrollbar_mode"):
        process_scroll.set_scrollbar_mode(lv.SCROLLBAR_MODE.AUTO)
    process_scroll.clear_flag(lv.obj.FLAG.CLICKABLE)

    process_body = lv.label(process_scroll)
    process_body.align(lv.ALIGN.TOP_LEFT, 6, 2)
    process_body.set_style_text_color(_styles['c_white'], 0)
    process_body.set_long_mode(lv.label.LONG.WRAP)
    process_body.set_width(_SCR_WIDTH - 18)

    # --- Full-screen status view: shown when the daemon is unreachable ---
    offline_screen = lv.obj(_scr)
    offline_screen.set_size(_SCR_WIDTH, _SCR_HEIGHT)
    offline_screen.align(lv.ALIGN.TOP_LEFT, 0, 0)
    offline_screen.set_style_bg_color(lv.color_hex(0x000000), lv.PART.MAIN)
    offline_screen.set_style_bg_opa(lv.OPA.COVER, lv.PART.MAIN)
    offline_screen.set_style_border_width(0, lv.PART.MAIN)
    offline_screen.set_style_pad_all(0, lv.PART.MAIN)
    offline_screen.clear_flag(lv.obj.FLAG.SCROLLABLE)
    offline_screen.add_flag(lv.obj.FLAG.HIDDEN)

    offline_title = lv.label(offline_screen)
    offline_title.set_text("GPU OFFLINE")
    offline_title.align(lv.ALIGN.CENTER, 0, -14)
    offline_title.set_style_text_color(_styles['c_red'], 0)

    offline_url = lv.label(offline_screen)
    offline_url.align(lv.ALIGN.CENTER, 0, 18)
    offline_url.set_width(_SCR_WIDTH - 24)
    offline_url.set_long_mode(lv.label.LONG.WRAP)
    offline_url.set_style_text_align(lv.TEXT_ALIGN.CENTER, 0)
    offline_url.set_style_text_color(_styles['c_white'], 0)

    _ui = {
        'page_gauges': page_gauges,
        'page_history': page_history,
        'page_details': page_details,
        'page_processes': page_processes,
        'util_arc': util_arc,
        'util_pct_label': util_pct_label,
        'mem_arc': mem_arc,
        'mem_pct_label': mem_pct_label,
        'temp_arc': temp_arc,
        'temp_pct_label': temp_pct_label,
        'power_label': power_label,
        'power_bar': power_bar,
        'mem_usage_label': mem_usage_label,
        'mem_usage_bar': mem_usage_bar,
        'chart': chart,
        'util_series': util_series,
        'mem_series': mem_series,
        'temp_series': temp_series,
        'power_series': power_series,
        'cpu_series': cpu_series,
        'npu_series': None,  # created by _ensure_npu_ui() once a host reports an NPU
        'npu_label': None,
        'details_header': details_header,
        'details_body': details_body,
        'process_header': process_header,
        'process_rule': process_rule,
        'process_scroll': process_scroll,
        'process_body': process_body,
        'offline_screen': offline_screen,
        'offline_url': offline_url,
    }

    # Start with only the gauges page visible to avoid initial page overlap.
    _ui['page_history'].add_flag(lv.obj.FLAG.HIDDEN)
    _ui['page_details'].add_flag(lv.obj.FLAG.HIDDEN)
    _ui['page_processes'].add_flag(lv.obj.FLAG.HIDDEN)


def _set_page_visible(page_index):
    global _ui
    if _scr is None:
        return
    _ensure_ui()
    if _ui is None:
        return

    pages = (_ui['page_gauges'], _ui['page_history'], _ui['page_details'], _ui['page_processes'])
    for i, page in enumerate(pages):
        if page is None:
            continue
        if i == page_index:
            page.clear_flag(lv.obj.FLAG.HIDDEN)
        else:
            page.add_flag(lv.obj.FLAG.HIDDEN)


def _ensure_npu_ui():
    """Add the NPU legend label and chart line the first time a host reports an NPU.
    Hosts without one never get these, so nothing NPU-related is drawn there."""
    if _ui is None or _ui.get('npu_series') is not None or not _metrics['npu_present']:
        return
    lbl = lv.label(_ui['page_history'])
    lbl.set_text("NPU")
    lbl.align(lv.ALIGN.TOP_LEFT, 6 + 5 * _HIST_SLOT_W, 4)
    lbl.set_style_text_color(_styles['h_npu'], 0)
    _ui['npu_label'] = lbl
    _ui['npu_series'] = _ui['chart'].add_series(_styles['h_npu'], lv.chart.AXIS.PRIMARY_Y)


def _chart_row(hist):
    """History right-aligned into HISTORY_POINTS slots so the newest point sits at
    the right edge; slots before the first sample repeat it (0 when empty)."""
    n = len(hist)
    pad = HISTORY_POINTS - n
    if n <= 0:
        return [0] * HISTORY_POINTS
    return [int(hist[i - pad if i >= pad else 0]) for i in range(HISTORY_POINTS)]


def _fill_history_chart():
    """Push the history into the Page 1 chart, easing from the previous rows to
    the current ones by _chart_anim_progress so a new sample slides in instead of
    snapping (lv.chart can't position points by time like the other clients do)."""
    chart = _ui['chart']
    t = _chart_anim_progress
    series = [
        ('util', _ui['util_series'], _hist_util),
        ('mem', _ui['mem_series'], _hist_mem),
        ('temp', _ui['temp_series'], _hist_temp),
        ('power', _ui['power_series'], _hist_power),
        ('cpu', _ui['cpu_series'], _hist_cpu),
    ]
    if _ui.get('npu_series') is not None:
        series.append(('npu', _ui['npu_series'], _hist_npu))
    for key, ser, hist in series:
        target = _chart_row(hist)
        prev = _chart_prev.get(key) or target
        for i in range(HISTORY_POINTS):
            chart.set_value_by_id(ser, i, int(prev[i] + (target[i] - prev[i]) * t))
    if hasattr(chart, 'refresh'):
        chart.refresh()


def _format_process_block(p):
    """Render one process as: argv0, a GPU/CPU/PID summary line, then each CLI
    flag (with its value, if any) on its own line -- e.g.:

        /opt/llama-cpp/bin/llama-server
        GPU: 5460 MiB / CPU: 1% / PID: 8675309
        --foo bar
        --fee fum
    """
    pid = p.get('pid') or '?'
    name = p.get('name') or '?'
    gm = p.get('gpu_mem_mib') or 0
    cpu = p.get('cpu_percent')
    cmd = p.get('command') or name

    # Some processes (e.g. ffmpeg with a filter_complex graph) report command lines
    # thousands of characters long. Cap it up front so tokenizing/joining stays cheap
    # and bounded on constrained MicroPython heap.
    if cmd and len(cmd) > MAX_CMD_CHARS:
        cmd = cmd[:MAX_CMD_CHARS] + "..."

    tokens = cmd.split() if cmd else []
    argv0 = tokens[0] if tokens else name

    # Group each flag with its value(s): a new line starts at every "-"-prefixed
    # token, and any following non-flag tokens are appended to that same line.
    arg_lines = []
    cur = None
    for tok in tokens[1:]:
        if tok.startswith('-'):
            if cur is not None:
                arg_lines.append(cur)
            cur = tok
        else:
            cur = f"{cur} {tok}" if cur is not None else tok
    if cur is not None:
        arg_lines.append(cur)

    cpu_txt = f"{cpu:.0f}%" if isinstance(cpu, (int, float)) else "?"
    device = "NPU" if p.get('is_npu') else "GPU"
    lines = [argv0, f"{device}: {gm:.0f} MiB / CPU: {cpu_txt} / PID: {pid}"]
    lines.extend(arg_lines)
    return "\n".join(lines)


def _update_ui_for_current_page():
    global _ui
    if _scr is None:
        return
    _ensure_ui()
    if _ui is None:
        return

    if _show_offline:
        _ui['offline_url'].set_text(f"{SERVER.rstrip('/')}{API_PATH}")
        _ui['offline_screen'].clear_flag(lv.obj.FLAG.HIDDEN)
    else:
        _ui['offline_screen'].add_flag(lv.obj.FLAG.HIDDEN)

    if _current_page == 0:
        util = int(_metrics['util'])
        mem_pct = int(_metrics['mem_pct'])
        temp = int(_metrics['temp'])
        power_draw = float(_metrics['power_draw'])
        power_limit = float(_metrics['power_limit'])
        mem_used_gb = _metrics['mem_used_gb']
        mem_total_gb = _metrics['mem_total_gb']

        _ui['util_arc'].set_value(util)
        _ui['util_pct_label'].set_text(f"{util}%")

        _ui['mem_arc'].set_value(mem_pct)
        _ui['mem_pct_label'].set_text(f"{mem_pct}%")

        _ui['temp_arc'].set_value(min(100, temp))
        _ui['temp_pct_label'].set_text(f"{temp}C")
        temp_color = _styles['c_red'] if temp >= 80 else _styles['c_accent']
        _ui['temp_arc'].set_style_arc_color(temp_color, lv.PART.INDICATOR)

        power_pct = int((power_draw * 100) / (power_limit or 100))
        power_text = (f"Power: {power_draw:.0f}/{power_limit:.0f}W"
                  if power_limit > 0 else f"Power: {power_draw:.0f}W")
        _ui['power_label'].set_text(power_text)
        _ui['power_bar'].set_value(min(100, power_pct), lv.ANIM.OFF)

        _ui['mem_usage_label'].set_text(f"GTT: {mem_used_gb:.1f}/{mem_total_gb:.1f}G")
        _ui['mem_usage_bar'].set_value(min(100, mem_pct), lv.ANIM.OFF)

    elif _current_page == 1:
        _fill_history_chart()

    elif _current_page == 2:  # page 2: details
        name = _metrics['name'] or "GPU"
        driver = _metrics['driver'] or "?"
        _ui['details_header'].set_text(f"{name}\nDriver {driver}")

        clock_gfx = _metrics['clock_gfx']
        clock_gfx_max = _metrics['clock_gfx_max']
        clock_mem = _metrics['clock_mem']
        clock_mem_max = _metrics['clock_mem_max']
        fan_pct = _metrics['fan']
        pcie_gen = _metrics['pcie_gen']
        pcie_width = _metrics['pcie_width']
        pcie_gen_max = _metrics['pcie_gen_max']
        pcie_width_max = _metrics['pcie_width_max']
        pstate = _metrics['pstate']
        throttle = _metrics['throttle']
        mem_activity = _metrics['mem_activity']
        daemon_commit = _metrics['daemon_commit']
        daemon_version = _metrics['daemon_version']
        daemon_backend = _metrics['daemon_backend']

        lines = [
            f"Clock GFX: {clock_gfx}/{clock_gfx_max} MHz",
            f"Clock MEM: {clock_mem}/{clock_mem_max} MHz",
            f"Fan: {fan_pct}%",
            f"MEM Activity: {mem_activity}%",
            f"PCIe: Gen{pcie_gen}x{pcie_width} (max Gen{pcie_gen_max}x{pcie_width_max})",
            f"State: {pstate}",
            f"Throttle: {throttle}",
        ]
        if _metrics['npu_present']:
            npu_name = _metrics['npu_name'] or "NPU"
            if _metrics['npu_readable']:
                lines.append(f"{npu_name}: {_metrics['npu_util']:.0f}% @ {_metrics['npu_clock_mhz']}/{_metrics['npu_clock_max_mhz']} MHz")
            else:
                lines.append(f"{npu_name}: N/A ({_metrics['npu_reason'] or 'unreadable'})")
        lines += [
            f"nvstats: v{daemon_version}/{daemon_backend} ({daemon_commit})",
            f"App: {VERSION} ({GIT_COMMIT})",
        ]
        _ui['details_body'].set_text("\n".join(lines))

    else:  # page 3: processes
        procs = _metrics.get('processes') or []
        if not procs:
            _ui['process_body'].set_text("No process data from daemon")
        else:
            try:
                separator = "-" * 40
                blocks = [_format_process_block(p) for p in procs]
                _ui['process_body'].set_text(("\n" + separator + "\n").join(blocks))
            except Exception as e:
                # Never leave this page silently blank -- surface the parse failure
                # so it's diagnosable instead of looking like a hang.
                print(f"Process render error: {e}")
                _ui['process_body'].set_text("Error rendering process data")


async def on_boot(apm):
    """App lifecycle: Called when app is first loaded"""
    global _app_mgr
    _app_mgr = apm
    _load_settings()


async def on_start():
    """App lifecycle: Called when user enters app"""
    global _scr, _current_page, _last_page_cycle_time, _process_scroll_mode, _fetch_done

    # Reload settings every time app starts (in case user changed them via web UI)
    _load_settings()
    _process_scroll_mode = False  # always start on a fresh page-nav entry, not mid-scroll

    if not _scr:
        _scr = lv.obj()
        _scr.set_style_bg_color(lv.color_hex3(0x000), lv.PART.MAIN)
        _scr.add_event(event_handler, lv.EVENT.ALL, None)

    # Always restore focus and screen load on app start/resume so the rotary
    # encoder keeps sending KEY events after app switches.
    group = lv.group_get_default()
    if group:
        try:
            group.add_obj(_scr)
        except Exception:
            pass
        lv.group_focus_obj(_scr)
        group.set_editing(True)

    _app_mgr.enter_root_page()
    lv.scr_load(_scr)

    # Re-assert focus after screen load because LVGL can move focus as part of
    # root-page transitions, which would stop KEY events from reaching _scr.
    group = lv.group_get_default()
    if group:
        lv.group_focus_obj(_scr)
        group.set_editing(True)

    # Build the UI once. Subsequent refreshes only update existing widgets.
    _ensure_ui()

    _current_page = 0
    _last_page_cycle_time = utime.time()
    show_current_page()

    # Fetch initial data on a worker thread; the foreground tick applies it when it
    # lands, so entering the app (and leaving it again) never waits on the network.
    _fetch_done = False
    _request_fetch()


async def on_stop():
    """App lifecycle: Called when user leaves app"""
    global _scr, _app_mgr, _ui, _styles

    if _app_mgr:
        _app_mgr.leave_root_page()

    if _scr:
        _scr.clean()
        _scr = None
        _ui = None
        _styles = None


async def on_running_foreground():
    """App lifecycle: Called repeatedly when app is active (~200ms)"""
    global _last_page_cycle_time, _current_page, _chart_anim_progress, _fetch_done

    now = utime.time()

    if _fetch_done:
        _fetch_done = False
        apply_fetch_result(_fetch_data)
        _update_ui_for_current_page()

    if now - _last_fetch_time >= POLL_INTERVAL and not _worker_busy:
        _request_fetch()

    if _current_page == 1 and _ui is not None and _chart_anim_progress < 1.0:
        _chart_anim_progress = min(1.0, _chart_anim_progress + 1.0 / CHART_ANIM_STEPS)
        _fill_history_chart()

    if _process_scroll_mode:
        # Keep deferring the auto-cycle deadline while actively reading a long
        # arg list, otherwise it yanks you back to page 0 mid-scroll.
        _last_page_cycle_time = now
    elif AUTO_CYCLE and now - _last_page_cycle_time >= (GRAPH_CYCLE_SECONDS if _current_page == 1 else PAGE_CYCLE_SECONDS):
        _last_page_cycle_time = now
        if _current_page >= AUTO_CYCLE_PAGES:
            _current_page = 0
        else:
            _current_page = (_current_page + 1) % AUTO_CYCLE_PAGES
        show_current_page()
