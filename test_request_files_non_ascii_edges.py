import json
from unittest.mock import Mock

import pytest

from orchestrator.roles.base_agent import declared_request_files, missing_request_files


def _write(root, relative, content=""):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _requirements_json(overview):
    return json.dumps(
        {
            "project_overview": overview,
            "functional_requirements": [overview],
            "technical_specifications": ["Markdown and Python"],
            "scope_boundaries": ["Only modify requested deliverables"],
        },
        ensure_ascii=False,
    )


def test_declared_files_non_ascii_punctuation_and_nested_segments():
    assert declared_request_files("只修改 ./docs/zh-TW/軟體手冊.md。") == [
        "docs/zh-TW/軟體手冊.md"
    ]
    assert declared_request_files(
        "Target files: docs/zh-TW/操作說明.md、docs/zh-TW/軟體手冊.md"
    ) == ["docs/zh-TW/操作說明.md", "docs/zh-TW/軟體手冊.md"]
    assert declared_request_files(
        "Only modify `docs/zh-TW/操作說明.md`, docs/v1.2/說明.md, and docs/說明/a.py"
    ) == [
        "docs/zh-TW/操作說明.md",
        "docs/v1.2/說明.md",
        "docs/說明/a.py",
    ]
    assert declared_request_files(
        "Target files: a.md.py, docs/說明/子目錄/測試-v2_1.py"
    ) == ["a.md.py", "docs/說明/子目錄/測試-v2_1.py"]
    assert declared_request_files(
        "只修改docs/zh-TW/操作說明.md和docs/zh-TW/軟體手冊.md"
    ) == ["docs/zh-TW/操作說明.md", "docs/zh-TW/軟體手冊.md"]


def test_declared_files_ignores_reference_forbidden_and_partial_extensions():
    request = (
        "## 目標檔案\n"
        "- docs/zh-TW/操作說明.md\n"
        "- docs/zh-TW/操作說明.md5\n"
        "- docs/zh-TW/操作說明.py_bak\n"
        "不得修改 docs/zh-TW/禁止.md。\n"
        "Do not modify docs/zh-TW/skip.py.\n"
        "<!-- REFERENCE-ONLY:START -->\n"
        "## Scope\n"
        "- docs/zh-TW/參考.md\n"
        "<!-- REFERENCE-ONLY:END -->\n"
    )

    assert declared_request_files(request) == ["docs/zh-TW/操作說明.md"]


def test_missing_request_files_non_ascii_dot_slash_and_glued_prose():
    assert (
        missing_request_files(
            "Only modify ./docs/zh-TW/軟體手冊.md.",
            "更新docs/zh-TW/軟體手冊.md。",
        )
        == []
    )
    assert missing_request_files(
        "Target files: docs/zh-TW/操作說明.md",
        "Edit docs/zh-TW/操作說明.md5 and docs/en/操作說明.md",
    ) == ["docs/zh-TW/操作說明.md"]


