"""Byte-for-byte parity of the Health log renderers with the Desk plugin (cove.notes.fitness_render).

golden.json is generated from the plugin's real TypeScript code (scripts/fitness-golden.mjs in the plugin repo)
from made-up data. Regenerate it when the plugin's renderers change.
"""

import json
from pathlib import Path

import pytest

from cove.notes import fitness_render as fr

GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "fitness" / "golden.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", GOLDEN, ids=[c["case"] for c in GOLDEN])
def test_golden_parity(case):
    kind = "meal" if case["kind"] == "path-only" else case["kind"]
    if case["kind"] != "path-only":
        assert fr.render(case["kind"], case["record"]) == case["text"]
    folder, file = fr.file_name_for(kind, case["record"], case.get("taken", []))
    assert f"{folder}/{file}" == case["path"]


def test_js_number_printing():
    assert fr.js_num(3.0) == "3" and fr.js_num(0.1 + 0.2) == "0.30000000000000004" and fr.js_num(float("nan")) == ""
    assert fr.js_round(2.5) == 3 and fr.js_round(-2.5) == -2 and fr.round1(0.25) == 0.3
    assert fr.fmt_int(1234.5) == "1,235"


def test_clean_and_tasks():
    assert fr.clean("- [ ] buy milk") == "buy milk"
    assert fr.clean("a\n  b due:: x") == "a b due: x"
    with pytest.raises(ValueError):
        fr.assert_no_tasks("ok\n- [ ] task")
    with pytest.raises(ValueError):
        fr.assert_no_tasks("x \U0001F4C5 2026-01-01")


def test_yaml_scalar_rules():
    assert fr.yaml_scalar("Home") == "Home"
    assert fr.yaml_scalar("yes") == '"yes"'
    assert fr.yaml_scalar("") == '""'
    assert fr.yaml_scalar("2026-03-10T12:30") == "2026-03-10T12:30"
    assert fr.yaml_scalar("12:30") == '"12:30"'
    assert fr.yaml_scalar(None) == "" and fr.yaml_scalar(False) == "false"


def test_ids_and_names():
    assert fr.new_id("water", "2026-03-10") == "water-20260310"
    assert fr.new_id("weigh-in", "2026-03-10", "07:05", rand=lambda: 0) == "weighin-20260310-0705-0000"
    assert fr.new_id("meal", "2026-03-10", "12:30", rand=lambda: 36 ** 4 - 1) == "meal-20260310-1230-zzzz"
    assert fr.safe_name("a/b:c") == "abc" and fr.safe_name("///") == "Untitled"


def test_nutrition_day_and_ranges():
    assert fr.nutrition_day("2026-03-10T03:30") == "2026-03-09"
    assert fr.nutrition_day("2026-03-01T03:59") == "2026-02-28"
    assert fr.nutrition_day("2026-03-10T04:00") == "2026-03-10"
    assert fr.nutrition_day("2026-03-10T01:00", "00:30") == "2026-03-10"


def test_targets_match_the_plugin_rules():
    s = {"rampEnabled": True, "rampStart": "2026-01-06", "rampSteps": [2000, 2200, 2400], "kcalTarget": 2400, "proteinTargetG": 120,
         "proteinFloorG": 100, "fatTargetG": None, "dinnerFatFloorG": 30, "waterTargetMl": 2000, "waterPerTrainingHourMl": 500}
    first = fr.targets_for("2026-01-06", s)
    assert first["kcal"] == 2000 and first["proteinG"] == 110 and first["fatG"] == 65 and first["carbsG"] == 244
    assert fr.targets_for("2026-01-13", s)["kcal"] == 2200
    assert fr.targets_for("2027-01-01", s)["kcal"] == 2400 and fr.targets_for("2027-01-01", s)["proteinG"] == 120
    assert fr.targets_for("2026-01-06", s, 90)["waterMl"] == 2750
    assert fr.targets_for("2026-01-06", {**s, "rampEnabled": False})["kcal"] == 2400


def test_tags_title_and_frontmatter_edit():
    assert fr.parse_tags("#Rice, beef  rice!") == ["rice", "beef"]
    assert fr.auto_title([{"name": n} for n in "abcd"]) == "a + b + c + more"
    text = fr.render_water({"id": "water-20260310", "date": "2026-03-10", "waterMl": 500})
    assert fr.set_frontmatter_line(text, "water_ml", "750").count("water_ml: 750") == 1
    assert fr.parse_frontmatter(text)["water_ml"] == 500
