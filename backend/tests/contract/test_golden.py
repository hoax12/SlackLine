"""Golden-output test: guards refactors (e.g. index speedups) against any
change in itineraries. Fixture-DB goldens always run; real-DB goldens run
only when data/schedule_index.sqlite exists (it is gitignored).

Regenerate deliberately, after reviewing the diff:
    python -m tests.contract.test_golden
"""

import json
import pathlib

import pytest

from slackline.core.state import PlanRequest
from slackline.pipeline import Pipeline
from slackline.schedule.index import ScheduleIndex

BACKEND = pathlib.Path(__file__).resolve().parents[2]
GOLDEN = BACKEND / "tests" / "fixtures" / "golden"
DBS = {
    "fixture": BACKEND / "tests" / "fixtures" / "schedule_index_fixture.sqlite",
    "real": BACKEND / "data" / "schedule_index.sqlite",
}
PERSONAS = ("persona_a", "persona_b", "persona_c")


def _snapshot(db: pathlib.Path, persona: str, tmp_dir: str) -> dict:
    raw = json.loads((BACKEND / "scenarios" / f"{persona}.json").read_text("utf-8"))
    request = PlanRequest.model_validate(raw["request"])
    done = list(Pipeline(index=ScheduleIndex(str(db)), telemetry_dir=tmp_dir).run(request))[-1]
    state = done["state"]
    # JSON round-trip so tuples compare equal to the stored lists.
    return json.loads(json.dumps({"itinerary": state["itinerary"], "findings": state["findings"]}))


@pytest.mark.parametrize("db_name", sorted(DBS))
@pytest.mark.parametrize("persona", PERSONAS)
def test_golden(db_name, persona, tmp_path):
    db = DBS[db_name]
    path = GOLDEN / f"{db_name}_{persona}.json"
    if not db.exists() or not path.exists():
        pytest.skip(f"{db_name} index or golden not present")
    expected = json.loads(path.read_text("utf-8"))
    assert _snapshot(db, persona, str(tmp_path)) == expected


if __name__ == "__main__":
    import tempfile

    GOLDEN.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        for db_name, db in DBS.items():
            if not db.exists():
                continue
            for persona in PERSONAS:
                out = GOLDEN / f"{db_name}_{persona}.json"
                out.write_text(json.dumps(_snapshot(db, persona, tmp), indent=1), "utf-8")
                print("wrote", out)
