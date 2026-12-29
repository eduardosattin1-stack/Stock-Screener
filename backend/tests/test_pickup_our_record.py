"""The pickup compares against the copy of our record that Gemini reviewed (2026-12-29).
Run: python backend/tests/test_pickup_our_record.py"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gemini_confirm"))
import pickup_week as P  # noqa: E402


def put(f, tag):
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"tag": tag}), encoding="utf-8")


with tempfile.TemporaryDirectory() as t:
    week, root = Path(t) / "Week 1", Path(t) / "root"
    assert P.our_record(week, "X", root) is None
    put(root / "_archive_prev" / "results_regime" / "X.json", "archive")
    assert P.our_record(week, "X", root)["tag"] == "archive"      # prep has already archived the run
    put(root / "results_regime" / "X.json", "live")
    assert P.our_record(week, "X", root)["tag"] == "live"
    put(week / "X" / "step2_skeptic" / "claude_record.json", "exported")
    assert P.our_record(week, "X", root)["tag"] == "exported"     # what Gemini actually read wins
src = (Path(__file__).resolve().parents[1] / "weekly_opus_refresh.py").read_text(encoding="utf-8")
assert '"--week-dir", str(wd), "--no-push"' in src                # publishing the verdicts is Bruno's call
print("ALL PASS")
