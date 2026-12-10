"""Generate the sample question bank with Codex (gpt-6-luna). Resumable.

    python papers/generate.py            # all 3,000
    python papers/generate.py --limit 1  # one batch, to try it

Writes papers/data/bank.json and answers.json from whatever batches exist.
Question text comes from the model and is NOT checked for correctness.
Setter and difficulty are simulated here, not judged by the model.
"""
import argparse
import json
import random
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

MODEL = "gpt-6-luna"
DATA = Path(__file__).parent / "data"
RAW = DATA / "raw"
PER_TOPIC, BATCH = 300, 50

TOPICS = [
    "Physics: mechanics",
    "Physics: thermodynamics and waves",
    "Physics: electricity and magnetism",
    "Physics: optics and modern physics",
    "Chemistry: physical",
    "Chemistry: organic",
    "Chemistry: inorganic",
    "Biology: cell biology and genetics",
    "Biology: human physiology",
    "Biology: plants and ecology",
]

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["questions"],
    "properties": {"questions": {"type": "array", "items": {
        "type": "object",
        "additionalProperties": False,
        "required": ["text", "options", "answer"],
        "properties": {
            "text": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"}},
            "answer": {"type": "integer", "description": "index 0-3 of the correct option"},
        },
    }}},
}


def norm(text):
    return re.sub(r"\W+", "", text.lower())


LABEL = r"^\s*(?:[\[(]\s*sub-?area[^\])]*[\])]|sub-?area\s*\d+\s*[:—–-])\s*"
# topic headings the model put after the label; listed so real sentences are never cut
HEADINGS = (
    "Work, energy and power|Thermodynamics|Units, dimensions and measurement|Kinematics|"
    "Young’s double-slit experiment|Haloalkanes and haloarenes|Rotational motion|"
    "Electric charge and Coulomb’s law|Wave optics|"
    "Electric potential, potential energy and capacitance|Modern physics|"
    "Motion in a straight line|Photoelectric effect|Amines|Waves"
)


def clean(text):
    """Drop 'Sub-area 4: Amines:' style labels the model sometimes adds."""
    text, labelled = re.subn(LABEL, "", text, flags=re.I)
    if labelled:
        text = re.sub(rf"^(?:{HEADINGS})\s*(?:\.\s|:\s|—)\s*", "", text, flags=re.I)
    return text.strip()


def valid(q):
    return (isinstance(q.get("text"), str) and q["text"].strip()
            and len(q.get("options", [])) == 4 and len({norm(o) or o for o in q["options"]}) == 4
            and q.get("answer") in (0, 1, 2, 3))


def load(topic):
    """Unique valid questions already generated for a topic, in a stable order."""
    seen, out = set(), []
    for path in sorted(RAW.glob(f"t{topic}-*.json")):
        for q in json.loads(path.read_text(encoding="utf-8"))["questions"]:
            q["text"] = clean(q["text"])
            if valid(q) and norm(q["text"]) not in seen:
                seen.add(norm(q["text"]))
                out.append(q)
    return out


def run_batch(topic, index):
    prompt = (
        f"Write {BATCH} original multiple-choice questions for an Indian medical entrance exam "
        f"(class 11-12 level). Topic: {TOPICS[topic]}. This is batch {index + 1} of a larger set: "
        f"split the topic into 8 sub-areas and focus on sub-areas number {index % 8 + 1} and "
        f"{(index + 3) % 8 + 1}, so batches do not repeat each other. Each question has exactly 4 "
        "distinct options and one correct answer. Mix recall, reasoning and numerical questions, "
        "easy to hard. Plain text only, no LaTeX, no numbering. Answer directly; do not run commands."
    )
    out = RAW / f"t{topic}-{index:02d}.json"
    with tempfile.TemporaryDirectory() as work:
        work = Path(work)
        (work / "schema.json").write_text(json.dumps(SCHEMA), encoding="utf-8")
        done = subprocess.run(
            [shutil.which("codex"), "exec", "-m", MODEL, "-c", "model_reasoning_effort=\"low\"",
             "--ignore-user-config", "--ephemeral", "--skip-git-repo-check", "-s", "read-only",
             "-C", str(work), "--output-schema", str(work / "schema.json"),
             "-o", str(work / "out.json"), "-"],
            input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=900,
        )
        if done.returncode or not (work / "out.json").exists():
            raise RuntimeError((done.stderr or done.stdout)[-600:])
        result = json.loads((work / "out.json").read_text(encoding="utf-8"))
    out.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return len(result["questions"])


def assemble():
    """Raw batches -> bank.json (no answers) and answers.json."""
    rng = random.Random(7)
    setters = [s for s in range(40) for _ in range(75)]
    rng.shuffle(setters)
    bank, answers, seen = [], {}, set()
    for topic in range(len(TOPICS)):
        unique = [q for q in load(topic) if norm(q["text"]) not in seen]
        for q in unique[:PER_TOPIC]:
            seen.add(norm(q["text"]))
            qid = f"Q{len(bank) + 1:04d}"
            order = rng.sample(range(4), 4)  # models favour some answer positions
            bank.append({
                "id": qid, "topic": topic, "setter": setters[len(bank)],
                "difficulty": round(max(-2.5, min(2.5, rng.gauss(0, 1))), 3),
                "text": q["text"].strip(), "options": [q["options"][i] for i in order],
            })
            answers[qid] = order.index(q["answer"])
    (DATA / "bank.json").write_text(json.dumps(bank, ensure_ascii=False, indent=1), encoding="utf-8")
    (DATA / "answers.json").write_text(json.dumps(answers), encoding="utf-8")
    return len(bank)


def main():
    args = argparse.ArgumentParser()
    args.add_argument("--limit", type=int, help="stop after this many batches")
    args.add_argument("--workers", type=int, default=3)
    args = args.parse_args()
    RAW.mkdir(parents=True, exist_ok=True)
    left, failures = args.limit or 10_000, 0
    while left > 0 and failures < 6:
        jobs = []
        for topic in range(len(TOPICS)):
            short = PER_TOPIC - len(load(topic))
            used = [int(p.stem.split("-")[1]) for p in RAW.glob(f"t{topic}-*.json")]
            first = max(used, default=-1) + 1
            jobs += [(topic, first + i) for i in range(max(0, -(-short // BATCH)))]
        jobs = jobs[:left]
        if not jobs:
            break
        left -= len(jobs)
        with ThreadPoolExecutor(args.workers) as pool:
            running = {pool.submit(run_batch, *job): job for job in jobs}
            for future in as_completed(running):
                try:
                    print(f"batch {running[future]}: {future.result()} questions", flush=True)
                except Exception as error:
                    failures += 1
                    print(f"batch {running[future]} FAILED: {error}", flush=True)
                    if failures >= 6:
                        pool.shutdown(cancel_futures=True)
                        break
        assemble()
    print(f"bank has {assemble()} questions; failed batches: {failures}", flush=True)


if __name__ == "__main__":
    main()
