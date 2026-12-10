"""Build our drand node and the tlock helper into drand/bin. Needs Go.

    uv run python drand/build.py

drand is built with `conn_insecure` (no TLS between nodes): for local nodes only.
"""
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BIN = HERE / "bin"

BIN.mkdir(exist_ok=True)
with tempfile.TemporaryDirectory() as tmp:
    subprocess.run(["go", "install", "-tags", "conn_insecure", "github.com/drand/drand/v2/cmd/drand@v2.1.9"],
                   check=True, env=os.environ | {"GOBIN": tmp})
    shutil.move(next(Path(tmp).glob("drand*")), BIN / "drand-local.exe")
subprocess.run(["go", "build", "-o", str(BIN / "tlockhelper.exe"), "."], check=True, cwd=HERE / "helper")
print("built", BIN)
