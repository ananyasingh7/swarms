# ABOUTME: Puts the server package on sys.path for the regression bench.
# ABOUTME: Importing this module is the whole effect; regression_bench.py imports it before swarm.
import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))
