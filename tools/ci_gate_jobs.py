#!/usr/bin/env python3
"""ci_gate_jobs: one verdict per job across its attempts. Standard library only.

A rerun of a job is a new attempt of the same job name. The gate must not
read a later attempt that was cancelled or skipped as the job's result when
an earlier attempt was conclusive: the job passed, and the rerun was never
a verdict. A later failure still overrides an earlier pass, and a later
attempt that is still running keeps the gate waiting.

Every si4ai repo's ci_gate calls collapse() on the jobs it read with the
jobs API's filter=all, so no repo keeps its own copy of this rule.
"""
from __future__ import annotations

# A result that decides a job.
CONCLUSIVE = frozenset({"success", "failure", "timed_out", "startup_failure"})
# A result that never decides: a newer one does not hide an older pass, and an
# older one is not the job's result when nothing conclusive exists.
IGNORED = frozenset({"cancelled", "skipped"})


def _order(job: dict) -> tuple:
    return (int(job.get("attempt") or 1), job.get("completed_at") or "", int(job.get("id") or 0))


def collapse(jobs: list[dict]) -> list[dict]:
    """One entry per job name: the newest attempt, unless it is cancelled or skipped and
    an older attempt was conclusive; then the newest conclusive one.

    Each job is a dict with name, conclusion, status and, from the jobs API, attempt
    (run_attempt), completed_at and id. A newest attempt that is queued or running
    stays as it is, and so does a newest failure. Order of first appearance is kept."""
    groups: dict[str, list[dict]] = {}
    for job in jobs:
        groups.setdefault(job.get("name") or "", []).append(job)
    out = []
    for group in groups.values():
        newest = max(group, key=_order)
        if (newest.get("conclusion") or "").lower() in IGNORED:
            decided = [j for j in group if (j.get("conclusion") or "").lower() in CONCLUSIVE]
            if decided:
                newest = max(decided, key=_order)
        out.append(newest)
    return out


def jobs_from_api(raw: list[dict]) -> list[dict]:
    """The jobs API's rows (filter=all) as the dicts collapse() reads."""
    return [
        {
            "name": job.get("name") or "",
            "conclusion": job.get("conclusion") or "",
            "status": job.get("status") or "",
            "workflow": "",
            "attempt": int(job.get("run_attempt") or 1),
            "completed_at": job.get("completed_at") or "",
            "id": int(job.get("id") or 0),
        }
        for job in raw
    ]
