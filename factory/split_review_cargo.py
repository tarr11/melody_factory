"""Cargo offload evidence for a clean, pinned split-review checkout."""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess

from .config import FactoryConfig


WORKSPACE_CHECK = ("check", "--workspace", "--tests")
CLOSURE_PARENT = "debt-score-split-ir-stage-a-closure-S1-S4"
_TEST_STACK = 'env.RUST_MIN_STACK.value="16777216"'
_CLOSURE_LIB = ("test", "-p", "melody-score", "--lib", "--config", _TEST_STACK, "--no-fail-fast",
                "--", "--test-threads=3")
_CLOSURE_CHECKS = (
    WORKSPACE_CHECK,
    _CLOSURE_LIB + (
        "canonical::draft::", "canonical::draft_rewrite::", "canonical::identity::",
        "canonical::identity_vectors::", "canonical::identity_source::", "canonical::refs::",
        "canonical::issuance_tests::", "canonical::import_schema::tests::", "canonical::accepted_context::tests::",
        "source_occurrences_", "provides_across_parts_issue_package_owned_exports_and_preserve_source_ranges",
        "mounted_chord_models_compile_keys_rows_and_function_calls",
        "default_safe_projection_rejects_per_function_maps_and_node_keyed_cache",
        "capability_export_retains_exact_direct_dependency_contract", "filtered_current_state_rejects_publicity_requirement",
        "mounted_model_key_feed_provider_rebinds_contracts", "composition_requirements_bind_nested_chord_local_providers_per_mount",
        "occurrence_value_and_outcome_use_the_exact_accepted_witness",
        "mixed_nested_type_preserves_shared_identity_and_rewrites_source_identity", "occurrence_issuance_agrees",
        "occurrence_handle_refuses", "package_projection_issuer", "package_projection_requires_a_census_entry",
        "hook_bindings_cannot_construct_source_occurrence", "schedule_scope_cannot",
    ),
    _CLOSURE_LIB + (
        "r51_direct_read_mounts_reject_substituted_descriptors_and_model_evidence",
        "composition_identities_project_claims_and_select_nominal_requirements_without_values",
        "mounted_models_derive_distinct_declaration_nominal_and_field_identities",
        "mounted_pure_members_compile_app_calls_types_outcomes_and_exact_routes",
        "structural_products_match_independent_scde_and_body_vectors",
        "field_defaults_match_independent_complete_record_sum_and_body_vectors", "model_defaults_complete_through",
        "sealed_receipt_promotes_all_seven", "receipt_missing_extra_reordered_stale_wrong_and_partial_rows_refuse",
        "descendant_cannot_construct_owner_issuer", "hook_bindings_child_cannot_construct_hook_binding_issuer",
        "feed_requirements_bind_and_forward_exact_mounted_provider_descriptors",
        "fixed_regex_check_bound_identity_rejects_donated_field_limits",
    ),
    ("test", "-p", "melody-score", "--doc", "--config", _TEST_STACK, "--no-fail-fast",
     "--", "canonical::", "--test-threads=3"),
)
_TEST_RESULT = re.compile(r"^test (.+?) \.\.\. (ok|FAILED|ignored)(?:, .*)?$")


def required_cargo_checks(parent: str, spec_text: str) -> tuple[tuple[str, ...], ...]:
    # The closure follow-up reuses the exact focused selections from the prior runs.
    # Acceptance text can opt into the standard check; it never supplies executable arguments.
    if parent == CLOSURE_PARENT:
        return _CLOSURE_CHECKS
    return (WORKSPACE_CHECK,) if "cargo check --workspace --tests" in (spec_text or "") else ()


def cargo_offload_dir(config: FactoryConfig) -> Path:
    return config.cargo_offload_dir or Path.home() / ".cache" / "melody-cargo-offload"


@dataclass(frozen=True)
class CargoReceipt:
    path: Path
    args: tuple[str, ...]
    exit_code: int
    fingerprint: str
    retained_at: float | None
    checkout: str | None

    @property
    def job(self) -> str:
        return self.path.parent.name


def _commit_tree(repo: Path, rev: str) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--end-of-options", f"{rev}^{{tree}}"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out or None
    except (OSError, subprocess.CalledProcessError):
        return None


def _capture_fingerprint(root: Path) -> str:
    # Match cargo-host-entry.py's capture fingerprint without executing code from the checkout.
    digest = hashlib.sha256()
    for base, dirs, files in os.walk(root, followlinks=False):
        directory = Path(base)
        rel = directory.relative_to(root)
        dirs[:] = sorted(d for d in dirs if d not in ("target", ".git")
                         and str(rel / d) not in (".claude/worktrees", ".local-cargo-host-ssh"))
        for name in sorted(files + [d for d in dirs if (directory / d).is_symlink()]):
            if rel == Path(".") and name == ".git":
                continue
            path = directory / name
            info = path.lstat()
            digest.update(str(path.relative_to(root)).encode() + b"\0")
            if stat.S_ISLNK(info.st_mode):
                digest.update(b"link\0" + os.readlink(path).encode())
            elif stat.S_ISREG(info.st_mode):
                digest.update(str(info.st_mode & 0o111).encode() + b"\0" + path.read_bytes())
            else:
                raise ValueError("Cargo capture contains a non-file")
            digest.update(b"\0")
    return digest.hexdigest()


