#!/usr/bin/env python3
"""Inactivity monitor: suspends the machine after idle time; exposes control endpoints (/wol-ack, /keep-alive, /idle-threshold, /monitor-inactivity/stop)."""
import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException

from common.conf_manager import cfg

ACTIVITY_PATH = Path("/tmp/activity.lock")
API_PORT = int(getattr(cfg.common.llm_gateway, "activity_port", None) or 58002)
DEFAULT_IDLE_THRESHOLD_S = 120
IDLE_THRESHOLD_S = DEFAULT_IDLE_THRESHOLD_S
POLL_INTERVAL_S = 10
SUSPEND_DELAY_S = 30

logger = logging.getLogger(__name__)

app = FastAPI()

_monitor_lock = threading.Lock()
_monitor_started = False
_monitor_stop_event = None
_suspend_proc = None


def is_inactive():
    idle_for = time.time() - ACTIVITY_PATH.stat().st_mtime
    logger.info(f'last activity at {idle_for}')
    return idle_for >= IDLE_THRESHOLD_S


def arm_suspend():
    global _suspend_proc
    _suspend_proc = subprocess.Popen(
        ['bash', '-c', f'sleep {SUSPEND_DELAY_S} && sudo systemctl suspend'],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    logger.info(f'suspend armed for {SUSPEND_DELAY_S} seconds from now')


def monitor_inactivity(stop_event: threading.Event | None = None):
    stop_event = stop_event if stop_event is not None else threading.Event()
    ACTIVITY_PATH.touch()
    logger.info('monitoring for inactivity')
    while True:
        if not ACTIVITY_PATH.exists():
            logger.info(f'{ACTIVITY_PATH} missing — exiting')
            return 0
        if is_inactive():
            arm_suspend()
            logger.info('exiting')
            return 0
        logger.info('activity detected')
        if stop_event.wait(POLL_INTERVAL_S):
            logger.info('stop requested — exiting')
            return 0


def _monitor_runner(stop_event):
    global _monitor_started
    try:
        monitor_inactivity(stop_event)
    finally:
        with _monitor_lock:
            _monitor_started = False


def start_monitor():
    global _monitor_started, _monitor_stop_event
    with _monitor_lock:
        if _monitor_started:
            logger.info('inactivity monitor already running')
            return False
        stop_event = _monitor_stop_event = threading.Event()
        _monitor_started = True
    threading.Thread(target=_monitor_runner, args=(stop_event,), daemon=True, name='inactivity-monitor').start()
    logger.info('inactivity monitor started')
    return True


def stop_monitor() -> bool:
    global _suspend_proc
    with _monitor_lock:
        running = _monitor_started
        stop_event = _monitor_stop_event
    if stop_event is not None:
        stop_event.set()
    if _suspend_proc is not None and _suspend_proc.poll() is None:
        _suspend_proc.terminate()
        logger.info('pending suspend cancelled')
    _suspend_proc = None
    logger.info(f'inactivity monitor stop requested (was running: {running})')
    return running


@app.post("/wol-ack")
def wol_ack():
    start_monitor()
    return {"status": "ok"}

@app.post("/keep-alive")
def keep_alive():
    ACTIVITY_PATH.touch()
    start_monitor()
    return {"status": "ok"}

@app.post("/idle-threshold")
def set_idle_threshold(seconds: int):
    global IDLE_THRESHOLD_S
    if seconds <= 0:
        raise HTTPException(status_code=400, detail="seconds must be a positive integer")
    IDLE_THRESHOLD_S = seconds
    logger.info(f'IDLE_THRESHOLD_S set to {IDLE_THRESHOLD_S}s')
    return {"status": "ok", "idle_threshold_s": IDLE_THRESHOLD_S}

@app.post("/idle-threshold/reset")
def reset_idle_threshold():
    global IDLE_THRESHOLD_S
    IDLE_THRESHOLD_S = DEFAULT_IDLE_THRESHOLD_S
    logger.info(f'IDLE_THRESHOLD_S reset to {DEFAULT_IDLE_THRESHOLD_S}s')
    return {"status": "ok", "idle_threshold_s": IDLE_THRESHOLD_S}

@app.post("/monitor-inactivity/stop")
def stop_inactivity_monitor():
    return {"status": "ok", "stopped": stop_monitor()}

if __name__ == '__main__':
    if '--serve' in sys.argv:
        import uvicorn
        uvicorn.run(app, host="0.0.0.0", port=API_PORT)
    else:
        raise SystemExit(monitor_inactivity())