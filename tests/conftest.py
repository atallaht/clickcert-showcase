"""Shared pytest configuration: feature-area marker assignment.

Tests are grouped into focused suites via the markers registered in
pytest.ini (see the marker docs there for the contract each maps to).
The mapping lives here — module-level by default, per-test for the one
file whose tests genuinely straddle areas (test_app.py) — so test bodies
stay untouched and there is a single source of truth.

Tests use disposable databases; live integrations and dotenv loading are
disabled at collection time, before test modules import the application.
"""

import os
from pathlib import Path, PurePath
from tempfile import TemporaryDirectory

def pytest_configure(config):
    scratch = TemporaryDirectory(prefix="clickcert-tests-")
    config.add_cleanup(scratch.cleanup)
    for key in tuple(os.environ):
        if key.startswith(("LCSW", "STRIPE_", "RESEND_", "MAIL_")):
            del os.environ[key]
    os.environ["LCSW_SHOWCASE"] = "1"
    os.environ["LCSW_DB_PATH"] = str(Path(scratch.name) / "test.sqlite3")

# Module-level mapping: test file basename -> markers.
MODULE_MARKERS = {
    "test_source_reference.py": ["practice", "ui", "accounts"],
    "test_source_reference_browser.py": ["practice", "ui", "accounts", "mock_exams", "browser"],
    "test_about_modal.py": ["ui", "browser"],
    "test_admin_email_history.py": ["accounts", "ui"],
    "test_admin.py": ["accounts"],
    "test_account_hardening.py": ["accounts"],
    "test_avatar_security.py": ["accounts"],
    "test_avatar_browser.py": ["accounts", "browser"],
    "test_analytics_revamp.py": ["analytics"],
    "test_attempt_lifecycle.py": ["mock_exams"],
    "test_app.py": [],  # per-test mapping below
    "test_bank_releases.py": ["question_quality", "infra"],
    "test_choice_hover.py": ["ui", "practice", "mock_exams", "browser"],
    "test_contact_addresses.py": ["email", "ui"],
    "test_dashboard.py": ["analytics"],
    "test_email_change.py": ["accounts", "email"],
    "test_email_recipients.py": ["email"],
    "test_email_verification.py": ["accounts", "email"],
    "test_exam_integrity.py": ["mock_exams"],
    "test_favicon.py": ["ui", "infra"],
    "test_free_tier.py": ["practice", "payments", "accounts"],
    "test_free_tier_browser.py": ["browser", "practice", "payments", "accounts", "ui"],
    "test_landing_copy.py": ["ui"],
    "test_landing_demo.py": ["ui"],
    "test_landing_transitions.py": ["ui", "browser"],
    "test_mock_browser.py": ["mock_exams", "browser"],
    "test_mock_copy_previous.py": ["mock_exams", "browser"],
    "test_mock_leave.py": ["mock_exams", "browser"],
    "test_mock_review.py": ["mock_exams", "browser"],
    "test_mock_start.py": ["mock_exams"],
    "test_mock_start_browser.py": ["mock_exams", "browser"],
    "test_mock_unseen.py": ["mock_exams"],
    "test_password_reset.py": ["accounts", "email"],
    "test_payment_privacy.py": ["payments", "analytics"],
    "test_payment_safety.py": ["payments"],
    "test_payments.py": ["payments"],
    "test_practice_order.py": ["practice"],
    "test_product_wording.py": ["ui"],
    "test_profile_flow.py": ["accounts", "ui"],
    "test_promo_codes.py": ["payments", "accounts", "browser"],
    "test_question_quality.py": ["question_quality"],
    "test_recovery_throttle.py": ["accounts", "email"],
    "test_staging_email_gate.py": ["email", "accounts"],
    "test_staging_banner.py": ["infra"],
    "test_subscription.py": ["payments"],
    "test_shell_transitions.py": ["ui", "practice", "browser"],
    "test_verify_browser.py": ["accounts", "email", "payments", "ui", "browser"],
    "test_verify_purchase_gate.py": ["payments", "accounts"],
}

