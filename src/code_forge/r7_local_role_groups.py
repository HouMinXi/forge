# SPDX-License-Identifier: Apache-2.0
"""No-credit local receiver exercise of ordinary role and grouped prompt assembly."""

from dataclasses import replace
from collections import Counter

from .diff import get_changed_files, split_diff_for_groups
from .factories import assemble_l1_role_prompts
from .llm_invoke import _invoke_openai_impl
from .r7_local_menu import _prepare, _sha, MenuError, nominate

_TOTAL_BODY_BYTES = 2 * 1024 * 1024
_MAX_POSTS = 24


def observe_roles(graph, review, scope, limit, backend, captured, receipt):
    # No model results are ever admitted to the ordinary review machine. A
    # native graph/group acquisition failure cannot be treated as a review.
    receipt["role_group_acquisition_accepted"] = False
    receipt["role_group_wire_complete"] = False
    if graph.status != "acquired_real_sem_frozen" or not graph.role_specs:
        raise MenuError("native role/group acquisition incomplete")
    specs = graph.role_specs
    inventories = [tuple(str(path) for path in spec["resolved"].source_files) for spec in specs]
    expected_diffs = split_diff_for_groups(review.diff, inventories)
    if Counter(path for paths in inventories for path in paths) != Counter(review.changed) or any(
        spec["resolved"].head_sha != review.head
        or spec["resolved"].base_sha != review.base
        or spec["resolved"].subject_tree != review.tree
        or spec["resolved"].git_diff != expected
        or set(get_changed_files(expected)) != set(paths)
        for spec, paths, expected in zip(specs, inventories, expected_diffs, strict=True)
    ):
        raise MenuError("native role/group frozen scope mismatch")
    receipt["role_group_acquisition_accepted"] = True
    receipt["role_group_mode"] = graph.provenance["role_group_acquisition"]
    receipt["role_requests"] = []
    staged = []
    total = 0
    namespaces = set()
    seen_keys = set()
    receipt["role_group_credit"] = False
    # Complete all group/role admission before any send. If even the base
    # prompt cannot fit, no earlier group receives a partial-run POST.
    for spec in graph.role_specs:
        resolved = spec["resolved"]
        paths = frozenset(str(path) for path in resolved.source_files)
        group = replace(review, diff=resolved.git_diff, changed=paths)
        selection = nominate(graph, group, scope)
        configs, prompts = assemble_l1_role_prompts(
            group.diff,
            post_image=spec["post_image"],
            conventions_digest=spec["conventions_digest"],
            split_context=spec["split_context"],
        )
        for (role, _), prompt in zip(configs, prompts, strict=True):
            prepared = _prepare(group, selection, limit, backend, role_prompt=prompt)
            ns = prepared.trace["manifest"]["namespace"]
            identity = (spec["name"], role)
            if ns in namespaces or identity in seen_keys:
                raise MenuError("ambiguous native role/group request identity")
            namespaces.add(ns)
            seen_keys.add(identity)
            total += len(prepared.payload)
            if total > _TOTAL_BODY_BYTES or len(staged) >= _MAX_POSTS:
                raise MenuError("aggregate native role/group probe limit")
            row = {
                "group": spec["name"],
                "role": role,
                "group_diff_sha256": _sha(group.diff.encode("utf-8")),
                "group_files": sorted(paths),
                "native_prompt_sha256": _sha(prompt.encode("utf-8")),
                "graph_relations": selection.relations,
                "omitted": selection.omitted,
                **prepared.trace,
                "wire_index": None,
            }
            staged.append((prepared, row))
            receipt["role_requests"].append(row)
    if not staged:
        raise MenuError("native role/group requests missing")
    receipt["aggregate_body_bytes"] = total
    for prepared, row in staged:
        index = len(captured)
        _invoke_openai_impl(prepared.prompt, backend, "synthetic-not-a-secret", 5)
        if captured[index:] != [prepared.payload]:
            raise MenuError("independent role/group receiver body mismatch")
        row["wire_index"] = index
    receipt["role_group_wire_complete"] = True
