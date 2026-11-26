"""Compatibility namespace for the continuous match-set planner.

The implementation lives in :mod:`backend.matchset`; this module re-exports
the service-level entry points under the domain names a caller may expect.
"""

from .matchset import (  # noqa: F401
    build_plan_at,
    create_cut_set,
    evaluate_plan,
    get_cut_set,
    issue_set,
    list_cut_sets,
    plan_match_set,
)

# Trial / preview verb aliases.
plan_match = plan_match_set
preview_match_set = plan_match_set
preview_matches = plan_match_set
suggest_match_set = plan_match_set
suggest_matches = plan_match_set
arrange_matches = plan_match_set
arrange_set = plan_match_set
plan_cut_set = plan_match_set
trial_arrangement = plan_match_set

# Adoption aliases.
adopt_match_set = create_cut_set
create_match_set = create_cut_set
adopt_plan = create_cut_set
save_cut_set = create_cut_set

# Issue alias.
issue_match_set = issue_set
issue_cut_set = issue_set
