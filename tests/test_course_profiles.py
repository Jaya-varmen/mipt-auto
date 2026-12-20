from pathlib import Path

import pytest

from mipt_auto.config import load_config
from mipt_auto.course_profiles import bundled_solution_path, course_config_path
from mipt_auto.models import SolutionLibrary
from mipt_auto.errors import AppError


ROOT = Path(__file__).parents[1]


def test_8_9_profile_uses_observed_course_and_module():
    config = load_config(ROOT / "config" / "edu-8-9.json")
    assert config.course_url.endswith("/python-base-8-9-class-offline/online-course/268/")
    assert config.module_title == "Модуль 2"
    assert config.course_key == "python-8-9"


def test_course_config_paths_and_invalid_choice(tmp_path):
    (tmp_path / "config.windows.json").write_text("{}", encoding="utf-8")
    assert course_config_path(tmp_path, "10-11", "darwin") == tmp_path / "config.local.json"
    assert course_config_path(tmp_path, "10-11", "win32") == tmp_path / "config.windows.json"
    assert course_config_path(tmp_path, "8-9", "darwin") == tmp_path / "config" / "edu-8-9.json"
    assert course_config_path(tmp_path, "8-9", "win32") == tmp_path / "config.windows.8-9.json"
    with pytest.raises(AppError):
        course_config_path(tmp_path, "unknown", "darwin")


@pytest.mark.parametrize("course,key", [("10-11", "python-10-11"), ("8-9", "python-8-9")])
def test_only_module_two_solutions_are_loaded(tmp_path, course, key):
    import json
    assert not SolutionLibrary.from_file(bundled_solution_path(course)).entries
    path = tmp_path / "custom.json"
    old = {"course_key": key, "task_id": "1.1.1", "title": "Старая", "code": "print(1)"}
    path.write_text(json.dumps([old]), encoding="utf-8")
    with pytest.raises(AppError, match="второго модуля"):
        SolutionLibrary.for_module(path, key)
    path.write_text(json.dumps([old, {**old, "task_id": "2.1.1"}]), encoding="utf-8")
    assert set(SolutionLibrary.for_module(path, key).entries) == {(key, "2.1.1")}
