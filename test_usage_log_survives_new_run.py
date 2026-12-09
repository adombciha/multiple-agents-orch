import json

LOG = b'{"run_id": "a"}\n{"run_id": "b"}\n'


def _seed(app):
    app.ai_dir.mkdir(parents=True, exist_ok=True)
    app.state_path.write_text(json.dumps({"state": "FAILED"}), encoding="utf-8")
    app.request_path.write_text("req", encoding="utf-8")
    (app.ai_dir / "run.log").write_text("log", encoding="utf-8")


def test_clear_run_artifacts_keeps_usage_log(initialized_orchestrator):
    app = initialized_orchestrator
    _seed(app)
    log = app.ai_dir / "llm_usage.jsonl"
    log.write_bytes(LOG)

    app.clear_run_artifacts()

    assert log.read_bytes() == LOG
    assert not app.request_path.exists()
    assert not (app.ai_dir / "run.log").exists()
    assert app.config_path.exists()


def test_clear_run_artifacts_keeps_nested_usage_log_from_disk_config(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    _seed(app)
    config = json.loads(app.config_path.read_text(encoding="utf-8"))
    config["llm_usage_log"] = "metrics/llm_usage.jsonl"
    app.config_path.write_text(json.dumps(config), encoding="utf-8")
    metrics = app.ai_dir / "metrics"
    metrics.mkdir()
    (metrics / "llm_usage.jsonl").write_bytes(LOG)
    (metrics / "other.txt").write_text("x", encoding="utf-8")

    app.clear_run_artifacts()

    assert (metrics / "llm_usage.jsonl").read_bytes() == LOG
    assert not (metrics / "other.txt").exists()


def test_clear_run_artifacts_without_usage_log_creates_none(initialized_orchestrator):
    app = initialized_orchestrator
    _seed(app)

    app.clear_run_artifacts()

    assert not (app.ai_dir / "llm_usage.jsonl").exists()
