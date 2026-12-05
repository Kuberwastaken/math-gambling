#!/usr/bin/env python3
"""Publish exact replay totals and an explicit geometry/cost scheduling preference."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import math
from pathlib import Path
import statistics
import sys
import time

from ingest import ROOT, MAX_REPLAYS, atomic_json, ledger_path, now, read_json, safe_profile_url
from coverage_index import publish_versions

_T0 = time.monotonic()

def phase(message):
    # stderr + flush: progress only, never mixes with JSON summaries on stdout.
    print(f"[aggregate +{time.monotonic() - _T0:.1f}s] {message}", file=sys.stderr, flush=True)

EPOCH_SIZE = 64
EXPLORATION = 0.4
CONTEXT_IDS = [f"c{i:02d}" for i in range(81)]


def load_kind(data, kind):
    return [read_json(path) for path in sorted((Path(data) / "receipts" / kind).glob("*/*.json"))]


def exposure(result):
    counters = result["counters"]
    # The engine's logical-position count describes finite checked positions, not odds.
    for key in ("quotient_points", "q_positions", "logical_q", "positions"):
        value = counters.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            parsed = int(value)
            if parsed >= 0:
                return parsed
    return 0


def initial_strategy():
    return {"schema": "math-gambling-strategy-v1", "epoch": 0, "through_verified_tasks": 0,
            "epoch_size": EPOCH_SIZE, "exploration_fraction": EXPLORATION,
            "objective": "verified logical quotient positions per server replay CPU second; not discovery probability",
            "reason": "No verified community observations yet; uniform exploration.",
            "contexts": [{"id": c, "weight": 1 / 81, "exploration_weight": 1 / 81,
                          "exploit_weight": 1 / 81, "sample_size": 0, "robust_cpu_ms": None} for c in CONTEXT_IDS]}


def legacy_calibrate(tasks, epoch):
    """Freeze a policy at a 64-task boundary; noisy client speed never enters it."""
    through = epoch * EPOCH_SIZE
    observations = defaultdict(list)
    for task in tasks[:through]:
        context = task["result"]["task"]["context"]
        cpu = task["server_replay_cpu_ms"]
        if context not in CONTEXT_IDS or not isinstance(cpu, (int, float)) or not math.isfinite(cpu) or cpu <= 0:
            raise ValueError("invalid verified timing/context in trusted ledger")
        observations[context].append((max(float(cpu), 0.01), exposure(task["result"])))
    usable = [positions / cpu for values in observations.values() for cpu, positions in values if positions > 0]
    baseline = statistics.median(usable) if usable else 1.0
    scores = {}
    for context in CONTEXT_IDS:
        values = observations[context]
        # Three samples before adaptation; each per-context score remains within 4x global median.
        sample = statistics.median([positions / cpu for cpu, positions in values]) if len(values) >= 3 else baseline
        scores[context] = min(4 * baseline, max(0.25 * baseline, sample))
    total = sum(scores.values())
    policy = initial_strategy()
    policy.update(epoch=epoch, through_verified_tasks=through,
                  reason="Epoch frozen after 64 new unique verified tasks. Median replay efficiency, 4x clipping, minimum three observations; 40% uniform exploration.")
    policy["contexts"] = []
    for context in CONTEXT_IDS:
        values = observations[context]
        exploit = scores[context] / total
        policy["contexts"].append({"id": context, "weight": EXPLORATION / 81 + (1 - EXPLORATION) * exploit,
                                    "exploration_weight": 1 / 81, "exploit_weight": exploit,
                                    "sample_size": len(values),
                                    "robust_cpu_ms": statistics.median([x[0] for x in values]) if values else None})
    return policy


CHECKPOINT_SCHEMA = "math-gambling-calibration-checkpoint-v1"


def aggregate(data, *, checkpoint_only=False, on_checkpoint=None):
    data = Path(data)
    tasks = sorted(load_kind(data, "tasks"), key=lambda x: x["sequence"])
    phase(f"loaded {len(tasks)} verified tasks")
    ids = [x["result"]["id"] for x in tasks]
    if len(ids) != len(set(ids)) or [x["sequence"] for x in tasks] != list(range(1, len(tasks) + 1)):
        raise ValueError("duplicate task or noncontiguous verified sequence")
    if checkpoint_only:
        # Calibration needs only the accepted-task ledger; defer the coverage
        # and receipt loads to the full pass.
        coverage, receipts, hits = None, [], []
    else:
        coverage = publish_versions(data, tasks)
        phase("coverage shards published")
        receipts, hits = load_kind(data, "issues"), load_kind(data, "hits")
        phase(f"loaded {len(receipts)} issue receipts and {len(hits)} hits")
    epoch = len(tasks) // EPOCH_SIZE
    previous = read_json(data / "strategy.json")
    if previous and previous.get("epoch", 0) > epoch:
        raise ValueError("verified task count regressed behind frozen policy")
    if not previous:
        previous = initial_strategy()
    # Migration starts only at a NEW boundary. Existing history is immutable.
    config_path = data / 'policy-config.json'
    config = read_json(config_path)
    if config is None:
        config = {'schema': 'mg114-policy-migration-v1', 'geometry_start_epoch': max(1, previous['epoch'] + 1)}
        atomic_json(config_path, config)
    start_epoch = config.get('geometry_start_epoch')
    if type(start_epoch) is not int or start_epoch < 1:
        raise ValueError('invalid policy migration boundary')
    if 'cpu_budget_start_epoch' not in config:
        config['cpu_budget_start_epoch']=max(start_epoch,previous['epoch']+1)
        atomic_json(config_path,config)
    cpu_start=config['cpu_budget_start_epoch']
    if type(cpu_start) is not int or cpu_start<start_epoch:raise ValueError('invalid CPU policy boundary')
    # Policy revision 2 (10% reserve, retired band) also begins only at the first
    # NEW boundary after it is introduced; frozen epochs are never rewritten.
    if 'policy_revision_2_start_epoch' not in config:
        config['policy_revision_2_start_epoch']=max(cpu_start,previous['epoch']+1)
        atomic_json(config_path,config)
    revision_start=config['policy_revision_2_start_epoch']
    if type(revision_start) is not int or revision_start<cpu_start:
        raise ValueError('invalid policy revision boundary')
    incremental = []
    def calibrate(tasks, number):
        if number < start_epoch:
            return legacy_calibrate(tasks, number)
        from geometric_policy import Calibrator, cpu_budget_policy
        if not incremental:
            incremental.append(Calibrator(tasks))
        revision=2 if number>=revision_start else 1
        policy=incremental[0].policy(number, revision)
        return cpu_budget_policy(policy, revision) if number>=cpu_start else policy
    recorded = read_json(data / "cluster.json", {}).get("calibration_history", [])
    if not isinstance(recorded, list):
        raise ValueError("invalid calibration history")
    history_by_epoch = {}
    for entry in recorded:
        number = entry.get("epoch") if isinstance(entry, dict) else None
        if (type(number) is not int or not 1 <= number <= epoch or number in history_by_epoch
                or entry.get("through_verified_tasks") != number * EPOCH_SIZE):
            raise ValueError("calibration history has a duplicate or unsupported boundary")
        history_by_epoch[number] = entry
    # The checkpoint carries the same deterministic history, committed on its
    # own right after calibration, so a killed report phase cannot force a full
    # recompute next run. It must agree with anything the published snapshot
    # already froze.
    # Epochs past the published snapshot are re-derived from tasks that a later
    # run replays again with fresh timings, so a checkpoint entry only counts
    # when the ledger prefix it was computed from is byte-for-byte the same.
    digester = hashlib.sha256()
    digests = {}
    for index, task in enumerate(tasks[:epoch * EPOCH_SIZE], 1):
        digester.update(f"{task['result']['id']}:{task['server_replay_cpu_ms']!r};".encode())
        if index % EPOCH_SIZE == 0:
            digests[index // EPOCH_SIZE] = digester.copy().hexdigest()
    checkpoint = read_json(data / "calibration-checkpoint.json", {}) or {}
    if checkpoint:
        if checkpoint.get("schema") != CHECKPOINT_SCHEMA or not isinstance(checkpoint.get("history"), list):
            raise ValueError("invalid calibration checkpoint")
        recorded_digests = checkpoint.get("ledger_digests")
        if not isinstance(recorded_digests, dict):
            recorded_digests = {}
        for entry in checkpoint["history"]:
            number = entry.get("epoch") if isinstance(entry, dict) else None
            if (type(number) is not int or not 1 <= number <= epoch
                    or entry.get("through_verified_tasks") != number * EPOCH_SIZE):
                raise ValueError("calibration checkpoint has an unsupported boundary")
            frozen = history_by_epoch.get(number)
            if frozen is not None:
                if frozen != entry:
                    raise ValueError("calibration checkpoint disagrees with published history")
                continue
            if recorded_digests.get(str(number)) != digests.get(number):
                continue  # ledger changed since checkpointed: recompute this epoch
            history_by_epoch[number] = entry
    # strategy.json and cluster.json are separately atomic. Reconstruct a missing
    # boundary from the authoritative ledger after interruption between replacements.
    computed = None
    history = []
    for update in range(1, epoch + 1):
        entry = history_by_epoch.get(update)
        if entry is None:
            computed = calibrate(tasks, update)
            entry = {"epoch": update, "through_verified_tasks": update * EPOCH_SIZE,
                     "updated_at": tasks[update * EPOCH_SIZE - 1]["verified_at"],
                     "objective": computed["objective"], "policy_version": computed.get("policy_version", "legacy-cost-v1"),
                     "exploration_fraction": computed.get("exploration_fraction", EXPLORATION),
                     "policy_revision": computed.get("policy_revision", 1),
                     "weights": {x["id"]: x["weight"] for x in computed["contexts"]}}
        history.append(entry)
    if previous["epoch"] != epoch:
        previous = computed if computed and computed["epoch"] == epoch else calibrate(tasks, epoch)
    if epoch and history[-1]["weights"] != {x["id"]: x["weight"] for x in previous["contexts"]}:
        raise ValueError("recorded epoch weights disagree with frozen policy")
    phase(f"calibration done: epoch {epoch}, {len(history)} history entries")
    # Persist the checkpoint before any later heavy phase: publish-checkpoint
    # commits this file mid-run, so even a cancelled report step leaves the next
    # run a resumed calibration instead of a growing recompute.
    atomic_json(data / "calibration-checkpoint.json",
                {"schema": CHECKPOINT_SCHEMA, "epoch": epoch,
                 "through_verified_tasks": epoch * EPOCH_SIZE,
                 "updated_at": tasks[epoch * EPOCH_SIZE - 1]["verified_at"] if epoch else None,
                 "history": history,
                 "ledger_digests": {str(number): digests[number] for number in range(1, epoch + 1)}})
    atomic_json(data / "strategy.json", previous)
    if on_checkpoint is not None:
        on_checkpoint()
    if checkpoint_only:
        phase("calibration checkpoint written; remaining report phases deferred")
        return None
    totals = Counter()
    context_tasks = defaultdict(list)
    people = {}
    profile_times = {}
    for task in tasks:
        result = task["result"]
        for key, value in result["counters"].items():
            if isinstance(value, (int, str)) and not isinstance(value, bool):
                numeric = int(value)
                if numeric < 0:
                    raise ValueError("negative verified counter")
                totals[key] += numeric
        context_tasks[result["task"]["context"]].append(task)
        person = task["contributor"]
        provenance = task["source"].get("submitter", "")
        # Leaderboard identity comes from GitHub's signed-in issue creator, never a claimed handle.
        if not provenance or task["source"].get("kind") != "issue":
            continue
        key = provenance.casefold()
        profile_times[key] = task["verified_at"]
        if key not in people:
            people[key] = dict(name=person["name"], github=provenance, github_verified=True,
                               claimed_github=person["github"], submitter=provenance,
                               verified_tasks=0, verified_computations=0)
        # Latest uniquely credited work may update the public alias/link.
        # Duplicate submissions cannot impersonate or overwrite a participant.
        people[key]["name"] = person["name"]
        people[key]["claimed_github"] = person["github"]
        url = safe_profile_url(person.get("url"))
        if url:
            people[key]["url"] = url
        else:
            people[key].pop("url", None)
        people[key]["verified_tasks"] += 1
        people[key]["verified_computations"] += int(result["counters"].get("generators", 0))
    phase("contributor and counter loop done")
    contexts = []
    for context in CONTEXT_IDS:
        rows = context_tasks[context]
        cpu = sum(x["server_replay_cpu_ms"] for x in rows)
        contexts.append({"id": context, "verified_tasks": len(rows), "replay_cpu_ms": cpu,
                         "exposure": str(sum(exposure(x["result"]) for x in rows)),
                         "mean_cpu_ms": cpu / len(rows) if rows else None})
    from contribution_credit import provisional_credit
    provisional = provisional_credit(receipts, set(ids))
    phase(f"provisional credit done: {len(provisional)} contributors")
    for key, credit in provisional.items():
        record = credit['record']; provenance = record['source']['submitter']; person = record['contributor']
        if key not in people:
            people[key] = dict(name=person['name'], github=provenance, github_verified=True,
                               claimed_github=person.get('github', ''), submitter=provenance,
                               verified_tasks=0, verified_computations=0)
        if credit['profile_at'] > profile_times.get(key, ''):
            people[key].update(name=person['name'], claimed_github=person.get('github',''))
            url = safe_profile_url(person.get('url'))
            if url: people[key]['url'] = url
            else: people[key].pop('url', None)
    for key, person in people.items():
        credit = provisional.get(key, {})
        person['provisional_tasks'] = credit.get('tasks', 0)
        person['provisional_computations'] = str(credit.get('inputs', 0))
        person['contributed_tasks'] = person['verified_tasks'] + credit.get('tasks', 0)
        person['contributed_computations'] = str(person['verified_computations'] + credit.get('inputs', 0))
    ranked = sorted(people.values(), key=lambda x: (-int(x['contributed_computations']), -x['contributed_tasks'], x['github']))[:100]
    for person in ranked:
        person["verified_computations"] = str(person["verified_computations"])
    banks = [{"issue": x["source"].get("number"), "url": x["source"].get("url", ""),
              "submitter": x["source"].get("submitter", ""), "status": x["status"],
              "unreplayed_tasks": len(x.get("unreplayed_tasks", [])), "audit_sample_failed": x.get("audit_sample_failed", False),
              "complete": x.get("complete", True), "processed_tasks": x.get("next_index", 0),
              "operational_error": x.get("operational_error"),
              "total_tasks": x["reported_tasks"], "accepted_tasks": len(x["accepted_tasks"]),
              "duplicate_tasks": len(x["duplicate_tasks"]), "rejected_tasks": len(x["rejected_tasks"]),
              "body_sha256": x["body_sha256"], "bank_digest": x["body_sha256"], "processed_at": x["processed_at"],
              "audit_path": str(ledger_path(data, "issues", x["source"]["id"]).relative_to(data))}
             for x in sorted(receipts, key=lambda x: x["processed_at"], reverse=True)[:500]]
    cluster = {"schema": "math-gambling-cluster-v1", "updated_at": now(),
               "totals": {"reported_receipts": len(receipts),
                          "reported_tasks": sum(x["reported_tasks"] for x in receipts),
                          "contributed_computations": str(int(totals.get('generators', 0)) + sum(x['inputs'] for x in provisional.values())),
                          "contributed_tasks": len(tasks) + sum(x['tasks'] for x in provisional.values()),
                          "provisional_computations": str(sum(x['inputs'] for x in provisional.values())),
                          "provisional_tasks": sum(x['tasks'] for x in provisional.values()),
                          "unreplayed_claims": sum(len(x.get("unreplayed_tasks", [])) for x in receipts),
                          "sampled_banks": sum(bool(x.get("negative_audit")) for x in receipts),
                          "verified_unique_tasks": len(tasks),
                          "verified_computations": str(totals.get("generators", 0)),
                          "zero_curve_tasks": sum(int(t["result"]["counters"].get("curves", 0)) == 0 for t in tasks),
                          "nonempty_curve_tasks": sum(int(t["result"]["counters"].get("curves", 0)) > 0 for t in tasks),
                          "replay_cpu_ms": sum(x["server_replay_cpu_ms"] for x in tasks),
                          "rejected_receipts": sum(x["status"] == "rejected" for x in receipts),
                          "partial_receipts": sum(x["status"] == "partial" for x in receipts),
                          "duplicate_tasks": sum(len(x["duplicate_tasks"]) for x in receipts),
                          "pending_banks": sum(not x.get("complete", True) for x in receipts),
                          "verified_hits": len(hits), "counters": {key: str(value) for key, value in sorted(totals.items())}},
               "coverage": {"revision": coverage[1]["revision"], "index": "coverage/index.json",
                            "verified_task_count": coverage[1]["verified_task_count"] + coverage[2]["verified_task_count"],
                            "engine_v1_verified_task_count": coverage[1]["verified_task_count"],
                            "engine_v2": {"revision": coverage[2]["revision"], "index": "coverage/v2/index.json",
                                          "verified_task_count": coverage[2]["verified_task_count"]}},
               "contexts": contexts,
               "contributors": ranked, "banks": banks,
               "discoveries": hits, "calibration_history": history,
               "integrity": {"method": "independent bounded Python replay and exact integer identity checks",
                             "coverage_scope": "unique deterministic tasks in selected finite norm-coordinate domains; not an exhaustive height search",
                             "epoch_size": EPOCH_SIZE, "reported_is_not_verified": True,
                             "unreplayed_claims_used_for_verified_credit_coverage_or_learning": False,
                             "leaderboard_policy": "mg114-contribution-credit-v1",
                             "provisional_credit": "unique inputs from complete banks with at least one matched random challenge; revoked on failed account audit; not certified coverage",
                             "client_timing_used": False, "negative_replay_task_cap_per_run": MAX_REPLAYS,
                             "replay_time_budget_seconds": 120, "api_time_budget_seconds": 60,
                             "identity_claims": "Leaderboard credit belongs to the first accepted GitHub issue creator; display names and payload handles remain self-declared."}}
    phase("writing cluster.json")
    atomic_json(data / "cluster.json", cluster)
    phase("cluster.json written")
    return cluster


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=ROOT / "data")
    parser.add_argument("--checkpoint", action="store_true",
                        help="stop after calibration: persist the resumable checkpoint and strategy, defer the rest")
    parser.add_argument("--publish-checkpoint", action="store_true",
                        help="commit the checkpoint to the data branch as soon as it is written, then keep going in this same process")
    arguments = parser.parse_args()
    hook = None
    if arguments.publish_checkpoint:
        import subprocess
        def hook():
            subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "branch_state.py"),
                            "publish-checkpoint", "--push"], check=True)
    aggregate(arguments.data, checkpoint_only=arguments.checkpoint, on_checkpoint=hook)
