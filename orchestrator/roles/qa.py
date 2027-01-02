from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestrator.backends.local_resources import LocalResourceBusy
from orchestrator.core import junit_report
from orchestrator.core.config import DEFAULT_CONFIG
from orchestrator.core.errors import ResponseContractError
from orchestrator.delivery import acceptance, verification
from orchestrator.memory import role_memory
from orchestrator.roles.base_agent import BaseAgent
from orchestrator.roles.qa_report import (
    QA_RESPONSE_SCHEMA,
    qa_code_findings,
    qa_verdict,
    render_qa_json,
    render_qa_reports,
)
from orchestrator.staff import scoring

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator


def _extract_marker(
    qa_reports: Sequence[tuple[str, str, str]], marker: str
) -> str | None:
    """Pull the value after a `MARKER:` line QA was told to add only when
    it applies. Weak local models don't reliably follow "only add this
    line if X" -- they often add it anyway with a "None"/"not needed"
    value instead of omitting it, so a naive extraction would treat that
    as a real, actionable signal. Filter those out here."""
    no_op_starts = (
        "none",
        "n/a",
        "na ",
        "no ",
        "not needed",
        "not required",
        "not applicable",
        "nothing",
    )
    for _, _, report in qa_reports:
        for line in report.splitlines():
            stripped = line.strip()
            if stripped.upper().startswith(f"{marker}:"):
                value = stripped.split(":", 1)[1].strip()
                # Weak models wrap the "not needed" filler in punctuation
                # ("(None immediately required, but...)") that a plain
                # startswith check misses -- strip leading non-alphanumerics
                # before comparing.
                bare = re.sub(r"^[^a-zA-Z0-9]+", "", value).lower()
                # Require enough real content to be an actionable value at
                # all -- weak models sometimes truncate mid-line into
                # near-nothing (e.g. a bare "\"), which isn't a "none
                # needed" filler but is equally useless to act on.
                if len(bare) >= 5 and not bare.startswith(no_op_starts):
                    return value
    return None


_MISSING_DEPENDENCY_SIGNALS = re.compile(
    r"modulenotfounderror|no module named|importerror|command not found|"
    r"not installed|not found on path|not found in path|executable not found|"
    r"missing dependency|cannot find (?:the )?(?:executable|binary|module)",
    re.IGNORECASE,
)


def qa_environment_dependency(output: str) -> bool:
    """Exclude missing imports caused by a test's site-disabled child runtime."""
    blocks = re.split(r"(?m)^[_=]{3,}[^\n]*[_=]{3,}\s*$", output)
    for block in blocks:
        isolated_child = re.search(
            r"(?:CompletedProcess|CalledProcessError|File [\"']<string>[\"'])", block
        ) and (
            re.search(r"[\"'\s]-S(?=[\"'\s,])", block)
            or (
                re.search(r"E\s+AssertionError:.*Traceback", block)
                and re.search(r"No module named [\"']pytest[\"']", block)
            )
        )
        if isolated_child:
            continue
        if _MISSING_DEPENDENCY_SIGNALS.search(block):
            return True
    return False


def qa_excerpt(text: str, limit: int) -> str:
    """Bound UTF-8 evidence without rewriting quoted source text."""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    marker = "\n[TRUNCATED: excerpt only; omitted content is not verified.]\n"
    available = limit - len(marker.encode("utf-8"))
    head = available * 2 // 3
    return (
        encoded[:head].decode("utf-8", errors="ignore")
        + marker
        + encoded[-(available - head) :].decode("utf-8", errors="ignore")
    )


def qa_test_excerpt(output: str) -> str:
    """Keep representative diagnostics and pytest's failure summary within budget."""
    if len(output.encode("utf-8")) <= 4500:
        return output
    lines = output.splitlines()
    summary = "\n".join(
        line for line in lines if line.startswith(("FAILED ", "ERROR "))
    )
    errors = "\n".join(dict.fromkeys(line for line in lines if line.startswith("E ")))
    return (
        "[TRUNCATED TEST OUTPUT: full output remains in test_results.txt]\n"
        + "Failure list (excerpt):\n"
        + qa_excerpt(summary, 1000)
        + "\nError diagnostics (excerpt):\n"
        + qa_excerpt(errors, 1200)
        + "\nOutput beginning/end (excerpts):\n"
        + qa_excerpt(output, 2000)
    )