def test_planning_checks_non_ascii_deliverables(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    app.request_path.write_text(
        "只修改 README.md 與 docs/zh-TW/操作說明.md。", encoding="utf-8"
    )
    monkeypatch.setattr(
        app,
        "call_manager",
        Mock(
            side_effect=['{"use_sales": false}', _requirements_json("Edit README.md")]
        ),
    )

    app.step_planning()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "Requirements"
    assert "docs/zh-TW/操作說明.md" in app.state["human_review_details"]
    assert not app.requirements_json_path.exists()

    escaped_json = json.dumps(
        {
            "project_overview": "Update README.md and docs/zh-TW/操作說明.md",
            "functional_requirements": ["Update README.md and docs/zh-TW/操作說明.md"],
            "technical_specifications": ["Markdown"],
            "scope_boundaries": ["No unrelated edits"],
        },
        ensure_ascii=True,
    )
    monkeypatch.setattr(
        app,
        "call_manager",
        Mock(side_effect=['{"use_sales": false}', escaped_json]),
    )

    app.step_planning()

    assert app.state["state"] == "DEVELOPING_PLAN"
    assert "docs/zh-TW/操作說明.md" in app.requirements_path.read_text(encoding="utf-8")


def test_developing_plan_pauses_when_saved_requirements_omit_non_ascii_file(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.request_path.write_text(
        "只修改 README.md 與 docs/zh-TW/操作說明.md。", encoding="utf-8"
    )
    app.requirements_path.write_text("只更新 README.md。", encoding="utf-8")
    manager = Mock()
    monkeypatch.setattr(app, "call_manager", manager)

    app.step_developing_plan()

    manager.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "Requirements"
    assert "docs/zh-TW/操作說明.md" in app.state["human_review_details"]


def test_developing_plan_fallback_pattern_detects_non_ascii_paths(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _write(app.workspace, "docs/zh-TW/操作說明.MD", "# 說明\n")
    _write(app.workspace, "docs/說明/tool.py", "def run():\n    pass\n")
    app.request_path.write_text(
        "請更新 docs/zh-TW/操作說明.MD 與 docs/說明/tool.py。", encoding="utf-8"
    )
    app.requirements_path.write_text(
        "目標檔案：docs/zh-TW/操作說明.MD, docs/說明/tool.py\n僅允許修改上述檔案。",
        encoding="utf-8",
    )
    plan = {
        "tasks": [
            {
                "id": "T-1",
                "description": "Update manual",
                "target_files": ["docs/zh-TW/操作說明.MD"],
                "section_heading": "# 說明",
                "rd_level": "middle",
                "qa_level": "middle",
            },
            {
                "id": "T-2",
                "description": "Update helper",
                "target_files": ["docs/說明/tool.py"],
                "rd_level": "middle",
                "qa_level": "middle",
            },
        ],
        "staffing": {"rd": {"middle": 1}, "qa": {"middle": 1}},
        "specialists": [],
    }
    manager = Mock(return_value=json.dumps(plan, ensure_ascii=False))
    monkeypatch.setattr(app, "call_manager", manager)

    app.step_developing_plan()

    prompt = manager.call_args.args[0]
    rule = prompt.split(
        "Cover every requested file and no files outside this list: ", 1
    )[1].split(". Related", 1)[0]
    assert json.loads(rule) == ["docs/zh-TW/操作說明.MD", "docs/說明/tool.py"]
    assert app.state["state"] == "REVIEWING_PLAN"
    plan_text = app.plan_path.read_text(encoding="utf-8")
    assert "docs/zh-TW/操作說明.MD" in plan_text
    assert "docs/說明/tool.py" in plan_text


@pytest.mark.parametrize(
    ("tasks", "expected_state"),
    [
        (
            [
                {
                    "id": "T-1",
                    "description": "Update README",
                    "target_files": ["README.md"],
                    "section_heading": "# Title",
                    "rd_level": "middle",
                    "qa_level": "middle",
                },
                {
                    "id": "T-2",
                    "description": "Update manual",
                    "target_files": ["docs/zh-TW/操作說明.md"],
                    "section_heading": "# 操作說明",
                    "rd_level": "middle",
                    "qa_level": "middle",
                },
            ],
            "REVIEWING_PLAN",
        ),
        (
            [
                {
                    "id": "T-1",
                    "description": "Update README only",
                    "target_files": ["README.md"],
                    "section_heading": "# Title",
                    "rd_level": "middle",
                    "qa_level": "middle",
                }
            ],
            "WAITING_FOR_OWNER",
        ),
        (
            [
                {
                    "id": "T-1",
                    "description": "Update README",
                    "target_files": ["README.md"],
                    "section_heading": "# Title",
                    "rd_level": "middle",
                    "qa_level": "middle",
                },
                {
                    "id": "T-2",
                    "description": "Update manual",
                    "target_files": ["docs/zh-TW/操作說明.md"],
                    "section_heading": "# 操作說明",
                    "rd_level": "middle",
                    "qa_level": "middle",
                },
                {
                    "id": "T-3",
                    "description": "Unrequested file",
                    "target_files": ["docs/zh-TW/額外.md"],
                    "section_heading": "# 額外",
                    "rd_level": "middle",
                    "qa_level": "middle",
                },
            ],
            "WAITING_FOR_OWNER",
        ),
    ],
)
def test_developing_plan_validates_non_ascii_target_coverage(
    initialized_orchestrator, monkeypatch, tasks, expected_state
):
    app = initialized_orchestrator
    _write(app.workspace, "README.md", "# Title\n")
    _write(app.workspace, "docs/zh-TW/操作說明.md", "# 操作說明\n")
    _write(app.workspace, "docs/zh-TW/額外.md", "# 額外\n")
    app.request_path.write_text(
        "只修改 README.md 與 docs/zh-TW/操作說明.md。", encoding="utf-8"
    )
    app.requirements_path.write_text(
        "更新 README.md 與 docs/zh-TW/操作說明.md。", encoding="utf-8"
    )
    monkeypatch.setattr(
        app,
        "call_manager",
        Mock(
            return_value=json.dumps(
                {
                    "tasks": tasks,
                    "staffing": {"rd": {"middle": 1}, "qa": {"middle": 1}},
                    "specialists": [],
                },
                ensure_ascii=False,
            )
        ),
    )

    app.step_developing_plan()

    assert app.state["state"] == expected_state
    if expected_state == "REVIEWING_PLAN":
        target_section = (
            app.plan_path.read_text(encoding="utf-8")
            .split("## Target Files\n", 1)[1]
            .split("\n##", 1)[0]
        )
        assert "- `docs/zh-TW/操作說明.md`" in target_section
    else:
        assert app.state["human_review_source"] == "Manager"
        assert app.state["tasks"] == []
