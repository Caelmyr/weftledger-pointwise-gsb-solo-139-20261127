"""Compatibility import surface for the reference-card Shade groups workflow.

The implementation lives in :mod:`backend.shadeplan` (pure planning/admission
logic) and :mod:`backend.shade` (image/request adapters).  This module
re-exports the operations under the names callers/tests may look for.
"""
from .shade import (  # noqa: F401
    adopted_shade_measurement,
    candidate_from_request,
    group_shades,
    reference_group_shades,
    shade_check_review,
)
from .shadeplan import (  # noqa: F401
    MATCHED,
    PENDING,
    SEPARATE,
    check_candidate,
    freeze_adoption,
    groups_from_matrix,
    plan_from_request,
    plan_shade_batches,
    plan_shade_batches as plan_reference_groups,
    plan_shade_batches as plan_shade_groups,
    solve_partitions,
)

# Verb-name aliases used by some callers.
adopt_shade_plan = freeze_adoption
adopt_shade_groups = freeze_adoption
adopt_groups = freeze_adoption
adopt_plan = freeze_adoption
build_shade_plans = plan_shade_batches
batch_shades = plan_shade_batches
batch_shade_groups = plan_shade_batches
reference_batch = plan_shade_batches
plan_groups = plan_shade_batches
best_shade_partition = plan_shade_batches
classify_sample = check_candidate
admit_sample = check_candidate
check_incoming_sample = check_candidate
check_incoming_shade = check_candidate
check_next_sample = check_candidate
check_sample = check_candidate
match_sample = check_candidate
match_incoming = check_candidate
shade_admission = check_candidate
admission_check = check_candidate
evaluate_incoming = check_candidate

__all__ = [
    'plan_shade_batches', 'plan_reference_groups', 'plan_shade_groups',
    'plan_from_request', 'solve_partitions', 'freeze_adoption', 'adopt_shade_plan',
    'groups_from_matrix',
    'adopt_shade_groups', 'adopt_groups', 'adopt_plan',
    'check_candidate', 'classify_sample', 'admit_sample', 'check_sample',
    'check_incoming_sample', 'check_incoming_shade', 'check_next_sample',
    'shade_admission', 'admission_check', 'evaluate_incoming',
    'batch_shades', 'batch_shade_groups', 'reference_batch', 'plan_groups',
    'best_shade_partition', 'build_shade_plans',
    'group_shades', 'reference_group_shades',
    'shade_check_review', 'candidate_from_request', 'adopted_shade_measurement',
    'PENDING', 'MATCHED', 'SEPARATE',
]