def qa_git_evidence(
    orchestrator: AgentOrchestrator, target_files: list[str]
) -> str | None:
    """Task diff since the shared baseline plus untracked target files; None after pausing when Git evidence fails."""
    from orchestrator.delivery import delivery

    try:
        evidence = delivery.collect_diff_evidence(
            orchestrator,
            include_diff=True,
            include_status=True,
            status_paths=target_files,
            include_untracked_diffs=True,
        )
    except RuntimeError as error:
        orchestrator.pause_for_human_review(
            "Orchestrator", f"Git QA evidence failed: {error}", "TESTING", "TESTING"
        )
        return None
    return "\n".join([evidence["diff"], *evidence["untracked_diffs"]])


def _penalize_developer(orchestrator: AgentOrchestrator, rd_level: str) -> None:
    """Charge a failed verification to the backend that delivered the code."""
    role = f"developer_{rd_level}"
    backend = orchestrator.delivered_backend(role, orchestrator.get_backend(role))
    scoring.record_worker_event(orchestrator, "rd", rd_level, backend, role, -0.5)


def _record_junit_events(
    orchestrator: AgentOrchestrator, output: str, xml: Path
) -> None:
    """One test_failed event per failed node ID, passed tracked lesson IDs, then status."""
    status = "environment"
    if not qa_environment_dependency(output):
        failed = junit_report.failed_node_ids(xml)
        status = "missing" if failed is None else "ok"
        for node_id, test_file in failed or []:
            role_memory.record_event(
                orchestrator,
                "developer",
                "test_failed",
                key=node_id,
                files=(test_file,) if test_file else (),
            )
        if status == "ok":
            tracked = role_memory.tracked_test_lesson_keys(orchestrator)
            if tracked:
                for node_id, test_file in junit_report.passed_node_ids(xml) or []:
                    if node_id in tracked:
                        role_memory.record_event(
                            orchestrator,
                            "developer",
                            "test_passed",
                            key=node_id,
                            files=(test_file,) if test_file else (),
                        )
    role_memory.record_event(orchestrator, "developer", "junit_status", detail=status)


def _uses_default_test_command(test_cmd: str) -> bool:
    """True for the default test_command, optionally preceded by VAR=value prefixes."""
    default_cmd = DEFAULT_CONFIG["test_command"]
    if test_cmd == default_cmd:
        return True
    if not isinstance(test_cmd, str) or not test_cmd.endswith(default_cmd):
        return False
    prefix = test_cmd[: -len(default_cmd)]
    if not prefix or prefix[-1] not in (" ", "\t") or "\n" in prefix or "\r" in prefix:
        return False
    try:
        lexer = shlex.shlex(prefix, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return False
    return bool(tokens) and all(
        re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token) for token in tokens
    )


def _run_test_command(
    orchestrator: AgentOrchestrator, before: object
) -> tuple[str, int, str]:
    """Run the configured test command; returns (command, exit code, output)."""
    from orchestrator.core.log import log_info

    test_cmd = orchestrator.config.get("test_command", "git diff --stat")
    if (
        before is not None
        and _uses_default_test_command(test_cmd)
        and any(
            item["kind"] == "pytest"
            for item in orchestrator.state["acceptance_criteria"]
        )
    ):
        test_cmd = test_cmd.removesuffix(" -q") + " -v"
    log_info(f"Running test command: {test_cmd}")
    xml = junit_report.xml_path(orchestrator)
    xml.unlink(missing_ok=True)  # a stale report must never count for this run
    env = junit_report.pytest_env(
        orchestrator.agent_workspace(), test_cmd, os.environ, xml
    )
    note = ""
    if env is not None:
        note = f"[orchestrator] PYTEST_ADDOPTS={env['PYTEST_ADDOPTS']}\n"
        log_info(note.strip())
    code, output = orchestrator.run_command(
        ["bash", "-c", test_cmd],
        timeout=600,
        capture=True,
        progress_path=orchestrator.test_results_path,
        env=env,
    )
    _record_junit_events(orchestrator, output, xml)
    return test_cmd, code, note + output


