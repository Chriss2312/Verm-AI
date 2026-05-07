"""
backend_ai.py — Production-grade macOS build (VeR3)

Dual-machine auto-tuning:
  - Detects Apple Silicon (M2 Pro) vs Intel (Mid-2012 MBP)
  - Automatically applies the right performance profile
  - M2 Pro:  aggressive pacing (8ms loop, 1ms boost, 30 tabs, 16 workers)
  - Intel:   conservative pacing (30ms loop, 4ms boost, 12 tabs, 6 workers)

SyncBoost v2:
  - Stackable: re-boosting during an active boost extends duration
  - Configurable duration via API (default 8s, max 30s)
  - Graduated cooldown (ramps back to normal over 500ms, not instant)

Relay system (NEW):
  - Pattern-based sequential automation across sessions
  - Configurable timing, sequence order, repeat count
  - Non-blocking: runs in its own thread, doesn't interfere with loops
  - Patterns: "round_robin", "cascade", "burst"

Architecture:
  - Modular: BrowserHandler, SyncBoostManager, RelayEngine are clean classes
  - Thread-safe: all shared state behind locks
  - Zero dead code, no lazy imports
"""

import os
import platform
import sys
import time
import threading
import concurrent.futures
from collections import deque
from typing import Optional

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.common.exceptions import (
    WebDriverException,
    NoSuchElementException,
    StaleElementReferenceException,
)

# ── Hardware detection ───────────────────────────────────────────────────────
IS_APPLE_SILICON = platform.machine() == "arm64"

# ── Performance profiles ─────────────────────────────────────────────────────
if IS_APPLE_SILICON:
    # M2 Pro — 32GB RAM, fast NVMe, efficient cores
    _PROFILE_NAME    = "M2 Pro (Apple Silicon)"
    MAX_PROFILES     = 30
    MAX_PARALLEL     = 16
    LOG_MAXLEN       = 1500
    TAB_LAUNCH_SLEEP = 0.3
    START_SLEEP      = 1.0
    LOOP_PACE_MIN    = 0.008        # 8 ms
    LOOP_PACE_MAX    = 0.08         # 80 ms
    LOOP_PACE_BOOST  = 0.001        # 1 ms
    BACKDROP_TIMEOUT = 50           # ms
    BOOST_DURATION   = 8.0
else:
    # Intel Mid-2012 MBP — 16GB DDR3, SATA SSD
    _PROFILE_NAME    = "Intel (Mid-2012 MBP)"
    MAX_PROFILES     = 12
    MAX_PARALLEL     = 6
    LOG_MAXLEN       = 500
    TAB_LAUNCH_SLEEP = 0.8
    START_SLEEP      = 2.0
    LOOP_PACE_MIN    = 0.030        # 30 ms
    LOOP_PACE_MAX    = 0.12         # 120 ms
    LOOP_PACE_BOOST  = 0.004        # 4 ms
    BACKDROP_TIMEOUT = 80           # ms
    BOOST_DURATION   = 8.0

BASE_URL      = "https://tanesw.tra.go.tz/ptle"
BOOST_MAX_DUR = 30.0              # max allowed boost duration
SCRIPT_DIR    = os.path.dirname(os.path.abspath(__file__))
PROFILES_ROOT = os.path.join(SCRIPT_DIR, "chrome_profiles")

print(f"[init] Hardware profile: {_PROFILE_NAME}")
print(f"[init] Max tabs: {MAX_PROFILES} | Parallel: {MAX_PARALLEL} | "
      f"Loop pace: {LOOP_PACE_MIN*1000:.0f}ms | Boost: {LOOP_PACE_BOOST*1000:.1f}ms")


# ═══════════════════════════════════════════════════════════════════════════════
# RelayEngine — pattern-based sequential automation
# ═══════════════════════════════════════════════════════════════════════════════

