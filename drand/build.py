"""Build drand tooling into drand/bin. Needs Go.

    uv run python drand/build.py --helper-only   # public Quicknet
    uv run python drand/build.py                 # local drand network

drand is built with `conn_insecure` (no TLS between nodes): for local nodes only.
"""
import argparse
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BIN = HERE / "bin"

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--helper-only", action="store_true", help="Build the public Quicknet helper without local nodes")
args = parser.parse_args()

BIN.mkdir(exist_ok=True)
if not args.helper_only:
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["go", "install", "-tags", "conn_insecure", "github.com/drand/drand/v2/cmd/drand@v2.1.9"],
                       check=True, env=os.environ | {"GOBIN": tmp})
        shutil.move(next(Path(tmp).glob("drand*")), BIN / "drand-local.exe")
subprocess.run(["go", "build", "-mod=mod", "-o", str(BIN / "tlockhelper.exe"), "."], check=True, cwd=HERE / "helper")
print("built", BIN)
