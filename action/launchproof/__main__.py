"""Usage: terraform show -json plan.bin | python3 -m launchproof --value ra-..."""
from __future__ import annotations

import argparse
import json
import sys

from .rules import ExpectedTag, PlanError, Status, evaluate


def main(argv: list[str] | None = None) -> int:
    """Exit codes: 0 pass or warn, 1 fail, 2 the plan could not be checked."""
    parser = argparse.ArgumentParser(prog="launchproof", description="Check a Terraform plan for the AWS attribution tag.")
    parser.add_argument("plan", nargs="?", default="-", help="plan JSON file (default: stdin)")
    parser.add_argument("--key", default="aws-apn-id")
    parser.add_argument("--value", required=True, help="the deal's revenue ID")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args(argv)

    try:
        expected = ExpectedTag(args.key, args.value)
        if args.plan == "-":
            plan = json.load(sys.stdin)
        else:
            with open(args.plan, encoding="utf-8") as handle:
                plan = json.load(handle)
        report = evaluate(plan, expected)
    except (PlanError, ValueError, OSError) as error:
        print(f"launchproof: cannot check this plan: {error}", file=sys.stderr)
        return 2
    except Exception as error:  # an engine crash must not look like exit code 1
        print(f"launchproof: internal error: {type(error).__name__}: {error}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(f"{report.result.upper()}: expected {expected.key} = {expected.value}")
        for warning in report.warnings:
            print(f"  WARNING   {warning}")
        for status in (Status.MISSING, Status.CONFLICT, Status.UNKNOWN, Status.SKIPPED, Status.COVERED):
            for finding in report.with_status(status):
                actual = f" (found: {finding.actual})" if status is Status.CONFLICT and finding.actual else ""
                print(f"  {status.value.upper():<9} {finding.address}: {finding.reason}{actual}")
        if not report.findings:
            print("  No AWS resources are created or changed.")
    return 1 if report.result == "fail" else 0


if __name__ == "__main__":
    sys.exit(main())
