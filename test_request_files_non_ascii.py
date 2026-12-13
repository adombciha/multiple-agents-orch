import json
from unittest.mock import Mock

from orchestrator.roles.base_agent import declared_request_files, missing_request_files


def test_declared_files_include_non_ascii_path_segments():
    request = "Target files: README.md, docs/zh-TW/操作說明.md"

    assert declared_request_files(request) == ["README.md", "docs/zh-TW/操作說明.md"]


def test_declared_files_split_cjk_prose_without_spaces():
    request = "只修改docs/zh-TW/操作說明.md和README.md"

    assert declared_request_files(request) == ["docs/zh-TW/操作說明.md", "README.md"]


def test_declared_files_from_scope_bullets_with_non_ascii():
    request = "## Files\n- docs/zh-TW/軟體手冊.md\n- orchestrator/main.py"

    assert declared_request_files(request) == [
        "docs/zh-TW/軟體手冊.md",
        "orchestrator/main.py",
    ]


def test_missing_request_files_reports_omitted_non_ascii_file():
    request = "只修改 docs/zh-TW/操作說明.md 和 README.md"

    assert missing_request_files(request, "Edit README.md") == [
        "docs/zh-TW/操作說明.md"
    ]
    assert not missing_request_files(
        request, "Edit README.md and docs/zh-TW/操作說明.md"
    )


def test_plan_scope_rule_lists_non_ascii_target(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    files = ["README.md", "docs/zh-TW/操作說明.md"]
    for name in files:
        path = app.workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Title\n", encoding="utf-8")
    app.request_path.write_text("只修改 README.md 與 docs/zh-TW/操作說明.md。")
    app.requirements_path.write_text("更新 README.md 與 docs/zh-TW/操作說明.md。")
    task = {
        "id": "task-1",
        "description": "Update the documents",
        "target_files": files,
        "rd_level": "middle",
        "qa_level": "middle",
    }
    call = Mock(
        return_value=json.dumps(
            {
                "tasks": [task],
                "staffing": {"rd": {"middle": 1}, "qa": {"middle": 1}},
                "specialists": [],
            }
        )
    )
    monkeypatch.setattr(app, "call_manager", call)

    app.step_developing_plan()

    prompt = call.call_args_list[0].args[0]
    rule = prompt.split(
        "Cover every requested file and no files outside this list: ", 1
    )[1].split(". Related", 1)[0]
    assert json.loads(rule) == files


def test_path_guards_still_hold():
    assert declared_request_files("只修改README.md") == ["README.md"]
    assert not declared_request_files("Only modify /abs/說明.md and x/../說明.md")
    assert not declared_request_files("Only modify docs/x.mdx")
