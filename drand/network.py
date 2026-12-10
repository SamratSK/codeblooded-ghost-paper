"""Run our own 3-node drand network on this machine (any 2 nodes make a round).

    uv run python drand/network.py        # first run sets up the keys; Ctrl+C stops

All three nodes on one laptop shows the mechanism; in a real exam each node belongs
to a different organisation.
"""
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DRAND = HERE / "bin" / "drand-local.exe"
HELPER = HERE / "bin" / "tlockhelper.exe"
STATE = HERE / "state"
SCHEME = "bls-unchained-g1-rfc9380"   # the scheme tlock needs
NODES = [(f"127.0.0.1:{8201 + i}", str(8891 + i), STATE / f"node{i + 1}") for i in range(3)]
PERIOD, THRESHOLD = "3s", "2"


def drand(*args):
    done = subprocess.run([DRAND, *map(str, args)], capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"drand {args[0]} {args[1]}: {(done.stderr or done.stdout)[-500:]}")
    return done.stdout


def info(node=NODES[0][0]):
    done = subprocess.run([HELPER, "info", "-node", node], capture_output=True, text=True, timeout=20)
    return json.loads(done.stdout) if done.returncode == 0 else None


def start():
    """Start the nodes; run the key ceremony the first time. -> (processes, chain info)"""
    fresh = not (STATE / "ready").exists()
    if fresh:
        shutil.rmtree(STATE, ignore_errors=True)
        for address, control, folder in NODES:
            folder.mkdir(parents=True)
            drand("generate-keypair", "--folder", folder, "--control", control,
                  "--scheme", SCHEME, "--id", "default", address)
    processes = []
    for address, control, folder in NODES:
        log = open(folder / "node.log", "a")
        processes.append(subprocess.Popen(
            [DRAND, "start", "--folder", folder, "--control", control, "--private-listen", address],
            stdout=log, stderr=log))
    try:
        time.sleep(3)
        if fresh:
            leader = NODES[0][1]
            proposal = STATE / "proposal.toml"
            joiners = [x for address, _, _ in NODES for x in ("--joiner", address)]
            drand("dkg", "generate-proposal", "--control", leader, "--id", "default",
                  "--out", proposal, *joiners)
            drand("dkg", "init", "--control", leader, "--id", "default", "--proposal", proposal,
                  "--scheme", SCHEME, "--period", PERIOD, "--threshold", THRESHOLD,
                  "--catchup-period", "1s", "--genesis-delay", "25s")
            for _, control, _ in NODES[1:]:
                drand("dkg", "join", "--control", control, "--id", "default")
            drand("dkg", "execute", "--control", leader, "--id", "default")
        for _ in range(90):
            chain = info()
            if chain and time.time() > chain["genesis"] + 4:
                (STATE / "ready").write_text(chain["chain"])
                return processes, chain
            time.sleep(1)
        raise RuntimeError("drand network did not come up; see drand/state/node1/node.log")
    except BaseException:
        stop(processes)          # never leave nodes running behind
        raise


def stop(processes):
    for p in processes:
        p.terminate()
    for p in processes:
        p.wait(timeout=10)


if __name__ == "__main__":
    running, chain = start()
    print("drand network up:", chain, flush=True)
    try:
        while all(p.poll() is None for p in running):
            time.sleep(1)
        sys.exit("a drand node exited")
    except KeyboardInterrupt:
        pass
    finally:
        stop(running)