class QAAgent(BaseAgent):

    def __init__(self, orchestrator: AgentOrchestrator) -> None:
        super().__init__(orchestrator)
        self.qa_sources: dict[str, dict[str, Any]] = {}

    def _render_and_record(self, qa_reports: Sequence[tuple[str, str, str]]) -> str:
        """Persist each worker's verdict and who gave it, then render the report."""
        self.orchestrator.state["qa_verdicts"] = [
            {
                "worker": worker_id,
                "level": level,
                "status": qa_verdict(report),
                **self.qa_sources.get(worker_id, {}),
            }
            for worker_id, level, report in qa_reports
        ]
        return render_qa_reports(qa_reports, self.qa_sources)

    def _call_qa_model(
        self,
        worker_id: str,
        level: str,
        prompt: str,
        system_prompt: str,
        validator: Callable[[str], bool],
    ) -> tuple[str | None, RuntimeError | None]:
        """Return (report, None); (None, error) when routes are exhausted;
        (None, None) after pausing for a busy local resource."""
        self.qa_sources.pop(worker_id, None)
        self.orchestrator._last_delivery = None
        self.orchestrator._last_route_meta = None
        try:
            report = self.call_agent(
                f"qa_{level}",
                prompt,
                system_prompt,
                response_validator=validator,
                response_schema=QA_RESPONSE_SCHEMA,
            )
            source = self.orchestrator.delivery_source(f"qa_{level}")
            if source:
                self.qa_sources[worker_id] = source
            return report, None
        except LocalResourceBusy as error:
            from orchestrator.core.status import OwnerPauseKind

            self.orchestrator.pause_for_human_review(
                "QA_RESPONSE",
                f"Local inference resource busy: {error}. "
                "The pending local inference request was not sent; retry TESTING when the local resource is available.",
                "TESTING",
                "TESTING",
                decision_kind=OwnerPauseKind.RESUME,
            )
            return None, None
        except RuntimeError as error:
            self.orchestrator._last_delivery = None
            self.orchestrator._last_route_meta = None
            return None, error

    def step_testing(self) -> None:
        from orchestrator.core.log import log_header, log_success, log_warning

        log_header("5. TESTING & VERIFICATION (QA Agent)")
        self.orchestrator.state.pop("qa_verdicts", None)
        target_files = list(
            dict.fromkeys(
                path
                for task in self.orchestrator.state.get("tasks", [])
                for path in task.get("target_files", [])
            )
        )
        docs_only = bool(target_files) and all(
            Path(path).suffix.lower() == ".md" for path in target_files
        )
        before = acceptance.qa_revision(self.orchestrator)
        document_contents = []
        if docs_only:
            test_cmd = "Document-scope Markdown review"
            errors = []
            workspace = self.orchestrator.agent_workspace().resolve()
            for target in target_files:
                path = (workspace / target).resolve()
                if not path.is_relative_to(workspace) or not path.is_file():
                    errors.append(f"Missing or invalid Markdown target: {target}")
                    continue
                try:
                    content = path.read_text(encoding="utf-8")
                except (OSError, UnicodeError) as exc:
                    errors.append(f"Cannot read Markdown target {target}: {exc}")
                    continue
                if not content.strip():
                    errors.append(f"Empty Markdown target: {target}")
                document_contents.append(f"### {target}\n{content}")
            code = 1 if errors else 0
            output = (
                "\n".join(errors)
                if errors
                else f"Read {len(target_files)} Markdown target(s)."
            )
        else:
            test_cmd, code, output = _run_test_command(self.orchestrator, before)

        verification.record_run(
            self.orchestrator, test_cmd, code, output, target_files, docs_only
        )
        acceptance.record_qa(self.orchestrator, test_cmd, code, output, before=before)

        if code in (126, 127):
            log_warning(
                f"[!] Test command could not run (exit {code}): environment problem, not a code failure. Pausing for human review."
            )
            self.orchestrator.pause_for_human_review(
                "QA",
                f"Test command failed to launch (exit {code}), so no tests were executed.\nCommand: {test_cmd}\nOutput:\n{output}\nFix test_command in config.json, then approve to re-run TESTING.",
                "TESTING",
                "TESTING",
                decision_kind="retry_testing",
            )
            return

        agent_context = json.dumps(
            self.orchestrator.read_agent_context(), ensure_ascii=False
        )
        request_path = (
            self.orchestrator.request_path
            if self.orchestrator.request_path.exists()
            else self.orchestrator.requirements_path
        )
        request = (
            request_path.read_text(encoding="utf-8") if request_path.exists() else ""
        )
        approval = self.orchestrator.implementation_approval_evidence()

        if docs_only:
            git_diff = "\n\n".join(document_contents)
        elif self.orchestrator.has_git:
            git_evidence = qa_git_evidence(self.orchestrator, target_files)
            if git_evidence is None:
                return
            git_diff = git_evidence
        else:
            git_diff = "No git repository, changes are directly in workspace."

        environment_dependency = qa_environment_dependency(output)
        test_excerpt = qa_test_excerpt(output)
        tasks = self.orchestrator.state.get("tasks", [])
        qa_workers, qa_assignments = self.orchestrator.allocate_workers("qa", tasks)
        qa_reports = []
        invalid_workers = []
        for worker_id, level in qa_workers:
            assigned_tasks = [
                {
                    key: task.get(key)
                    for key in (
                        "id",
                        "description",
                        "complexity",
                        "rd_level",
                        "qa_level",
                        "target_files",
                    )
                }
                for task in tasks
                if qa_assignments.get(task["id"]) == worker_id
            ]
            if not assigned_tasks:
                continue
            review_intro = (
                "Review the complete Markdown targets for accuracy, structure, links, and code fences. No project test command was run."
                if docs_only
                else "Analyze the test execution results for your assigned changes."
            )
            evidence_label = "Markdown Target Contents" if docs_only else "Git Diff"
            diagnostic_instruction = (
                ""
                if docs_only
                else "Check whether the actual test output hides relevant diagnostics. If the command needs improvement, put the exact command and reason in test_command_suggestion; otherwise use null."
            )
            qa_prompt = (
                f"{review_intro}\n\nMachine Context:\n{qa_excerpt(agent_context, 600)}\n\nAssigned Tasks:\n{qa_excerpt(json.dumps(assigned_tasks, ensure_ascii=False), 1400)}"
                f"\n\n{evidence_label}:\n{qa_excerpt(git_diff, 2400)}\n\nRaw Test Output (bounded excerpts):\n{test_excerpt}\nTest Exit Code: {code}\n\n"
                "Sections marked TRUNCATED are partial evidence, not proof that omitted checks passed. Never infer missing dependencies or defects from omitted content. "
                "Assess correctness and safety using the supplied evidence. Use status PASSED only when no blocking defects remain; otherwise use FAILED and list concrete findings. "
                f"{diagnostic_instruction}\n"
                "Only when the raw output establishes a missing environment dependency, put the required human install command in dependency_install_needed; otherwise use null. Environment repairs are not Developer code tasks. "
                "Missing imports inside a test child launched with -S (disabled site packages) require checking the child launcher, import paths and isolation code; do not prescribe installing packages into the parent environment. "
                f"Environment dependency supported by runtime evidence: {environment_dependency}."
            )
            qa_prompt += (
                f"\n\nOriginal Request (authoritative over derived tasks/reviews):\n{qa_excerpt(request, 2000)}"
                f"\nActual Test Command: {qa_excerpt(test_cmd, 400)}\nOwner Approval Evidence: {qa_excerpt(json.dumps(approval, ensure_ascii=False), 600)}\n"
                "Missing or stale approval evidence means unknown, not proof of unauthorized editing. "
                "Distinguish restrictions on the delivered tool at runtime from isolated test fixtures; do not extend a runtime no-write rule to all tests without explicit request evidence. "
                "Do not demand excluded real-model performance tests or treat unavailable measurements as code defects. "
                "Evaluate the actual command and exit code; do not claim full regression was absent just because no separate narrative says it ran. "
                "For FAILED, populate the findings array. Each code finding must have kind='code', file (an assigned target), "
                "requirement (an exact quote from Original Request), evidence (an exact excerpt from raw output or the supplied diff), and fix (the concrete in-scope code change). "
                "Use kind='process' or 'environment' for non-code issues; never ask RD to encode approval or delivery status into product source. "
                "If tests pass, a code rejection requires grounded code findings; uncertainty alone does not establish a defect."
            )
            system_prompt = (
                "You are a Senior Quality Assurance Engineer. Review complex/design/high-risk tasks and their regressions."
                if level == "senior"
                else "You are a Middle Quality Assurance Engineer. Review moderate feature work and integration regressions."
                if level == "middle"
                else "You are a Junior Quality Assurance Engineer. Verify routine task behavior and obvious regressions; flag design risks for senior QA."
            )

            def valid_report(
                value: str, worker_id: str = worker_id, level: str = level
            ) -> bool:
                verdict = qa_verdict(value)
                return verdict is not None and (
                    verdict != "FAILED"
                    or code != 0
                    or bool(
                        qa_code_findings(
                            value, target_files, f"{output}\n{git_diff}", request
                        )
                    )
                    or bool(
                        environment_dependency
                        and _extract_marker(
                            [(worker_id, level, value)], "DEPENDENCY_INSTALL_NEEDED"
                        )
                    )
                )

            def valid_json(value: str) -> bool:
                try:
                    rendered = render_qa_json(value)
                except (TypeError, ValueError) as error:
                    raise ResponseContractError(
                        f"Invalid QA JSON/schema: {error}"
                    ) from error
                if code != 0 and qa_verdict(rendered) == "PASSED":
                    raise ResponseContractError(
                        f"QA PASSED contradicts test exit code {code}; report the observed failure."
                    )
                if not valid_report(rendered):
                    raise ResponseContractError(
                        "QA FAILED lacks grounded in-scope code findings or a missing dependency "
                        "established by raw output. Cite an assigned file, exact request quote, "
                        "and exact test/diff evidence; do not invent defects from uncertainty."
                    )
                return True

            qa_prompt += (
                "\nOUTPUT CONTRACT: Return exactly one JSON object matching the following schema; no Markdown, headings or marker lines. "
                "Put code/process/environment findings in findings, install commands in dependency_install_needed, and command suggestions in test_command_suggestion. "
                "PASSED requires an empty findings array and null dependency_install_needed. FAILED needs actual blocking evidence; unsupported concerns are not defects.\n"
                + json.dumps(QA_RESPONSE_SCHEMA)
            )
            system_prompt += " Return only the supplied JSON schema, without Markdown."
            report, exhausted = self._call_qa_model(
                worker_id, level, qa_prompt, system_prompt, valid_json
            )
            if exhausted is not None:
                invalid_workers.append(worker_id)
                qa_reports.append(
                    (
                        worker_id,
                        level,
                        f"QA routes exhausted without a valid structured response: {exhausted}",
                    )
                )
                continue
            if report is None:
                return
            if report.lstrip().startswith("{"):
                try:
                    report = render_qa_json(report)
                except (TypeError, ValueError):
                    invalid_workers.append(worker_id)
                    qa_reports.append(
                        (worker_id, level, "Invalid QA JSON; no verdict accepted.")
                    )
                    continue
            qa_reports.append((worker_id, level, report))
        qa_report = self._render_and_record(qa_reports)
        if qa_reports:
            self.orchestrator.state["last_qa_level"] = max(
                (level for _, level, _ in qa_reports),
                key=("junior", "middle", "senior").index,
            )

        with open(self.orchestrator.qa_report_path, "w", encoding="utf-8") as f:
            f.write(qa_report)
        log_success(
            f"QA report generated and saved to {self.orchestrator.qa_report_path}"
        )

        if invalid_workers or not qa_reports:
            self.orchestrator.state.pop("qa_dissenting_levels", None)
            self.orchestrator.pause_for_human_review(
                "QA_RESPONSE",
                f"QA output contract failed after bounded correction/fallback: {', '.join(invalid_workers) or 'no assigned QA workers'}. "
                f"No code defect was established by these responses. Test exit code: {code}. "
                "Retry TESTING after checking the QA backend.\n\n" + qa_report[:2000],
                "TESTING",
                "TESTING",
                decision_kind="resume",
            )
            return

        test_command_suggestion = _extract_marker(qa_reports, "TEST_COMMAND_SUGGESTION")
        if test_command_suggestion:
            self.orchestrator.state["test_command_suggestion"] = test_command_suggestion
            log_warning(
                f"[!] QA suggests updating test_command: {test_command_suggestion}"
            )
        else:
            self.orchestrator.state.pop("test_command_suggestion", None)

        dependency_install_needed = _extract_marker(
            qa_reports, "DEPENDENCY_INSTALL_NEEDED"
        )
        if dependency_install_needed and not environment_dependency:
            # A missing child import under -S does not establish a missing parent package.
            log_warning(
                f"[!] QA suggested installation without supporting parent-environment evidence; ignoring: {dependency_install_needed}"
            )
            dependency_install_needed = None
        if dependency_install_needed:
            from orchestrator.core.status import OwnerPauseKind

            log_warning(
                f"[!] QA reports a missing environment dependency, not a code issue. Pausing for human review: {dependency_install_needed}"
            )
            self.orchestrator.pause_for_human_review(
                "QA",
                f"QA reports that test failures/skips are caused by a missing environment dependency, not a code bug. A human needs to install it, then approve to re-run TESTING.\n\nRun this:\n```bash\n{dependency_install_needed}\n```\n\nQA report:\n{qa_report[:2000]}",
                "TESTING",
                "TESTING",
                decision_kind=OwnerPauseKind.RETRY_TESTING,
            )
            return

        def passed(report: str) -> bool:
            return qa_verdict(report) == "PASSED"

        qa_weights = self.orchestrator.config.get("worker_weights", {}).get("qa", {})
        weighted_votes = sum(
            float(qa_weights.get(level, 1.0)) * (1 if passed(report) else -1)
            for _, level, report in qa_reports
        )
        total_weight = sum(
            float(qa_weights.get(level, 1.0)) for _, level, _ in qa_reports
        )
        vote_ratio = weighted_votes / total_weight if total_weight else 0.0
        vote_threshold = self.orchestrator.config.get("qa_vote_threshold", 0.6)
        is_passed = code == 0 and bool(qa_reports) and vote_ratio >= vote_threshold

        if is_passed:
            log_success("QA verification PASSED!")
            self.orchestrator.state["state"] = "REVIEWING_CODE"
            self.orchestrator.state.pop("qa_dissenting_levels", None)
            self.orchestrator.save_state()
        else:
            findings = [
                item
                for _, _, report in qa_reports
                for item in qa_code_findings(
                    report, target_files, f"{output}\n{git_diff}", request
                )
            ]
            repair_feedback = (
                "Grounded code findings:\n" + json.dumps(findings, ensure_ascii=False)
                if findings
                else "Repair the failures shown in the raw test output. QA prose established no additional code defect."
            )
            log_warning("QA verification FAILED!")
            self.orchestrator.state["qa_dissenting_levels"] = sorted(
                {level for _, level, report in qa_reports if not passed(report)}
            )
            completed_rd_levels: set[str] = {
                str(rd_level)
                for t in tasks
                if t.get("status") == "completed"
                and (rd_level := t.get("rd_level")) is not None
            }
            self.orchestrator.request_revision(
                source="QA",
                feedback=repair_feedback,
                description=f"Fix QA verification issues.\nTest exit code: {code}\nTest output:\n{test_excerpt}\n{repair_feedback}",
                prefix="FIX-QA",
                target_files=self.orchestrator.relevant_target_files(
                    f"{output}\n{repair_feedback}", primary=output
                ),
                resume_state="IMPLEMENTING",
                pass_state="REVIEWING_CODE",
                escalate_backend=True,
                penalty_levels=completed_rd_levels,
                log_label="code based on QA report",
            )
