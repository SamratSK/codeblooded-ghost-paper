"""uv run python test_modules.py"""
import json
import os
import random
import sys
import time

import attribution
import ledger
import papers
import release
from release import shamir

BANK = papers.fake_bank()
GEN = papers.Generator(BANK)
PAPERS = [GEN.paper(b"seed", c, 1, v) for c in range(100) for v in range(4)]


def raises(f):
    try:
        f()
    except Exception:
        return True
    return False


def test_papers():
    setter = {q["id"]: q["setter"] for q in BANK}
    topic = {q["id"]: q["topic"] for q in BANK}
    for p in PAPERS[:40]:
        assert len(set(p["questions"])) == 90
        assert all(sum(topic[q] == t for q in p["questions"]) == 9 for t in range(10))
        assert max(sum(setter[q] == s for q in p["questions"]) for s in range(40)) <= 6
    cert = papers.certify(PAPERS[:60], BANK)
    assert max(cert["score_spread"]) <= 0.5, cert
    assert cert["max_shared_by_3"] <= cert["max_shared_by_2"] < 30, cert
    assert GEN.paper(b"seed", 5, 1, 2) == GEN.paper(b"seed", 5, 1, 2)
    assert GEN.paper(b"other", 5, 1, 2) != GEN.paper(b"seed", 5, 1, 2)


def test_attribution():
    rng = random.Random(3)
    index = attribution.Index(PAPERS)

    def leak(p, n, options=True):
        return [{"question_id": p["questions"][i], "option_order": p["option_order"][i] if options else None}
                for i in rng.sample(range(90), n)]

    def decoys(n):
        return [{"question_id": rng.choice(BANK)["id"], "option_order": None} for _ in range(n)]

    def key(s):
        return s["centre"], s["round"], s["variant"]

    wrong = 0
    for trial in range(50):
        a, b, c = rng.sample(PAPERS, 3)
        for matches, truth in ((leak(a, 20) + decoys(4), [a]),
                               (leak(a, 20, False) + decoys(4), [a]),
                               (leak(a, 24) + leak(b, 16) + leak(c, 10) + decoys(10), [a, b, c])):
            got = {key(s) for s in attribution.attribute(matches, index)["sources"]}
            wrong += len(got - {key(p) for p in truth})
            assert key(a) in got, (trial, got)
    assert wrong == 0, f"{wrong} innocent papers named"
    for _ in range(100):
        assert not attribution.attribute(decoys(30), index)["sources"]
    assert attribution.attribute([{"question_id": None}] * 30, index)["verdict"] == "likely fabricated"
    mine = [{"question_id": q["id"]} for q in BANK if q["setter"] == 4][:12]
    r = attribution.attribute(mine, index, BANK)
    assert r["verdict"] == "setter memory" and r["setter"] == 4, r
    # time cone: a centre that unlocked after the leak appeared can't be the source
    p = PAPERS[0]
    live = {key(p)}
    r = attribution.attribute(leak(p, 20), index, live=live, unlocked_at={0: 50}, first_seen=10)
    assert all(s["centre"] != 0 for s in r["sources"]) and r["excluded_by_time"] == [0]

    answers = {q["id"]: 0 for q in BANK[:60]}
    sheets = {i: {q: rng.randrange(4) for q in answers} for i in range(30)}
    sheets[1] = dict(sheets[0])
    assert [(a, b) for a, b, _ in attribution.shared_wrong_answers(sheets, answers, set(answers))] == [(0, 1)]


def test_ledger():
    records = [{"centre": i, "salt": i} for i in range(7)]
    root = ledger.merkle_root(records)
    for i, record in enumerate(records):
        assert ledger.verify_proof(record, ledger.merkle_proof(records, i), root)
    assert not ledger.verify_proof({"centre": 9}, ledger.merkle_proof(records, 0), root)

    trustees = [ledger.new_trustee() for _ in range(5)]
    keys = [k for _, k in trustees]
    node = ledger.Node(keys)
    block = ledger.make_block(node.chain, "assignments", root, 10)
    ledger.sign(block, 0, trustees[0][0])
    ledger.sign(block, 1, trustees[1][0])
    ledger.sign(block, 2, ledger.new_trustee()[0])  # an impostor
    assert raises(lambda: node.append(block))
    ledger.sign(block, 2, trustees[2][0])
    node.append(block)
    assert node.has_root("assignments", root) == 0
    rewrite = ledger.make_block([], "assignments", "00" * 32, 10)
    for i in range(3):
        ledger.sign(rewrite, i, trustees[i][0])
    assert raises(lambda: node.append(rewrite)), "history was rewritten"


def test_release():
    secret = os.urandom(32)
    shares = shamir.split(secret)
    assert shamir.combine([shares[4], shares[1], shares[3]]) == secret
    assert shamir.combine(shares[:2]) != secret

    now = [999]
    service = release.LocalClock(clock=lambda: now[0])
    sealer = release.Sealer(7, 1000, service)
    centre_key = os.urandom(32)
    packages = {(1, v): sealer.package({"v": v}, 42, 1, v) for v in range(3)}
    assert len({len(b) for b in packages.values()}) == 1
    assert raises(lambda: release.open_master(sealer.public, service, sealer.shares)), "opened early"
    now[0] = 1000
    assert raises(lambda: release.open_master(sealer.public, release.LocalClock(clock=lambda: 1000), sealer.shares))
    assert raises(lambda: release.open_master(sealer.public, service, sealer.shares[:2]))
    master = release.open_master(sealer.public, service, sealer.shares[1:4])
    token = release.make_token(master, 7, 42, 1, 2, centre_key)
    assert len(token) == release.TOKEN_SIZE <= 140
    public = json.loads(json.dumps(sealer.public))
    assert release.open_paper(token, packages, 42, centre_key, public) == {"v": 2}
    assert raises(lambda: release.open_paper(token, packages, 41, centre_key, public))
    assert raises(lambda: release.open_paper(token, packages, 42, os.urandom(32), public))
    assert raises(lambda: release.open_paper(token[:-1] + bytes([token[-1] ^ 1]), packages, 42, centre_key, public))


def test_release_on_drand():
    """Needs the drand network binaries; starts the nodes itself."""
    bin_dir = release.DrandLock.DRAND / "bin"
    if not ((bin_dir / "drand-local.exe").is_file() and (bin_dir / "tlockhelper.exe").is_file()):
        return print("SKIP drand not built")
    sys.path.insert(0, str(release.DrandLock.DRAND))
    import network
    running, _ = network.start()
    try:
        lock = release.DrandLock()
        t = int(time.time()) + 12
        sealer = release.Sealer(7, t, lock)
        assert raises(lambda: release.open_master(sealer.public, lock, sealer.shares)), "opened early"
        time.sleep(t - time.time() + 5)
        master = release.open_master(sealer.public, lock, sealer.shares[:3])
        token = release.make_token(master, 7, 42, 1, 0, bytes(32))
        packages = {(1, 0): sealer.package({"ok": True}, 42, 1, 0)}
        assert release.open_paper(token, packages, 42, bytes(32), sealer.public) == {"ok": True}
    finally:
        network.stop(running)


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print("PASS", name)
