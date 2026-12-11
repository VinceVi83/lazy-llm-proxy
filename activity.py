from pathlib import Path
import logging
import subprocess
from fastapi import FastAPI

from common.conf_manager import cfg

logger = logging.getLogger(__name__)
ACTIVITY_FILE = Path("/tmp/activity.lock")

app = FastAPI()


def mark_activity():
    """
    Refreshes the activity lock file so auto-suspend knows the machine is in use.
    """
    ACTIVITY_FILE.write_text("")


@app.get("/health")
async def health():
    """
    Health check that also counts as activity.

    Returns:
        dict: {"status": "ok"}
    """
    mark_activity()
    return {"status": "ok"}


@app.post("/wol-ack")
def wol_ack():
    """
    Confirms the machine was woken by WOL, marks activity and launches auto-suspend.

    Returns:
        dict: {"status": "ok"}
    """
    mark_activity()
    try:
        script_path = Path(__file__).parent / "auto-suspend.py"
        subprocess.Popen(
            [cfg.conf.python_path, str(script_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        logger.info(f"Launched auto-suspend.py via wol-ack using {cfg.conf.python_path}")
    except Exception as e:
        logger.error(f"Failed to launch auto-suspend.py: {e}")
    return {"status": "ok"}