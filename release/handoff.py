"""Prepare a release, import trustee shares, and open a centre paper offline."""

import argparse
import base64
import binascii
from hashlib import sha256
from hmac import compare_digest
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from cryptography.exceptions import InvalidTag

from . import PACKAGE_SIZE, TOKEN_SIZE, DrandLock, LocalClock, Sealer, TooEarly, make_token, open_master, open_paper


TRUSTEES = range(1, 6)
APPROVALS_NEEDED = 3
DEMO_MODE = "local-clock-demo"
DRAND_MODE = "drand"
QUICKNET_MODE = "drand-quicknet"


def _encode(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode(value, name, length=None):
    if not isinstance(value, str):
        raise ValueError(f"Invalid {name}")
    try:
        result = base64.b64decode(value.strip(), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        raise ValueError(f"Invalid {name}") from None
    if not result or (length is not None and len(result) != length):
        raise ValueError(f"Invalid {name} length")
    return result


def read_json(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {Path(path).name}")
    return data


def _write_private(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
        json.dump(data, out)
        out.write("\n")


def _basename(centre, kind):
    return f"centre-{centre:03d}.{kind}.json"


def _safe_int(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def _timelock(state):
    if state["mode"] == DEMO_MODE:
        return LocalClock(_decode(state["clock_secret"], "local clock secret", 32), clock=time.time)
    if state["mode"] == DRAND_MODE:
        return DrandLock(chain=state["chain"])
    if state["mode"] == QUICKNET_MODE:
        return DrandLock.quicknet()
    raise ValueError("Unknown release mode")


def prepare_release(bank, batch, directory, centres, unlock_at, exam=1, *, local_clock=False, quicknet=False):
    """Verify a frozen batch and export private, per-recipient files."""
    from papers.matrix import validate_batch

    certificate = validate_batch(bank, batch)
    if not certificate["valid"]:
        raise ValueError("Batch certification failed: " + "; ".join(certificate["errors"][:3]))
    if not _safe_int(exam, 0, 65535) or type(unlock_at) is not int or unlock_at <= time.time():
        raise ValueError("Expected a valid exam number and a future release time")

    papers = {paper["centre"]: paper for paper in batch["papers"]}
    centres = list(centres)
    if not centres or any(not _safe_int(c, 0, 65535) or c not in papers for c in centres):
        raise ValueError("Select at least one centre from the certified batch")
    if len(set(centres)) != len(centres):
        raise ValueError("Select each centre only once")

    directory = Path(directory)
    if directory.exists():
        raise FileExistsError(f"Release directory already exists: {directory}")
    directory.parent.mkdir(parents=True, exist_ok=True)
    if local_clock and quicknet:
        raise ValueError("Choose either Quicknet or the local rehearsal clock")
    if local_clock:
        lock = LocalClock(clock=time.time)
        state = {"mode": DEMO_MODE, "clock_secret": _encode(lock.secret)}
    else:
        if not (DrandLock.DRAND / "bin" / "tlockhelper.exe").is_file():
            raise FileNotFoundError("Build the helper with uv run python drand/build.py --helper-only"
                                    if quicknet else "Build drand with uv run python drand/build.py")
        if quicknet:
            lock = DrandLock.quicknet()
            state = {"mode": QUICKNET_MODE}
        else:
            if not (DrandLock.DRAND / "state" / "ready").is_file():
                raise FileNotFoundError("Start the local network with python drand/network.py and wait for it to be ready")
            lock = DrandLock()
            state = {"mode": DRAND_MODE, "chain": lock.chain}

    sealer = Sealer(exam, unlock_at, lock)
    release_id = os.urandom(16).hex()
    state.update({"release_id": release_id, "public": sealer.public, "round": batch["round"],
                  "centres": {str(centre): papers[centre]["variant"] for centre in centres},
                  "share_digests": {str(share[0]): sha256(share).hexdigest() for share in sealer.shares}})
    questions = {q["id"]: q for q in bank}
    manifest = {key: sealer.public[key] for key in ("exam", "t", "verify_key")}

    with TemporaryDirectory(prefix=".sealing-", dir=directory.parent) as staging:
        release = Path(staging) / "release"
        release.mkdir(mode=0o700)
        for subdirectory in ("centres", "trustees", "approvals"):
            (release / subdirectory).mkdir(mode=0o700)
        _write_private(release / "organizer.json", state)
        for share in sealer.shares:
            _write_private(release / "trustees" / f"trustee-{share[0]}.json",
                           {"release_id": release_id, "trustee": share[0], "share": _encode(share)})
        for centre in centres:
            paper = papers[centre]
            content = {"questions": [
                {"text": questions[q]["text"], "options": [questions[q]["options"][i] for i in order]}
                for q, order in zip(paper["questions"], paper["option_order"], strict=True)
            ]}
            key = os.urandom(32)
            blob = sealer.package(content, centre, paper["round"], paper["variant"])
            _write_private(release / "centres" / _basename(centre, "package"),
                           {"release_id": release_id, "centre": centre, "round": paper["round"],
                            "variant": paper["variant"], "manifest": manifest, "ciphertext": _encode(blob)})
            _write_private(release / "centres" / _basename(centre, "credential"),
                           {"release_id": release_id, "centre": centre, "exam": exam,
                            "verify_key": manifest["verify_key"], "centre_key": _encode(key)})
        release.rename(directory)
    return release_status(directory)


def _checked_share(state, artifact):
    if not isinstance(artifact, dict) or artifact.get("release_id") != state["release_id"]:
        raise ValueError("Trustee share belongs to a different release")
    trustee = artifact.get("trustee")
    if not _safe_int(trustee, 1, 5):
        raise ValueError("Invalid trustee number")
    share = _decode(artifact.get("share"), "trustee share")
    if share[0] != trustee or not compare_digest(sha256(share).hexdigest(), state["share_digests"][str(trustee)]):
        raise ValueError("Trustee share did not match this release's recorded commitment")
    return trustee, share


def validate_approval(directory, artifact):
    """Check a submitted share without recording it."""
    state = read_json(Path(directory) / "organizer.json")
    trustee, _ = _checked_share(state, artifact)
    return trustee


def _approvals(directory, state):
    shares = {}
    for trustee in TRUSTEES:
        path = directory / "approvals" / f"trustee-{trustee}.json"
        if path.is_file():
            recorded, share = _checked_share(state, read_json(path))
            if recorded != trustee:
                raise ValueError("Approval file has the wrong trustee number")
            shares[trustee] = share
    return shares


def import_approval(directory, artifact):
    directory = Path(directory)
    state = read_json(directory / "organizer.json")
    trustee, share = _checked_share(state, artifact)
    target = directory / "approvals" / f"trustee-{trustee}.json"
    with TemporaryDirectory(prefix=".approval-", dir=target.parent) as staging:
        staged = Path(staging) / "share.json"
        _write_private(staged, {"release_id": state["release_id"], "trustee": trustee, "share": _encode(share)})
        try:
            os.link(staged, target)
        except FileExistsError:
            _checked_share(state, read_json(target))
            return False
    return True


def release_status(directory):
    directory = Path(directory)
    state = read_json(directory / "organizer.json")
    return {"release_id": state["release_id"], "exam": state["public"]["exam"],
            "round": state["round"], "unlock_at": state["public"]["t"], "mode": state["mode"],
            "approved": list(_approvals(directory, state)), "required": APPROVALS_NEEDED,
            "centres": sorted(map(int, state["centres"]))}


def sealed_drand_round(directory):
    """Read the exact round from the Quicknet ciphertext written at sealing."""
    state = read_json(Path(directory) / "organizer.json")
    if state["mode"] == DEMO_MODE:
        return None
    if state["mode"] != QUICKNET_MODE:
        raise ValueError("Expected a Quicknet release")
    lines = bytes.fromhex(state["public"]["box"]).split(b"\n", 2)
    if len(lines) < 3 or lines[0] != b"age-encryption.org/v1":
        raise ValueError("Missing tlock ciphertext header")
    stanza = lines[1].split()
    if (len(stanza) != 4 or stanza[:2] != [b"->", b"tlock"] or not stanza[2].isdigit()
            or int(stanza[2]) <= 0 or stanza[3] != DrandLock.QUICKNET_CHAIN.encode("ascii")):
        raise ValueError("Missing pinned Quicknet round in ciphertext")
    return int(stanza[2])


def time_gate_ready(directory):
    """Check the embedded time lock without opening the trustee-encrypted master key."""
    state = read_json(Path(directory) / "organizer.json")
    public = state["public"]
    try:
        _timelock(state).unlock(bytes.fromhex(public["box"]), public["t"])
    except TooEarly:
        return False
    return True


def issue_tokens(directory, centres):
    """Open a single exam's release gates once and issue one token per requested centre."""
    directory = Path(directory)
    state = read_json(directory / "organizer.json")
    centres = list(centres)
    if not centres or any(not _safe_int(centre, 0, 65535) or str(centre) not in state["centres"] for centre in centres):
        raise ValueError("No sealed paper for that centre")
    shares = _approvals(directory, state)
    if len(shares) < APPROVALS_NEEDED:
        raise PermissionError("Need 3 different trustee approvals")
    master = open_master(state["public"], _timelock(state), list(shares.values()))
    tokens = {}
    for centre in centres:
        credential = read_json(directory / "centres" / _basename(centre, "credential"))
        if (credential.get("release_id") != state["release_id"] or credential.get("centre") != centre or
                credential.get("exam") != state["public"]["exam"] or
                credential.get("verify_key") != state["public"]["verify_key"]):
            raise ValueError("Centre credential does not match this release")
        tokens[centre] = _encode(make_token(master, state["public"]["exam"], centre, state["round"],
                                           state["centres"][str(centre)], _decode(credential["centre_key"], "centre key", 32)))
    return tokens


def issue_token(directory, centre):
    return issue_tokens(directory, (centre,))[centre]


def unlock_centre(package, credential, token_text):
    """No organizer state, trustee shares, or network connection is required."""
    if not isinstance(package, dict) or not isinstance(credential, dict):
        raise ValueError("Expected a centre package and a centre credential")
    centre, round_, variant = (package.get(key) for key in ("centre", "round", "variant"))
    if not _safe_int(centre, 0, 65535) or not _safe_int(round_, 0, 15) or not _safe_int(variant, 0, 15):
        raise ValueError("Invalid centre package metadata")
    manifest = package.get("manifest")
    if (not isinstance(manifest, dict) or not isinstance(package.get("release_id"), str) or
            not isinstance(manifest.get("verify_key"), str) or len(manifest["verify_key"]) != 64 or
            not _safe_int(manifest.get("exam"), 0, 65535) or
            package["release_id"] != credential.get("release_id") or centre != credential.get("centre") or
            manifest["exam"] != credential.get("exam") or manifest["verify_key"] != credential.get("verify_key")):
        raise ValueError("Package and credential are for different releases or centres")
    blob = _decode(package.get("ciphertext"), "encrypted paper", PACKAGE_SIZE + 28)
    key = _decode(credential.get("centre_key"), "centre key", 32)
    token = _decode(token_text, "release token", TOKEN_SIZE)
    try:
        paper = open_paper(token, {(round_, variant): blob}, centre, key, manifest)
    except KeyError:
        raise ValueError("This token targets a different paper version") from None
    except InvalidTag:
        raise ValueError("Encrypted paper or centre credential could not be authenticated") from None
    return {"centre": centre, "round": round_, "paper": paper}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    seal = commands.add_parser("seal", help="Export packages, centre credentials and trustee shares")
    seal.add_argument("--batch", type=Path, required=True)
    seal.add_argument("--directory", type=Path, required=True)
    seal.add_argument("--centres", type=int, nargs="+", required=True)
    seal.add_argument("--delay", type=int, default=90)
    seal.add_argument("--exam", type=int, default=1)
    clock = seal.add_mutually_exclusive_group()
    clock.add_argument("--local-clock", action="store_true", help="Use the test clock instead of drand")
    clock.add_argument("--quicknet", action="store_true", help="Use the public drand Quicknet network")
    for name in ("status", "approve", "token"):
        command = commands.add_parser(name)
        command.add_argument("directory", type=Path)
        if name == "approve":
            command.add_argument("share", type=Path)
        if name == "token":
            command.add_argument("centre", type=int)
    unlock = commands.add_parser("unlock", help="Decrypt on the centre device, including offline")
    unlock.add_argument("package", type=Path)
    unlock.add_argument("credential", type=Path)
    unlock.add_argument("token", type=Path)
    args = parser.parse_args()

    try:
        if args.command == "seal":
            from papers import load_bank

            result = prepare_release(load_bank(), read_json(args.batch), args.directory, args.centres,
                                     int(time.time()) + args.delay, args.exam, local_clock=args.local_clock,
                                     quicknet=args.quicknet)
        elif args.command == "status":
            result = release_status(args.directory)
        elif args.command == "approve":
            result = {"added": import_approval(args.directory, read_json(args.share)),
                      **release_status(args.directory)}
        elif args.command == "token":
            print(issue_token(args.directory, args.centre))
            return
        else:
            result = unlock_centre(read_json(args.package), read_json(args.credential),
                                   args.token.read_text(encoding="utf-8"))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except TooEarly:
        parser.exit(2, "Release blocked: waiting for the target time or drand round.\n")
    except (RuntimeError, OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
