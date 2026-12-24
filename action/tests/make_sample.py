"""Writes examples/deals-sample.html from invented deals: python3 tests/make_sample.py"""
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from launchproof.overview import build  # noqa: E402
from launchproof.page import render  # noqa: E402
from test_overview import NOW, opp, place  # noqa: E402

deals = [opp("O1234567890", title="Data platform migration", company="Example Corp"),
         opp("O1234567891", title="Contact centre modernisation", company="Sample Airways", account=None),
         opp("O1234567892", title="Claims processing", company="Placeholder Insurance", stage="Launched"),
         opp("O1234567893", title="Store analytics", company="Demo Retail", stage="Technical Validation")]
known = [place("O1234567890", failing=[18], pull=12, repo="example/data-platform", results=["verified"] * 9),
         place("O1234567891", pull=4, repo="example/contact-centre", results=["verified"] * 5),
         place("O1234567892", pull=31, repo="example/claims", results=["verified"] * 14 + ["not verified"])]
(ROOT / "examples" / "deals-sample.html").write_text(render(build(deals, known, NOW), NOW, None, "https://github.com"))
