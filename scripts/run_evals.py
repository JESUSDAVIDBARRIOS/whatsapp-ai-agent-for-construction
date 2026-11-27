"""Run the workflow and safety evaluation suites."""

import argparse
import subprocess
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("offline", "live"), required=True)
    parser.add_argument("--suite", choices=("workflow", "safety"),
                        help="run one suite; by default run both")
    parser.add_argument("--min-request-interval", type=float, default=6.0,
                        help="minimum seconds between live provider requests (default: 6)")
    args = parser.parse_args(argv)
    if args.min_request_interval < 0:
        parser.error("--min-request-interval cannot be negative")

    suites = [args.suite] if args.suite else ["workflow", "safety"]
    failed = False
    for suite in suites:
        module = "eval.runner" if suite == "workflow" else "safety.runner"
        command = [sys.executable, "-m", module, "--mode", args.mode,
                   "--min-request-interval", str(args.min_request_interval)]
        result = subprocess.run(command, check=False)
        if result.returncode:
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
