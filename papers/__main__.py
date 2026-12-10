"""Generate or independently validate a batch using the checked-in bank."""

import argparse
import json
from pathlib import Path

from . import DATA, load_bank
from .matrix import MAX_CENTRES, generate_batch, validate_batch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bank", type=Path, default=DATA / "bank.json")
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("generate", help="Write a certified batch as JSON")
    generate.add_argument("--centres", type=int, default=MAX_CENTRES)
    generate.add_argument("--seed", type=int, default=0)
    generate.add_argument("--round", type=int, default=1)
    validate = commands.add_parser("validate", help="Recompute and print a saved batch's certificate")
    validate.add_argument("batch", type=Path)
    args = parser.parse_args()

    try:
        bank = load_bank(args.bank)
        if args.command == "generate":
            print(json.dumps(generate_batch(bank, range(args.centres), seed=args.seed, round_=args.round)))
            return 0
        certificate = validate_batch(bank, json.loads(args.batch.read_text(encoding="utf-8")))
        print(json.dumps(certificate, indent=2))
        return 0 if certificate["valid"] else 1
    except (ValueError, OSError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