# Per-test mapping for test_app.py, whose tests span several areas.
# Falls back to "accounts" + "ui" (its unlisted tests are the auth/CSRF
# and shell-chrome surfaces, checked in the stable gate either way).
TEST_APP_MARKERS = {
    "test_register_page_renders_all_fields": ["accounts"],
    "test_login_page_renders": ["accounts"],
    "test_register_success_creates_and_signs_in": ["accounts"],
    "test_new_account_starts_without_an_active_subscription": ["accounts", "payments"],
    "test_register_rejects_missing_fields": ["accounts"],
    "test_register_rejects_invalid_email_format": ["accounts"],
    "test_register_duplicate_email_case_insensitive": ["accounts"],
    "test_register_password_policy": ["accounts"],
    "test_register_password_mismatch": ["accounts"],
    "test_password_stored_hashed_not_plaintext": ["accounts"],
    "test_register_normalizes_email_and_how_heard_optional": ["accounts"],
    "test_email_format_not_enforced_client_side_only": ["accounts"],
    "test_login_unknown_email_generic_error": ["accounts"],
    "test_login_wrong_password_generic_error": ["accounts"],
    "test_login_legacy_profile_without_password": ["accounts"],
    "test_login_success_and_logout": ["accounts"],
    "test_email_only_login_no_longer_creates_accounts": ["accounts"],
    "test_lockout_after_repeated_failures": ["accounts"],
    "test_csrf_missing_rejected": ["accounts"],
    "test_cookie_flags": ["accounts"],
    "test_logout_forms_carry_csrf": ["accounts"],
    "test_csrf_enforced_on_state_changing_routes": ["accounts"],
    "test_cannot_reach_study_pages_without_account": ["accounts"],
    "test_landing_public_root_routes": ["ui"],
    "test_cannot_view_other_accounts_results": ["accounts"],
    "test_practice_reveal_and_rationale_toggle": ["practice"],
    "test_practice_answer_payload_correct_and_wrong": ["practice"],
    "test_practice_skip_not_incorrect": ["practice"],
    "test_practice_no_immediate_repeat": ["practice"],
    "test_mock_selects_exact_quotas_unique": ["mock_exams"],
    "test_mock_hides_answers_until_submit": ["mock_exams"],
    "test_mock_timer_auto_submit_and_deadline_enforced": ["mock_exams"],
    "test_mock_abandoned_on_reload_or_navigation": ["mock_exams"],
    "test_tab_switch_does_not_abandon": ["mock_exams"],
    "test_early_submit_warns": ["mock_exams"],
    "test_mock_qnav_collapsed_by_default_with_toggle": ["mock_exams"],
    "test_mock_qnav_toggle_state_names": ["mock_exams"],
    "test_mock_radio_names_unique_per_question": ["mock_exams"],
    "test_history_opens_correct_saved_results": ["mock_exams"],
    "test_review_renders_choice_rows_with_result_state": ["mock_exams"],
    "test_review_unanswered_items_have_no_result_state": ["mock_exams"],
    "test_analytics_zero_attempts_and_unanswered": ["analytics"],
    "test_historical_replay_after_bank_update": ["mock_exams"],
    "test_non_pass_never_imported": ["question_quality"],
    "test_short_bank_disables_mock_with_shortfall": ["mock_exams"],
    "test_sidenav_shell_renders_with_header_and_state_class": ["ui"],
    "test_theme_aware_bulb_is_inline_svg": ["ui"],
}


def _markers_for(item) -> "list[str]":
    """Resolve a test's feature-area markers from the mappings above."""
    module = PurePath(str(item.path)).name
    module_markers = MODULE_MARKERS.get(module)
    if module == "test_app.py" or not module_markers:
        # Parametrized ids strip to their original (unparametrized) name.
        per_test = TEST_APP_MARKERS.get(item.originalname)
        if per_test:
            return list(per_test)
        # Unmapped test_app test: auth/CSRF + shell chrome surfaces.
        return ["accounts", "ui"] if module == "test_app.py" else []
    return list(module_markers)


def pytest_collection_modifyitems(config, items):
    """Apply feature-area markers from pytest.ini's registry."""
    for item in items:
        for marker in _markers_for(item):
            item.add_marker(marker)