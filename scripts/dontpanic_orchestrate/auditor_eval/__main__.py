"""Command line for historical review evaluation."""

import argparse
import json
import subprocess
from pathlib import Path

from .cases import DEFAULT, check, external, load_cases
from .collect import collect
from .replay import commands, replay
from .score import confirmation_sha256, score


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    gather = subs.add_parser("collect")
    gather.add_argument("--repo", action="append", required=True)
    gather.add_argument("--reviewer", required=True)
    play = subs.add_parser("replay")
    report = subs.add_parser("score")
    mode = report.add_mutually_exclusive_group()
    mode.add_argument("--adjudication", type=Path)
    mode.add_argument("--write-template", type=Path)
    mode.add_argument("--confirmation-hash", type=Path, metavar="REVIEW")
    for sub in (play, report):
        sub.add_argument("--cases-file", type=Path, default=DEFAULT)
        sub.add_argument("--out", type=Path, required=True)
    play.add_argument("--auditor", action="append", required=True, metavar="NAME=CMD")
    play.add_argument("--cases", action="extend", nargs="+")
    play.add_argument("--max-cases", type=int)
    play.add_argument("--max-bytes", type=int, default=100000)
    play.add_argument("--max-output-bytes", type=int, default=1000000)
    play.add_argument("--timeout", type=int, default=300)
    play.add_argument("--usage-pct", type=float)
    play.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.action == "collect":
            print(json.dumps(collect(args.repo, args.reviewer), indent=2))
            return
        cases = load_cases(args.cases_file)
        if args.action == "score" and args.confirmation_hash is not None:
            review = json.loads(external(args.confirmation_hash).read_bytes())
            print(confirmation_sha256(review))
            return
        if args.action == "score":
            score(
                cases, args.out, adjudication=args.adjudication, write_template=args.write_template
            )
            return
        if args.cases:
            ids = set(",".join(args.cases).split(","))
            cases = [c for c in cases if c["id"] in ids]
            check(len(cases) == len(ids), "unknown case id")
        if args.max_cases is not None:
            check(args.max_cases > 0, "--max-cases must be positive")
            cases = cases[: args.max_cases]
        replay(
            cases,
            commands(args.auditor),
            args.out,
            usage_pct=args.usage_pct,
            dry_run=args.dry_run,
            max_bytes=args.max_bytes,
            timeout=args.timeout,
            max_output_bytes=args.max_output_bytes,
        )
    except (ValueError, OSError, subprocess.SubprocessError, KeyError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