def cargo_receipts(offload_dir: Path, repo: Path, head: str, *, fingerprint: str | None = None,
                   after: float | None = None):
    """Yield completed runner receipts for the requested Git tree."""
    head_tree = _commit_tree(repo, head)
    if head_tree is None:
        return
    tree_cache: dict[str, str | None] = {head: head_tree}
    for path in sorted((offload_dir / "requests").glob("*/*/request.json")):
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(request, dict) or request.get("phase") != "terminal":
            continue
        req_head = request.get("head")
        if not isinstance(req_head, str) or not req_head:
            continue
        args, rc = request.get("args"), request.get("result")
        if (not isinstance(args, list) or not args or not all(isinstance(arg, str) for arg in args)
                or args[0] not in ("check", "test") or type(rc) is not int):
            continue
        receipt = request.get("receipt")
        if (not isinstance(receipt, dict) or receipt.get("cleanup") != "finished"
                or receipt.get("source_binding_refused") is True
                or type(receipt.get("status_code")) is not int or receipt["status_code"] != rc):
            continue
        result, submission = receipt.get("result"), receipt.get("submission")
        if (not isinstance(result, dict) or result.get("outcome") != "completed"
                or result.get("incomplete") is not False or type(result.get("code")) is not int or result["code"] != rc
                or not isinstance(submission, dict) or submission.get("head") != req_head
                or submission.get("args") != args):
            continue
        capture = request.get("fingerprint")
        if (not isinstance(capture, str) or not re.fullmatch(r"[0-9a-f]{64}", capture)
                or submission.get("fingerprint") != capture or fingerprint not in (None, capture)):
            continue
        evidence = receipt.get("evidence")
        retained_at = evidence.get("retained_at") if isinstance(evidence, dict) else None
        if after is not None and (type(retained_at) not in (int, float) or not retained_at > after):
            continue
        if req_head not in tree_cache:
            tree_cache[req_head] = _commit_tree(repo, req_head)
        if tree_cache[req_head] != head_tree:
            continue
        yield CargoReceipt(path, tuple(args), rc, capture,
                           retained_at if type(retained_at) in (int, float) else None, request.get("repo"))


def _named_results(log: Path) -> list[dict]:
    try:
        with log.open(encoding="utf-8", errors="replace") as stream:
            return [{"name": m[1], "status": m[2]} for line in stream
                    if (m := _TEST_RESULT.fullmatch(line.rstrip()))]
    except FileNotFoundError:
        return []


def _result(config: FactoryConfig, receipt: CargoReceipt, head: str, logs: Path) -> dict:
    result = {"job": receipt.job, "head": head, "args": list(receipt.args),
              "exit_code": receipt.exit_code, "source_fingerprint": receipt.fingerprint}
    if receipt.args[0] == "test":
        relative = Path(receipt.path.parent.parent.name, receipt.job)
        sources = [logs / f"{receipt.job}.log", cargo_offload_dir(config) / "jobs" / relative / "evidence.log"]
        if config.cargo_log_archive_dir:
            sources.append(config.cargo_log_archive_dir / relative / "evidence.log")
        for source in sources:
            if names := _named_results(source):
                result["tests"] = names
                break
    return result


def missing_cargo_checks(required: tuple[tuple[str, ...], ...], results: list[dict]) -> list[tuple[str, ...]]:
    return [args for args in required if not any(
        isinstance(result, dict) and result.get("args") == list(args) and type(result.get("exit_code")) is int
        and result["exit_code"] == 0 and (
            args[0] != "test" or (isinstance(result.get("tests"), list) and any(
                isinstance(test, dict) and test.get("status") == "ok" and isinstance(test.get("name"), str)
                and test["name"].strip() for test in result["tests"]
            ))
        )
        for result in results
    )]


def ensure_required_cargo_checks(
    config: FactoryConfig,
    checkout: Path,
    head: str,
    required: tuple[tuple[str, ...], ...],
    logs: Path,
) -> list[dict]:
    """Collect source-bound results and run missing checks through the configured wrapper."""
    offload_dir = cargo_offload_dir(config)
    fingerprint = _capture_fingerprint(checkout)

    def matching():
        return {receipt.path: receipt for receipt in cargo_receipts(offload_dir, checkout, head, fingerprint=fingerprint)}

    receipts = matching()
    results = [_result(config, receipt, head, logs) for receipt in receipts.values()]
    for step, args in enumerate(missing_cargo_checks(required, results), 1):
        command = shlex.join(("cargo", *args))
        if config.cargo_runner is None:
            raise ValueError(f"Configure cargo_runner with the production pc-cargo.sh path for {command}")
        config.ensure_current_source()
        logs.mkdir(parents=True, exist_ok=True)
        output = logs / f"step-{step}.log"
        try:
            with output.open("wb") as stream:
                # pc-cargo.sh owns test execution limits and cleanup.
                run = subprocess.run([str(config.cargo_runner), *args], cwd=checkout, stdin=subprocess.DEVNULL,
                                     stdout=stream, stderr=subprocess.STDOUT, check=False)
        except OSError as exc:
            raise ValueError(f"Cargo runner could not start {command}: {exc}; log: {output}") from exc
        if run.returncode:
            raise ValueError(f"Cargo runner failed {command} (exit {run.returncode}); log: {output}")
        if _capture_fingerprint(checkout) != fingerprint:
            raise ValueError(f"Cargo runner changed the pinned source during {command}; log: {output}")
        refreshed = matching()
        submitted = [receipt for path, receipt in refreshed.items() if path not in receipts
                     and receipt.checkout == str(checkout.resolve()) and receipt.args == args and receipt.exit_code == 0]
        if len(submitted) != 1:
            raise ValueError(f"Cargo runner did not produce a unique source-matched receipt for {command}; log: {output}")
        receipt = submitted[0]
        bound_log = output.rename(logs / f"{receipt.job}.log")
        evidence = _result(config, receipt, head, logs)
        if missing_cargo_checks((args,), [evidence]):
            raise ValueError(f"Cargo runner produced no named passing tests for {command}; log: {bound_log}")
        results.append(evidence)
        receipts = refreshed
    return sorted(results, key=lambda result: result["job"])
