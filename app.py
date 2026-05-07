"""
app.py — VeR3 Flask server (macOS production)

New endpoints:
  POST /relay_start   — Start relay pattern
  POST /relay_stop    — Stop relay
  GET  /relay_status  — Current relay state
  POST /sync_boost    — Enhanced: accepts optional "duration" param, stackable

Run:
  Dev:   python app.py
  Prod:  gunicorn -w 1 -k gthread --threads 16 --bind 127.0.0.1:5050 app:app
"""

import os

from flask import Flask, request, jsonify
from flask_cors import CORS
from backend_ai import BrowserHandler

HOST = os.getenv("VER3_HOST", "127.0.0.1")
PORT = int(os.getenv("VER3_PORT", "5050"))

app = Flask(__name__)

CORS(app, resources={r"/*": {"origins": [
    "http://127.0.0.1:8000",
    "http://localhost:8000",
    "http://127.0.0.1:5500",
    "http://localhost:5500",
    "null",
]}})

browser = BrowserHandler()


# ── Health / status ───────────────────────────────────────────────────────────

@app.get("/status")
def status():
    return jsonify({
        "status": "ok",
        "active_sessions": list(browser.sessions.keys()),
        "session_count": len(browser.sessions),
        "relay": browser.relay.status,
    })


# ── Browser lifecycle ─────────────────────────────────────────────────────────

@app.post("/start")
def start():
    return jsonify(browser.start_browser())


@app.post("/confirm")
def confirm():
    data = request.get_json(silent=True) or {}
    visible = str(data.get("visible", "")).lower() == "y"
    return jsonify(browser.confirm_visibility(visible))


@app.post("/stop")
def stop():
    return jsonify(browser.stop_browser())


# ── Session close ─────────────────────────────────────────────────────────────

@app.post("/close_all")
def close_all():
    return jsonify(browser.close_all_sessions())


@app.post("/close_specific")
def close_specific():
    data = request.get_json(silent=True) or {}
    return jsonify(browser.close_specific_session(data.get("session_id")))


# ── Trigger ───────────────────────────────────────────────────────────────────

@app.post("/trigger")
def trigger():
    data = request.get_json(silent=True) or {}
    return jsonify(browser.handle_event(
        data.get("command", ""),
        data.get("choice"),
        data.get("session_id"),
    ))


# ── Logs ──────────────────────────────────────────────────────────────────────

@app.post("/logs")
def logs():
    data = request.get_json(silent=True) or {}
    normalized = browser._normalize_session_id(data.get("session_id"))
    if not normalized:
        return jsonify({"status": "error", "logs": [], "message": "Invalid session id"})
    raw_logs = browser.loop_logs.get(normalized, [])
    return jsonify({
        "status": "success",
        "session_id": normalized,
        "logs": list(raw_logs),
    })


# ── Loop control ──────────────────────────────────────────────────────────────

@app.post("/loop_start")
def loop_start():
    data = request.get_json(silent=True) or {}
    return jsonify(browser.start_loop(data.get("session_id")))


@app.post("/loop_stop")
def loop_stop():
    data = request.get_json(silent=True) or {}
    return jsonify(browser.stop_loop(data.get("session_id")))


@app.post("/loop_log")
def loop_log():
    data = request.get_json(silent=True) or {}
    normalized = browser._normalize_session_id(data.get("session_id"))
    if not normalized:
        return jsonify({"status": "error", "message": "Invalid session id"})
    raw_logs = browser.loop_logs.get(normalized, [])
    if not raw_logs:
        return jsonify({"status": "pending", "message": "No logs yet"})
    return jsonify({
        "status": "success",
        "last_line": raw_logs[-1],
        "session_id": normalized,
    })


# ── SyncBoost v2 ─────────────────────────────────────────────────────────────

@app.post("/sync_boost")
def sync_boost():
    data = request.get_json(silent=True) or {}
    session_ids = data.get("session_ids", [])
    duration = data.get("duration", None)
    return jsonify(browser.sync_boost(session_ids, duration))


# ── Relay ─────────────────────────────────────────────────────────────────────

@app.post("/relay_start")
def relay_start():
    data = request.get_json(silent=True) or {}
    return jsonify(browser.relay.start(
        session_ids=data.get("session_ids", []),
        pattern=data.get("pattern", "round_robin"),
        interval_ms=data.get("interval_ms", 200),
        repeat=data.get("repeat", 0),
        delay_ms=data.get("delay_ms", 100),
    ))


@app.post("/relay_stop")
def relay_stop():
    return jsonify(browser.relay.stop())


@app.get("/relay_status")
def relay_status():
    return jsonify(browser.relay.status)


# ── Print ─────────────────────────────────────────────────────────────────────

@app.post("/print_results")
def print_results():
    import threading
    t = threading.Thread(target=browser._print_work_results_thread, daemon=True)
    t.start()
    return jsonify({
        "status": "success",
        "message": "Printing started. PDF will be saved when complete."
    })


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app.run(debug=False, threaded=True, host=HOST, port=PORT)
