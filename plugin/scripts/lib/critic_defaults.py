REVIEW_DEFAULTS = {
    "claude": {"enabled": False, "model": "haiku"},
    "failing_input": {"enabled": True},
    "test_adequacy": {"enabled": True},
}

FIXED = {
    "min_tests": 1,
    "repeat_limit": 3,
    "repeat_edit_file_limit": 6,
    "stop_block_cap": 3,
    "stop_reverify_when_active": False,
    "protected_roots": ["~", "/", "/mnt/c"],
    "baseline_path": "",
    "review": {
        "failing_input": {"model": "sonnet"},
        "test_adequacy": {"model": "haiku"},
    },
}