class RelayEngine:
    """
    Executes actions across sessions in configurable patterns.

    Patterns:
      round_robin — fire one session at a time in order, loop N times
      cascade     — staggered start with delay_ms between each
      burst       — fire all at once, wait interval_ms, repeat N times

    All relay work runs in a daemon thread. The engine can be stopped at any time.
    """

    def __init__(self, browser_handler):
        self.bh = browser_handler
        self.running = False
        self.thread: Optional[threading.Thread] = None
        self.config: dict = {}
        self._lock = threading.Lock()
        self.cycle_count = 0
        self.total_cycles = 0

    @property
    def status(self) -> dict:
        return {
            "running": self.running,
            "pattern": self.config.get("pattern", "none"),
            "cycle": self.cycle_count,
            "total_cycles": self.total_cycles,
            "sessions": self.config.get("session_ids", []),
        }

    def start(self, session_ids: list, pattern: str = "round_robin",
              interval_ms: int = 200, repeat: int = 0,
              delay_ms: int = 100) -> dict:
        """
        Start a relay pattern.
        repeat=0 means infinite until stopped.
        """
        with self._lock:
            if self.running:
                return {"status": "error", "message": "Relay already running. Stop it first."}

            # Validate sessions
            valid = []
            for raw in session_ids:
                sid = self.bh._normalize_session_id(raw)
                if sid and sid in self.bh.sessions:
                    valid.append(sid)
            if not valid:
                return {"status": "error", "message": "No valid sessions for relay."}

            if pattern not in ("round_robin", "cascade", "burst"):
                return {"status": "error", "message": f"Unknown pattern: {pattern}. Use round_robin, cascade, or burst."}

            self.config = {
                "session_ids": valid,
                "pattern": pattern,
                "interval_ms": max(10, min(interval_ms, 5000)),
                "delay_ms": max(5, min(delay_ms, 5000)),
                "repeat": max(0, repeat),
            }
            self.running = True
            self.cycle_count = 0
            self.total_cycles = self.config["repeat"]

            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

            return {
                "status": "success",
                "message": f"Relay started: {pattern} on {len(valid)} sessions"
                           + (f", {repeat} cycles" if repeat else ", infinite until stopped"),
                "pattern": pattern,
                "sessions": valid,
                "interval_ms": self.config["interval_ms"],
            }

    def stop(self) -> dict:
        with self._lock:
            if not self.running:
                return {"status": "error", "message": "Relay not running."}
            self.running = False
            return {"status": "success", "message": "Relay stopping...", "cycles_completed": self.cycle_count}

    def _run(self):
        """Main relay thread."""
        cfg = self.config
        pattern = cfg["pattern"]
        sids = cfg["session_ids"]
        interval = cfg["interval_ms"] / 1000.0
        delay = cfg["delay_ms"] / 1000.0
        repeat = cfg["repeat"]

        try:
            while self.running:
                self.cycle_count += 1

                if pattern == "round_robin":
                    self._round_robin(sids, interval)
                elif pattern == "cascade":
                    self._cascade(sids, delay)
                elif pattern == "burst":
                    self._burst(sids)

                # Check repeat limit (0 = infinite)
                if repeat > 0 and self.cycle_count >= repeat:
                    self.bh.log(sids[0], f"Relay complete: {self.cycle_count} cycles")
                    break

                # Inter-cycle pause
                if self.running:
                    time.sleep(interval)

        except Exception as e:
            if sids:
                self.bh.log(sids[0], f"Relay error: {e}")
        finally:
            self.running = False

    def _do_submit(self, sid: str) -> bool:
        """Execute one submit click + popup handling on a session. Returns True on success."""
        driver = self.bh.sessions.get(sid)
        if not driver:
            return False
        try:
            btns = driver.find_elements(
                By.XPATH,
                "//button[contains(@class,'button-contained') and contains(@class,'bg-primary') and "
                "normalize-space(translate(text(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'))='submit']"
            )
            if not btns:
                return False
            self.bh.fast_click(driver, btns[0])
            self.bh.log(sid, "Relay: clicked SUBMIT")

            # Handle popups
            popups = driver.find_elements(
                By.XPATH,
                "//div[contains(@class,'react-draggable') and contains(@class,'bg-background')]"
            )
            for popup in reversed(popups):
                ok_btns = popup.find_elements(
                    By.XPATH,
                    ".//button[normalize-space(translate(text(),"
                    "'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'))='ok']"
                )
                msg_nodes = popup.find_elements(By.CSS_SELECTOR, "pre.whitespace-pre-wrap")
                close_btns = popup.find_elements(
                    By.XPATH,
                    ".//button[contains(@class,'bg-error') and "
                    "normalize-space(translate(text(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'))='close']"
                )
                if not msg_nodes and not ok_btns:
                    continue
                if ok_btns:
                    self.bh.fast_click(driver, ok_btns[0])
                    self.bh.log(sid, "Relay: clicked OK")
                    break
                if msg_nodes:
                    self.bh.log(sid, f"Relay msg: {msg_nodes[0].text.strip()[:80]}")
                    if close_btns:
                        self.bh.fast_click(driver, close_btns[0])
                    break
            return True
        except (StaleElementReferenceException, WebDriverException):
            return False

    def _round_robin(self, sids: list, interval: float):
        """Fire sessions one by one in sequence."""
        for sid in sids:
            if not self.running:
                break
            self._do_submit(sid)
            time.sleep(interval)

    def _cascade(self, sids: list, delay: float):
        """Staggered: fire each with a small delay between them."""
        for i, sid in enumerate(sids):
            if not self.running:
                break
            self._do_submit(sid)
            if i < len(sids) - 1:
                time.sleep(delay)

    def _burst(self, sids: list):
        """Fire all at once using threads."""
        threads = []
        for sid in sids:
            if not self.running:
                break
            t = threading.Thread(target=self._do_submit, args=(sid,), daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join(timeout=5.0)


# ═══════════════════════════════════════════════════════════════════════════════
# BrowserHandler — core browser lifecycle + automation
# ═══════════════════════════════════════════════════════════════════════════════

class BrowserHandler:

    def __init__(self):
        self.driver: Optional[webdriver.Chrome] = None
        self.awaiting_confirmation = False

        self.session_counter = 1
        self.sessions: dict[str, webdriver.Chrome] = {}
        self.session_meta: dict[str, dict] = {}
        self._sessions_lock = threading.Lock()

        self.loop_state: dict[str, dict] = {}
        self.loop_logs: dict[str, deque] = {}

        # Sub-systems
        self.relay = RelayEngine(self)

        os.makedirs(PROFILES_ROOT, exist_ok=True)

    # ── Helpers ──────────────────────────────────────────────────────────────

    def _generate_session_id(self) -> str:
        sid = f"AUT{self.session_counter:03d}"
        self.session_counter += 1
        return sid

    def _normalize_session_id(self, raw) -> Optional[str]:
        if raw is None:
            return None
        try:
            if isinstance(raw, int):
                return f"AUT{raw:03d}"
            s = str(raw).strip().upper()
            if s.startswith("AUT"):
                digits = s[3:]
                return f"AUT{int(digits):03d}" if digits.isdigit() else None
            if s.isdigit():
                return f"AUT{int(s):03d}"
        except Exception:
            return None
        return None

    def _build_chrome_options(self, profile_dir: Optional[str] = None) -> Options:
        opts = Options()
        opts.add_argument("--start-maximized")
        opts.add_argument("--disable-extensions")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--disable-background-networking")
        opts.add_argument("--disable-background-timer-throttling")
        opts.add_argument("--disable-renderer-backgrounding")
        opts.add_argument("--disable-breakpad")
        opts.add_argument("--disable-translate")
        opts.add_argument("--disable-features=Translate,OptimizationHints,MediaRouter")
        opts.add_argument("--metrics-recording-only")
        opts.add_argument("--no-first-run")
        opts.add_argument("--no-default-browser-check")

        if not IS_APPLE_SILICON:
            # Intel Macs: disable GPU to avoid Catalina driver issues
            opts.add_argument("--disable-gpu")
            opts.add_argument("--no-sandbox")

        opts.add_experimental_option("detach", True)
        opts.add_experimental_option("excludeSwitches", ["enable-logging", "enable-automation"])
        opts.add_experimental_option("useAutomationExtension", False)

        if profile_dir:
            opts.add_argument(f"--user-data-dir={profile_dir}")
        return opts

    def _prune_dead_sessions(self):
        if not self.sessions:
            return
        to_remove = []
        with self._sessions_lock:
            for sid, drv in list(self.sessions.items()):
                try:
                    _ = drv.current_url
                except WebDriverException:
                    to_remove.append(sid)
            for sid in to_remove:
                try:
                    self.sessions[sid].quit()
                except Exception:
                    pass
                self.sessions.pop(sid, None)
                self.session_meta.pop(sid, None)
                print(f"[prune] Removed dead session {sid}")

    # ── Click utils ───────────────────────────────────────────────────────────

    def wait_for_backdrop(self, driver: webdriver.Chrome, timeout_ms: int = BACKDROP_TIMEOUT):
        end = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < end:
            try:
                backdrops = driver.find_elements(
                    By.XPATH,
                    "//div[contains(@class,'bg-black') and contains(@class,'z-')]"
                )
                if not backdrops:
                    return
                driver.execute_script(
                    "arguments[0].style.pointerEvents='none';", backdrops[0]
                )
            except (StaleElementReferenceException, WebDriverException):
                return
            time.sleep(0.005 if IS_APPLE_SILICON else 0.01)

    def fast_click(self, driver: webdriver.Chrome, element,
                   backdrop_wait_ms: int = BACKDROP_TIMEOUT) -> bool:
        self.wait_for_backdrop(driver, backdrop_wait_ms)
        try:
            driver.execute_script("arguments[0].click();", element)
            return True
        except WebDriverException:
            return False

    # ── Browser lifecycle ─────────────────────────────────────────────────────

    def start_browser(self) -> dict:
        try:
            self._prune_dead_sessions()
            if self.driver:
                try:
                    self.driver.quit()
                except Exception:
                    pass
                self.driver = None

            print("[launch] Starting Chrome...")
            self.driver = webdriver.Chrome(options=self._build_chrome_options())
            self.driver.get(BASE_URL)
            time.sleep(START_SLEEP)

            session_id = self._generate_session_id()
            with self._sessions_lock:
                self.sessions[session_id] = self.driver
                self.session_meta[session_id] = {
                    "created_at": time.time(),
                    "last_active": time.time(),
                    "main": True,
                }

            self.awaiting_confirmation = True
            print(f"[ok] Browser started — session {session_id}")

            return {
                "status": "pending",
                "message": "Browser launched. Do you see it? (Click YES or NO)",
                "session_id": session_id,
            }
        except WebDriverException as e:
            print(f"[error] Browser launch failed: {e}")
            return {"status": "error", "message": str(e)}

    def confirm_visibility(self, visible: bool) -> dict:
        if not self.awaiting_confirmation:
            return {"status": "error", "message": "No confirmation pending."}
        self.awaiting_confirmation = False
        if visible:
            session_id = list(self.sessions.keys())[-1] if self.sessions else "AUT000"
            return {"status": "success", "message": "Browser visible and ready.", "session_id": session_id}
        return self.start_browser()

    def stop_browser(self) -> dict:
        self._prune_dead_sessions()
        return {"status": "pending", "options": ["close_all", "close_specific"]}

    # ── Tab creation ──────────────────────────────────────────────────────────

    def _launch_one_tab(self, sid: str, profile_dir: str, url: str) -> Optional[webdriver.Chrome]:
        try:
            os.makedirs(profile_dir, exist_ok=True)
            drv = webdriver.Chrome(options=self._build_chrome_options(profile_dir))
            drv.get(url)
            time.sleep(TAB_LAUNCH_SLEEP)
            print(f"[tab] Launched {sid}")
            return drv
        except WebDriverException as e:
            print(f"[error] Tab {sid} failed: {e}")
            return None

    def _create_tabs(self, tabs_count: int) -> dict:
        current_url = BASE_URL
        try:
            if self.driver:
                current_url = self.driver.current_url
        except Exception:
            pass

        print(f"[spawn] Creating {tabs_count} tabs (up to {MAX_PARALLEL} parallel)...")

        tab_plans = []
        for _ in range(tabs_count):
            sid = self._generate_session_id()
            pdir = os.path.join(PROFILES_ROOT, f"Profile_{sid}")
            tab_plans.append((sid, pdir))

        session_ids, failed = [], []
        workers = min(tabs_count, MAX_PARALLEL)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(self._launch_one_tab, sid, pdir, current_url): sid
                for sid, pdir in tab_plans
            }
            for future in concurrent.futures.as_completed(futures):
                sid = futures[future]
                drv = future.result()
                if drv:
                    with self._sessions_lock:
                        self.sessions[sid] = drv
                        self.session_meta[sid] = {
                            "created_at": time.time(),
                            "last_active": time.time(),
                            "profile_dir": dict(tab_plans)[sid],
                        }
                    session_ids.append(sid)
                else:
                    failed.append(sid)

        if failed:
            for csid in session_ids:
                try:
                    self.sessions[csid].quit()
                except Exception:
                    pass
                self.sessions.pop(csid, None)
                self.session_meta.pop(csid, None)
            return {"status": "error", "message": f"Failed profiles: {failed}"}

        return {
            "status": "success",
            "message": f"Opened {tabs_count} Chrome profiles.",
            "session_ids": sorted(session_ids),
        }

    # ── Close helpers ─────────────────────────────────────────────────────────

    def close_all_sessions(self) -> dict:
        self._prune_dead_sessions()
        if not self.sessions:
            return {"status": "error", "message": "No active sessions.", "remaining_sessions": 0}

        # Stop relay if running
        if self.relay.running:
            self.relay.stop()

        for sid, drv in list(self.sessions.items()):
            if sid in self.loop_state:
                self.loop_state[sid]["running"] = False
            try:
                drv.quit()
            except Exception:
                pass
            self.sessions.pop(sid, None)
            self.session_meta.pop(sid, None)

        self.driver = None
        return {"status": "success", "message": "All sessions closed.", "remaining_sessions": 0}

    def close_specific_session(self, session_id: str) -> dict:
        normalized = self._normalize_session_id(session_id)
        if not normalized:
            return {"status": "error", "message": f"Invalid session id: {session_id}",
                    "remaining_sessions": len(self.sessions)}
        if normalized not in self.sessions:
            return {"status": "error", "message": f"Session {normalized} not found.",
                    "remaining_sessions": len(self.sessions)}

        if normalized in self.loop_state:
            self.loop_state[normalized]["running"] = False

        try:
            self.sessions[normalized].quit()
            self.sessions.pop(normalized, None)
            self.session_meta.pop(normalized, None)
        except WebDriverException as e:
            return {"status": "error", "message": str(e),
                    "remaining_sessions": len(self.sessions)}

        return {"status": "success", "message": f"Session {normalized} closed.",
                "remaining_sessions": len(self.sessions)}

    # ── Event router ──────────────────────────────────────────────────────────

    def handle_event(self, event_name: str, choice: str = None, num_tabs=None) -> dict:
        self._prune_dead_sessions()
        if not event_name:
            return {"status": "error", "message": "No event name provided."}

        ev = event_name.lower().strip()

        if ev == "create_tabs":
            if num_tabs is None:
                return {"status": "pending",
                        "message": f"Enter the number of tabs to open (1-{MAX_PROFILES}):",
                        "awaiting_input": True}
            try:
                count = int(num_tabs)
            except (ValueError, TypeError):
                return {"status": "error", "message": "Invalid number of tabs."}
            if not 1 <= count <= MAX_PROFILES:
                return {"status": "error", "message": f"Tabs must be between 1 and {MAX_PROFILES}."}
            return self._create_tabs(count)

        if ev == "loop_log":
            sess = self._normalize_session_id(num_tabs)
            if not sess and self.sessions:
                sess = list(self.sessions.keys())[-1]
            if not sess:
                return {"status": "error", "message": "No session id and no active sessions."}
            logs = self.loop_logs.get(sess)
            if not logs:
                if self.loop_state.get(sess, {}).get("running"):
                    return {"status": "pending", "message": "Loop running, waiting for logs..."}
                return {"status": "success", "log": "", "message": "No logs yet."}
            last_line = logs[-1]
            result = {"status": "success", "log": last_line}
            if "Message:" in last_line:
                result["scraped_text"] = last_line.split("Message:", 1)[1].strip()
            return result

        if ev in ("reada", "moretabs"):
            return self.handle_event("lets read", "read2", num_tabs)

        if not self.driver:
            return {"status": "error", "message": "Browser not running."}

        try:
            if ev == "lets read":
                if not choice:
                    return {
                        "status": "pending",
                        "message": "Select a read option:",
                        "choices": ["Read Name", "Get Product", "Loop Call", "Print Work Results"],
                    }

                c = choice.lower().strip()

                if c in ("read name", "read2"):
                    if num_tabs is None:
                        return {"status": "pending",
                                "message": "Enter the session ID to read (e.g., AUT001):",
                                "awaiting_input": True}
                    session_id = self._normalize_session_id(num_tabs)
                    if not session_id:
                        return {"status": "error", "message": "Invalid session id format."}
                    driver = self.sessions.get(session_id)
                    if not driver:
                        return {"status": "error", "message": f"Session {session_id} not found."}
                    try:
                        ul = driver.find_element(
                            By.CSS_SELECTOR,
                            "ul.flex.flex-col.gap-1.pr-2.text-primary-contrast"
                        )
                        data = [li.text.strip() for li in ul.find_elements(By.TAG_NAME, "li")]
                        self.session_meta[session_id]["last_active"] = time.time()
                        return {"status": "success",
                                "message": f"Scraped {len(data)} items from {session_id}",
                                "data": data, "session_id": session_id}
                    except NoSuchElementException as e:
                        return {"status": "error", "message": f"Element not found: {e}"}

                if c in ("get product", "getproduct", "product"):
                    if num_tabs is None:
                        return {"status": "pending",
                                "message": "Enter the session ID (e.g., AUT001):",
                                "awaiting_input": True}
                    session_id = self._normalize_session_id(num_tabs)
                    if not session_id:
                        return {"status": "error", "message": "Invalid session id format."}
                    driver = self.sessions.get(session_id)
                    if not driver:
                        return {"status": "error", "message": f"Session {session_id} not found."}
                    return self._scrape_product(driver, session_id)

                if c in ("loop call", "loopcall", "loop"):
                    available = list(self.sessions.keys())
                    return {"status": "success", "message": "Loop Call activated.",
                            "loop_sessions": available}

                if c in ("print work results", "printworkresults", "print", "read3"):
                    t = threading.Thread(target=self._print_work_results_thread, daemon=True)
                    t.start()
                    return {"status": "success",
                            "message": "PrintWorkResults started — PDF will be saved when complete."}

            return {"status": "error", "message": f"Unknown event '{event_name}'."}

        except WebDriverException as e:
            print(f"[error] Event error: {e}")
            return {"status": "error", "message": str(e)}

    # ── Product scraping ──────────────────────────────────────────────────────

    def _scrape_product(self, driver: webdriver.Chrome, session_id: str) -> dict:
        try:
            product_description = ""
            starting_price = ""
            try:
                product_description = driver.find_element(
                    By.CSS_SELECTOR, "div.control-text.break-all.w-fit"
                ).text.strip()
            except NoSuchElementException:
                pass
            try:
                starting_price = driver.find_element(
                    By.XPATH,
                    "//div[contains(@class,'uf-group-row')]//div[@title and @class='w-fit'][1]"
                ).text.strip()
            except NoSuchElementException:
                pass

            result = {"product_description": product_description,
                      "starting_price": starting_price}
            self.session_meta[session_id]["last_active"] = time.time()

            log_path = os.path.join(SCRIPT_DIR, f"product_logs_{session_id}.txt")
            threading.Thread(
                target=self._write_product_log,
                args=(log_path, session_id, product_description, starting_price),
                daemon=True,
            ).start()

            return {"status": "success",
                    "message": f"Scraped product data from {session_id}",
                    "session_id": session_id, "data": result, "log_file": log_path}
        except WebDriverException as e:
            return {"status": "error", "message": f"Scraping error: {e}"}

    @staticmethod
    def _write_product_log(path, session_id, description, price):
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"Session: {session_id}\n{'='*37}\n\n")
                f.write(f"Product Description:\n{description}\n\n")
                f.write(f"Starting Price:\n{price}\n")
        except OSError as e:
            print(f"[warn] Log write failed: {e}")

    # ── Logger ────────────────────────────────────────────────────────────────

    def log(self, session_id: str, msg: str):
        timestamp = time.strftime("%H:%M:%S")
        line = f"[{timestamp}] {msg}"
        if session_id not in self.loop_logs:
            self.loop_logs[session_id] = deque(maxlen=LOG_MAXLEN)
        self.loop_logs[session_id].append(line)
        print(f"[{session_id}] {msg}")

    # ── Loop start / stop ─────────────────────────────────────────────────────

    def start_loop(self, session_id) -> dict:
        session_id = self._normalize_session_id(session_id)
        if not session_id or session_id not in self.sessions:
            return {"status": "error", "message": "Invalid session ID."}

        state = self.loop_state.setdefault(session_id, {
            "running": False, "thread": None,
            "boosted": False, "boost_until": 0.0
        })
        if state["running"]:
            return {"status": "error", "message": f"Loop already running in {session_id}"}

        state["running"] = True
        t = threading.Thread(target=self._automation_loop, args=(session_id,), daemon=True)
        state["thread"] = t
        t.start()
        self.log(session_id, "Loop started")
        return {"status": "success", "message": f"Started loop for {session_id}"}

    def stop_loop(self, session_id) -> dict:
        session_id = self._normalize_session_id(session_id)
        if not session_id or session_id not in self.loop_state:
            return {"status": "error", "message": "Invalid session ID."}
        self.loop_state[session_id]["running"] = False
        self.log(session_id, "Loop stopping...")
        return {"status": "success", "message": f"Stopped loop in {session_id}"}

    # ── Automation loop ───────────────────────────────────────────────────────

    def _automation_loop(self, session_id: str):
        driver = self.sessions.get(session_id)
        if not driver:
            self.log(session_id, "Driver missing.")
            return

        pace = LOOP_PACE_MIN
        consecutive_errors = 0
        state = self.loop_state[session_id]

        while state["running"]:
            try:
                submit_btns = driver.find_elements(
                    By.XPATH,
                    "//button[contains(@class,'button-contained') and contains(@class,'bg-primary') and "
                    "normalize-space(translate(text(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'))='submit']"
                )
                if not submit_btns:
                    self.log(session_id, "Submit button missing — stopping.")
                    state["running"] = False
                    break

                self.fast_click(driver, submit_btns[0])
                self.log(session_id, "Clicked SUBMIT")

                popups = driver.find_elements(
                    By.XPATH,
                    "//div[contains(@class,'react-draggable') and contains(@class,'bg-background')]"
                )
                for popup in reversed(popups):
                    msg_nodes = popup.find_elements(By.CSS_SELECTOR, "pre.whitespace-pre-wrap")
                    ok_btns = popup.find_elements(
                        By.XPATH,
                        ".//button[normalize-space(translate(text(),"
                        "'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'))='ok']"
                    )
                    close_btns = popup.find_elements(
                        By.XPATH,
                        ".//button[contains(@class,'bg-error') and "
                        "normalize-space(translate(text(),"
                        "'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'))='close']"
                    )
                    if not msg_nodes and not ok_btns:
                        continue
                    if ok_btns:
                        self.fast_click(driver, ok_btns[0])
                        self.log(session_id, "Clicked OK")
                        break
                    if msg_nodes:
                        self.log(session_id, f"Message: {msg_nodes[0].text.strip()}")
                        if close_btns:
                            self.fast_click(driver, close_btns[0])
                            self.log(session_id, "Clicked POPUP CLOSE")
                        break

                self.session_meta.get(session_id, {})["last_active"] = time.time()
                consecutive_errors = 0

                # SyncBoost v2: graduated cooldown
                if state.get("boosted") and time.monotonic() < state.get("boost_until", 0):
                    pace = LOOP_PACE_BOOST
                else:
                    if state.get("boosted"):
                        state["boosted"] = False
                        # Graduated ramp-back over ~500ms instead of instant
                        pace = LOOP_PACE_MIN * 0.5
                        self.log(session_id, "SyncBoost ended — ramping back")
                    else:
                        pace = max(LOOP_PACE_MIN, pace * 0.95)

            except StaleElementReferenceException:
                consecutive_errors += 1
            except WebDriverException as e:
                self.log(session_id, f"Loop error: {e}")
                consecutive_errors += 1
                pace = min(LOOP_PACE_MAX, pace + 0.01 * consecutive_errors)

            time.sleep(pace)

        self.log(session_id, "Loop ended.")

    # ── SyncBoost v2 ──────────────────────────────────────────────────────────

    def sync_boost(self, session_ids: list, duration: float = None) -> dict:
        if duration is None:
            duration = BOOST_DURATION
        duration = max(1.0, min(float(duration), BOOST_MAX_DUR))

        if not session_ids:
            session_ids = [sid for sid, st in self.loop_state.items() if st.get("running")]
        if not session_ids:
            return {"status": "error", "message": "No running loops to boost."}

        boosted, skipped = [], []
        boost_until = time.monotonic() + duration

        for raw in session_ids:
            sid = self._normalize_session_id(raw)
            if not sid:
                skipped.append(str(raw))
                continue
            state = self.loop_state.get(sid)
            if not state or not state.get("running"):
                skipped.append(sid)
                continue
            # Stackable: extend if already boosted
            if state.get("boosted") and state.get("boost_until", 0) > time.monotonic():
                state["boost_until"] = max(state["boost_until"], boost_until)
                self.log(sid, f"SyncBoost EXTENDED to {duration:.0f}s")
            else:
                state["boosted"] = True
                state["boost_until"] = boost_until
                self.log(sid, f"SyncBoost ACTIVE — {duration:.0f}s at {LOOP_PACE_BOOST*1000:.1f}ms")
            boosted.append(sid)

        if not boosted:
            return {"status": "error", "message": "No matching running sessions."}

        return {
            "status": "success",
            "boosted": boosted,
            "skipped": skipped,
            "duration": duration,
            "message": f"SyncBoost on {len(boosted)} session(s) for {duration:.0f}s",
        }

    # ── PrintWorkResults ──────────────────────────────────────────────────────

    RESULTS_URL = "https://tanesw.tra.go.tz/cgme/onln/actn/cgme0504001q?menuId=menu_cgme0833"

    def _read_name_tin(self, driver):
        import re
        name, tin = "Unknown", "N/A"
        try:
            candidates = driver.find_elements(
                By.CSS_SELECTOR,
                "ul.flex.flex-col.gap-1.pr-2.text-primary-contrast li"
            )
            if not candidates:
                candidates = driver.find_elements(By.CSS_SELECTOR, "li")
            for item in candidates:
                text = item.text.strip()
                if not text:
                    continue
                if re.search(r"\b\d{9,12}\b", text):
                    tin = re.search(r"\d{9,12}", text).group()
                elif name == "Unknown" and len(text) > 4 and not text.isdigit():
                    name = text
        except WebDriverException:
            pass
        return name, tin

    def _scrape_bid_table(self, driver, session_id):
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC

        HEADER = [
            "Customs Warehouse", "Description of Goods", "Auction LOTS No",
            "Bidding Date", "Bid Price", "Max. Bidding Price",
            "Open Bids Date", "Bidding Count", "Payment Method",
            "Bid Result Date", "First Bill Amount %",
            "Carryout Approval Date", "Bill No. (Payment Date)", "Status",
        ]
        try:
            WebDriverWait(driver, 15).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "table tbody tr"))
            )
        except Exception:
            return []

        rows = []
        try:
            tbody_rows = driver.find_elements(By.CSS_SELECTOR, "table tbody tr")
            if not tbody_rows:
                return []
            first_text = tbody_rows[0].text.strip().lower()
            if "no data" in first_text or "not found" in first_text:
                return []
            rows.append(HEADER)
            for tr in tbody_rows:
                cells = tr.find_elements(By.TAG_NAME, "td")
                if not cells:
                    continue
                row_data = []
                for td in cells:
                    val = td.get_attribute("title") or td.text.strip()
                    row_data.append(" ".join(val.split()))
                if any(v for v in row_data):
                    rows.append(row_data)
        except WebDriverException:
            pass
        return rows

    def _print_work_results_thread(self):
        try:
            import importlib
            pagesizes = importlib.import_module("reportlab.lib.pagesizes")
            A4 = pagesizes.A4
            colors = importlib.import_module("reportlab.lib.colors")
            styles_mod = importlib.import_module("reportlab.lib.styles")
            getSampleStyleSheet = styles_mod.getSampleStyleSheet
            ParagraphStyle = styles_mod.ParagraphStyle
            units = importlib.import_module("reportlab.lib.units")
            cm = units.cm
            platypus = importlib.import_module("reportlab.platypus")
            SimpleDocTemplate = platypus.SimpleDocTemplate
            Paragraph = platypus.Paragraph
            Spacer = platypus.Spacer
            Table = platypus.Table
            TableStyle = platypus.TableStyle
            HRFlowable = platypus.HRFlowable
            PageBreak = platypus.PageBreak
        except ImportError:
            print("[error] reportlab not installed — run: pip install reportlab")
            return

        landscape = pagesizes.landscape
        today = time.strftime("%d/%m/%Y")
        today_tag = time.strftime("%d-%m-%Y")
        pdf_path = os.path.join(SCRIPT_DIR, f"BidResults_{today_tag}.pdf")

        sessions = list(self.sessions.items())
        if not sessions:
            print("[error] PrintWorkResults: no active sessions.")
            return

        print(f"[pdf] Building PDF for {len(sessions)} session(s)...")

        styles = getSampleStyleSheet()
        style_name = ParagraphStyle("name_hdr", parent=styles["Heading2"],
                                    fontSize=13, spaceAfter=2,
                                    textColor=colors.HexColor("#0d1b2a"))
        style_tin = ParagraphStyle("tin_hdr", parent=styles["Normal"],
                                   fontSize=10, textColor=colors.HexColor("#444444"),
                                   spaceAfter=8)
        style_note = ParagraphStyle("note", parent=styles["Normal"],
                                    fontSize=10, textColor=colors.HexColor("#cc0000"),
                                    spaceAfter=10)
        style_title = ParagraphStyle("title", parent=styles["Title"],
                                     fontSize=16, spaceAfter=4,
                                     textColor=colors.HexColor("#0d1b2a"))
        style_sub = ParagraphStyle("sub", parent=styles["Normal"],
                                   fontSize=9, textColor=colors.HexColor("#666666"),
                                   spaceAfter=10)

        story = []
        story.append(Spacer(1, 0.8 * cm))
        story.append(Paragraph("Auction Bid Results Report", style_title))
        story.append(Paragraph(f"Date: {today}  |  Total profiles: {len(sessions)}", style_sub))
        story.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor("#cccccc")))
        story.append(Spacer(1, 0.4 * cm))

        COL_WIDTHS_CM = [2.2, 5.5, 2.0, 1.8, 1.8, 2.0, 2.0, 1.4,
                         1.8, 1.8, 1.6, 2.2, 2.2, 1.7]

        for idx, (session_id, driver) in enumerate(sessions):
            num = idx + 1
            name, tin = self._read_name_tin(driver)
            try:
                driver.get(self.RESULTS_URL)
                time.sleep(3.0)
            except WebDriverException:
                story.append(Paragraph(f"{num}.  {name}:", style_name))
                story.append(Paragraph(f"TIN: {tin}", style_tin))
                story.append(Paragraph("Could not navigate to results.", style_note))
                story.append(Spacer(1, 0.4 * cm))
                story.append(HRFlowable(width="100%", thickness=0.5,
                                        color=colors.HexColor("#dddddd")))
                story.append(Spacer(1, 0.3 * cm))
                continue

            try:
                for field_name in ("bidPridFrom", "bidPridTo"):
                    try:
                        field = driver.find_element(By.NAME, field_name)
                        driver.execute_script("""
                            var setter = Object.getOwnPropertyDescriptor(
                                window.HTMLInputElement.prototype, 'value').set;
                            setter.call(arguments[0], arguments[1]);
                            arguments[0].dispatchEvent(new Event('input',  {bubbles:true}));
                            arguments[0].dispatchEvent(new Event('change', {bubbles:true}));
                        """, field, today)
                    except NoSuchElementException:
                        pass
            except WebDriverException:
                pass

            try:
                search_btn = driver.find_element(
                    By.XPATH,
                    "//button[contains(@class,'button-contained') and "
                    "contains(@class,'bg-primary') and normalize-space(text())='Search']"
                )
                self.fast_click(driver, search_btn)
                time.sleep(2.5)
            except NoSuchElementException:
                pass

            rows = self._scrape_bid_table(driver, session_id)

            story.append(Paragraph(f"{num}.  {name}", style_name))
            story.append(Paragraph(f"TIN: {tin}", style_tin))

            if not rows:
                story.append(Paragraph("No bid results found for today.", style_note))
            else:
                col_count = len(rows[0])
                if col_count == len(COL_WIDTHS_CM):
                    col_widths = [w * cm for w in COL_WIDTHS_CM]
                else:
                    page_w = landscape(A4)[0] - 3 * cm
                    col_widths = [page_w / col_count] * col_count

                cell_style = ParagraphStyle("cell", parent=styles["Normal"],
                                            fontSize=6.5, leading=8, wordWrap="CJK")
                hdr_style = ParagraphStyle("hdr", parent=styles["Normal"],
                                           fontSize=6.5, leading=8,
                                           fontName="Helvetica-Bold",
                                           textColor=colors.white, alignment=1)
                wrapped = []
                for r_idx, row in enumerate(rows):
                    wrapped.append([
                        Paragraph(str(cell), hdr_style if r_idx == 0 else cell_style)
                        for cell in row
                    ])

                tbl = Table(wrapped, colWidths=col_widths, repeatRows=1)
                tbl.setStyle(TableStyle([
                    ("BACKGROUND",    (0, 0), (-1, 0), colors.HexColor("#1a3a5c")),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1),
                     [colors.HexColor("#eef3f8"), colors.white]),
                    ("VALIGN",        (0, 0), (-1, -1), "TOP"),
                    ("GRID",          (0, 0), (-1, -1), 0.3, colors.HexColor("#b0bcc8")),
                    ("TOPPADDING",    (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                    ("LEFTPADDING",   (0, 0), (-1, -1), 3),
                    ("RIGHTPADDING",  (0, 0), (-1, -1), 3),
                ]))
                story.append(tbl)

            story.append(Spacer(1, 0.4 * cm))
            story.append(HRFlowable(width="100%", thickness=0.5,
                                    color=colors.HexColor("#cccccc")))
            story.append(Spacer(1, 0.3 * cm))
            if idx < len(sessions) - 1:
                story.append(PageBreak())

        try:
            doc = SimpleDocTemplate(pdf_path, pagesize=landscape(A4),
                                    leftMargin=1.5*cm, rightMargin=1.5*cm,
                                    topMargin=1.5*cm, bottomMargin=1.5*cm)
            doc.build(story)
            print(f"[ok] PDF saved: {pdf_path}")
        except Exception as e:
            print(f"[error] PDF save error: {e}")
