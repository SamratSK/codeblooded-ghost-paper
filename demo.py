"""End to end: generate -> anchor -> approve -> unlock -> leak -> trace.

    uv run python demo.py                 # 40 centres, quick
    uv run python demo.py --centres 500
"""
import argparse
import atexit
import hashlib
import os
import random
import sys
import time

import attribution
import ledger
import papers
import release

VARIANTS, ROUND, EXAM, T = 8, 1, 1, 1_000_000


def main(centres=40, use_drand=False):
    rng = random.Random(1)
    bank_file = papers.DATA / "bank.json"
    bank = papers.load_bank() if bank_file.exists() else []
    if len(bank) < 3000:
        print("(real bank not complete yet: using placeholder questions)")
        bank = papers.fake_bank()
    by_id = {q["id"]: q for q in bank}
    gen = papers.Generator(bank)

    seed = os.urandom(32)  # in the real flow: trustee pieces + beacon value
    versions = [gen.paper(seed, c, ROUND, v) for c in range(centres) for v in range(VARIANTS)]
    print(f"1. {len(versions)} fair papers for {centres} centres")
    print("   certificate (variant 0 of every centre):", papers.certify(versions[::VARIANTS], bank))

    now = [T - 3600]
    if use_drand:
        sys.path.insert(0, str(release.DrandLock.DRAND))
        import network
        running, chain = network.start()
        atexit.register(network.stop, running)
        timelock, clock, t = release.DrandLock(), time.time, int(time.time()) + 30
        print(f"   own drand network: 3 nodes, 2 needed, one round every {chain['period']} s")
    else:
        clock = lambda: now[0]
        timelock, t = release.LocalClock(clock=clock), T
    sealer = release.Sealer(EXAM, t, timelock)
    centre_keys = {c: os.urandom(32) for c in range(centres)}
    packages, records = {}, []
    for p in versions:
        content = {"questions": [
            {"text": by_id[q]["text"], "options": [by_id[q]["options"][i] for i in order]}
            for q, order in zip(p["questions"], p["option_order"])]}
        blob = sealer.package(content, p["centre"], ROUND, p["variant"])
        packages[p["centre"], p["variant"]] = blob
        records.append({**p, "package": hashlib.sha256(blob).hexdigest(), "salt": os.urandom(16).hex()})
    public, shares = sealer.public, sealer.shares
    del sealer

    trustees = [ledger.new_trustee() for _ in range(5)]
    nodes = [ledger.Node([k for _, k in trustees]) for _ in range(3)]

    def anchor(kind, items):
        block = ledger.make_block(nodes[0].chain, kind, ledger.merkle_root(items), int(clock()))
        for i in (0, 1, 2):
            ledger.sign(block, i, trustees[i][0])
        for node in nodes:
            node.append(block)

    anchor("assignments", records)
    print("2. assignment root on the chain, 3 nodes agree:", ledger.agree(nodes))

    try:
        release.open_master(public, timelock, shares)
        raise SystemExit("opened before T: the time lock is broken")
    except release.TooEarly as error:
        print("3. before T, even with all 5 trustees:", error)

    if use_drand:
        time.sleep(max(0, t - time.time()) + 5)
    now[0] = t
    master = release.open_master(public, timelock, [shares[0], shares[2], shares[4]])
    live, unlocked = set(), {}
    for c in range(centres):
        variant = rng.randrange(VARIANTS)  # real flow: beacon value picks it
        token = release.make_token(master, EXAM, c, ROUND, variant, centre_keys[c])
        mine = {(ROUND, v): packages[c, v] for v in range(VARIANTS)}
        release.open_paper(token, mine, c, centre_keys[c], public)
        live.add((c, ROUND, variant))
        unlocked[c] = t + rng.randrange(600)
    anchor("unlocks", sorted(unlocked.items()))
    print(f"4. 3 of 5 approved at T; {centres} centres unlocked with a {release.TOKEN_SIZE}-byte token")

    def leak(paper, count, decoys, with_options=True):
        picks = rng.sample(range(90), count)
        found = [{"question_id": paper["questions"][i],
                  "option_order": paper["option_order"][i] if with_options else None} for i in picks]
        found += [{"question_id": rng.choice(bank)["id"], "option_order": None} for _ in range(decoys)]
        return found

    def trace(title, matches):
        r = attribution.attribute(matches, versions, bank, live=live)
        names = [(s["centre"], "released" if s["released"] else "NEVER RELEASED", s["questions"])
                 for s in r["sources"]]
        print(f"   {title}: {r['verdict']} {names or ''} {'; '.join(r['notes'])}")

    released = [p for p in versions if (p["centre"], ROUND, p["variant"]) in live]
    unused = [p for p in versions if (p["centre"], ROUND, p["variant"]) not in live]
    print(f"5. tracing (true centres: {released[7]['centre']}, then {released[3]['centre']} + {released[9]['centre']})")
    trace("one centre, 30 questions + 6 decoys", leak(released[7], 30, 6))
    trace("two centres, 20 + 15", leak(released[3], 20, 4) + leak(released[9], 15, 3))
    trace("stolen unused variant", leak(unused[11], 25, 5))
    trace("random questions", leak(released[0], 0, 30))
    trace("made-up text", [{"question_id": None, "option_order": None}] * 30)

    forged = [dict(records[0], centre=39)] + records[1:]
    caught = nodes[0].has_root("assignments", ledger.merkle_root(forged)) is None
    print("6. someone rewrites one centre's assignment after the exam:",
          "CAUGHT, it no longer matches the chain" if caught else "NOT caught")


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--centres", type=int, default=40)
    args.add_argument("--local-clock", action="store_true", help="skip drand")
    args = args.parse_args()
    bin_dir = release.DrandLock.DRAND / "bin"
    built = (bin_dir / "drand-local.exe").is_file() and (bin_dir / "tlockhelper.exe").is_file()
    main(args.centres, built and not args.local_clock)
