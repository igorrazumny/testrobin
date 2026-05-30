"""REQ-521 — _classify_step_intent unit tests.

Pure-Python classifier — no I/O, no async, trivially unit-testable.
Verifies the hardenings (TYPE-verb early-reject,
relaxed click-verb anchor, expanded matrix vocab with ordinals +
option/choice/question, narrowed action targets).
"""

import pytest

from backend.agent_orchestrator import (
    _accept_confirm_verdict,
    _build_show_marker_msg,
    _classify_step_intent,
)


class TestBuildShowMarkerMsg:
    """REQ-518 (2026-05-29) — show_marker WS payload construction now
    passes roundIdx unconditionally for ALL intents.

    The original ACTION_CLICK-only conditional was an un-requested scope
    limit ("preserve REQ-421's red anchor on matrix") that caused the
    work-laptop step-15 production failure: matrix path stayed on v0
    (red ring) every round, and on a red-when-selected checkbox the
    marker became visually indistinguishable. Decision 2026-05-29:
    all paths rotate, all 5 variants. content.js still renders round 0
    as v0 to preserve REQ-518's 'round 0 byte-identical to pre-REQ-518'
    guarantee; the payload always carries roundIdx for telemetry parity.
    """

    def test_action_click_includes_round_idx(self):
        msg = _build_show_marker_msg(
            sub_step=1000, css_x=400, css_y=300,
            step_intent="ACTION_CLICK", round_idx=2,
        )
        assert msg["type"] == "show_marker"
        assert msg["step"] == 1000
        assert msg["x"] == 400
        assert msg["y"] == 300
        assert msg["roundIdx"] == 2

    def test_other_matrix_includes_round_idx(self):
        # REQ-518: was omits_round_idx; now includes so the
        # matrix path rotates through the 5-variant palette and
        # red-on-red collisions resolve on later rounds.
        msg = _build_show_marker_msg(
            sub_step=2000, css_x=500, css_y=600,
            step_intent="OTHER", round_idx=3,
        )
        assert msg["type"] == "show_marker"
        assert msg["step"] == 2000
        assert msg["x"] == 500
        assert msg["y"] == 600
        assert msg["roundIdx"] == 3

    def test_action_click_round_0_still_includes_round_idx(self):
        # Round 0 = v0 = red dashed ring (rendered by content.js). The
        # payload always carries roundIdx so the extension can log it
        # for telemetry and so later rounds receive 1, 2, 3, 4.
        msg = _build_show_marker_msg(
            sub_step=0, css_x=0, css_y=0,
            step_intent="ACTION_CLICK", round_idx=0,
        )
        assert msg["roundIdx"] == 0

    def test_other_matrix_round_0_also_includes_round_idx(self):
        # REQ-518: matrix path round 0 must also carry roundIdx.
        # content.js still renders v0 for round 0; the payload is for
        # telemetry parity across paths.
        msg = _build_show_marker_msg(
            sub_step=2000, css_x=500, css_y=600,
            step_intent="OTHER", round_idx=0,
        )
        assert msg["roundIdx"] == 0

    def test_other_matrix_round_4_includes_round_idx(self):
        # REQ-518: explicit coverage for round_idx=4 on matrix
        # path (the v4 variant — orange dashed ring). Verifies the
        # rotation actually reaches the end of the palette for
        # matrix steps.
        msg = _build_show_marker_msg(
            sub_step=2000, css_x=500, css_y=600,
            step_intent="OTHER", round_idx=4,
        )
        assert msg["roundIdx"] == 4

    def test_unknown_intent_also_includes_round_idx(self):
        # REQ-518: a future intent string we haven't taught the
        # helper STILL gets roundIdx (no allowlist). content.js's
        # missing/invalid roundIdx fallback to v0 is the safety net,
        # not a backend allowlist. This is the exact lesson from the
        # work-laptop step-15 production failure.
        msg = _build_show_marker_msg(
            sub_step=3000, css_x=100, css_y=200,
            step_intent="FUTURE_INTENT", round_idx=4,
        )
        assert msg["roundIdx"] == 4



class TestAcceptConfirmVerdict:
    """Verdict-acceptance gate for ACTION_CLICK vs OTHER.

    The full _confirm_click_position uses WebSocket I/O and asyncio that
    are too tangled to mock end-to-end. _accept_confirm_verdict was pulled
    out as a pure helper so the per-intent acceptance contract can be
    unit-tested in isolation. This protects against the exact silently-
    reject-every-confirm regression caught before push.
    """

    def test_action_click_accepts_regardless_of_row_col(self):
        # The ACTION_CLICK simple prompt doesn't ask for row/column. row_match
        # and col_match will be False because ai_row and ai_col come back
        # empty. The gate must accept anyway — the soft on:/target overlap
        # check is observability-only.
        assert _accept_confirm_verdict("ACTION_CLICK", False, False) is True
        assert _accept_confirm_verdict("ACTION_CLICK", True, False) is True
        assert _accept_confirm_verdict("ACTION_CLICK", False, True) is True
        assert _accept_confirm_verdict("ACTION_CLICK", True, True) is True

    def test_other_matrix_path_requires_both(self):
        # The REQ-421 row/column safety contract for matrix steps is
        # preserved: BOTH row_match AND col_match are required.
        assert _accept_confirm_verdict("OTHER", True, True) is True
        assert _accept_confirm_verdict("OTHER", True, False) is False
        assert _accept_confirm_verdict("OTHER", False, True) is False
        assert _accept_confirm_verdict("OTHER", False, False) is False

    def test_unknown_intent_defaults_to_strict(self):
        # Defensive: a future intent string we haven't taught the gate yet
        # should default to the strict matrix path (safest direction).
        assert _accept_confirm_verdict("FUTURE_INTENT", True, True) is True
        assert _accept_confirm_verdict("FUTURE_INTENT", False, False) is False

    def test_falsy_intent_treated_as_strict(self):
        assert _accept_confirm_verdict("", False, False) is False
        assert _accept_confirm_verdict(None, True, True) is True





class TestActionClickHits:
    """Action-click steps the demo blocked on — must route to the
    simple prompt so the 9-round exhaustion stops happening."""

    def test_click_next_button(self):
        assert _classify_step_intent(
            "Click the blue 'Next' button at the BOTTOM-LEFT of the form"
        ) == "ACTION_CLICK"

    def test_click_clear_form_link(self):
        assert _classify_step_intent("Click 'Clear form' link") == "ACTION_CLICK"

    def test_click_submit_button(self):
        assert _classify_step_intent(
            "Click the blue 'Submit' button to send the form"
        ) == "ACTION_CLICK"

    def test_click_sign_in(self):
        assert _classify_step_intent("Click Sign In") == "ACTION_CLICK"

    def test_press_sign_in(self):
        # Other action verbs (press/tap/select/hit/push/choose) all qualify.
        assert _classify_step_intent("Press Sign In") == "ACTION_CLICK"

    def test_click_ok_to_dismiss(self):
        assert _classify_step_intent(
            "Click the OK button to dismiss the dialog"
        ) == "ACTION_CLICK"

    def test_numbered_prefix(self):
        # Numbered step prefix "10. " or "10) " is tolerated.
        assert _classify_step_intent("10. Click 'Next'") == "ACTION_CLICK"

    def test_click_not_at_start_of_step(self):
        # The ^ anchor was removed so steps that lead
        # with "In the modal, click ..." classify correctly.  This is the
        # exact production failure shape from the demo's step 4.
        assert _classify_step_intent(
            "In the 'Clear form?' modal dialog, click the red 'Clear form' "
            "confirmation button"
        ) == "ACTION_CLICK"


class TestMatrixRoutesToOther:
    """Matrix steps MUST stay on the strict row/column prompt (REQ-421
    safety).  Routing one of these to ACTION_CLICK would re-introduce the
    2026-05-23 'Monthly when asked for Rarely' confirmation bug."""

    def test_row_keyword(self):
        assert _classify_step_intent(
            "Click the 'Rarely' checkbox in the DCA row of the familiarity matrix"
        ) == "OTHER"

    def test_scale_keyword(self):
        assert _classify_step_intent(
            "Click the '3' option on the 1-5 scale for 'X'"
        ) == "OTHER"

    def test_rating_stars(self):
        assert _classify_step_intent("Click the 2nd star (rating 2)") == "OTHER"

    def test_ordinal_third_option_in_explicit_row(self):
        # REQ-521 demo-fix: bare ordinals + 'option' + 'question'
        # removed from matrix vocab. Matrix steps MUST now name the
        # positional structure explicitly ("in the X row" / "in column N").
        # The previous over-broad routing falsely captured single CTAs
        # like "Click the first 'Next' button" → matrix-strict → exhaust.
        assert _classify_step_intent(
            "Click the third option in the question A row"
        ) == "OTHER"

    def test_explicit_column_matrix_step(self):
        assert _classify_step_intent(
            "Select the checkbox in the Monthly column for question 3"
        ) == "OTHER"

    def test_grid_keyword(self):
        # 'grid' is one of the four positional words (row|column|grid|matrix)
        # that remain as honest matrix triggers.
        assert _classify_step_intent(
            "Click the Rarely cell in the familiarity grid"
        ) == "OTHER"


class TestTypeVerbTrojans:
    """TYPE-verb early-reject prevents the relaxed
    click-verb regex from matching content INSIDE a typed string."""

    def test_type_then_click_phrase(self):
        # The 'click' inside the typed string MUST NOT route this to
        # ACTION_CLICK or the type-text step would silently misclick.
        assert _classify_step_intent(
            "Type 'click submit and go home'"
        ) == "OTHER"

    def test_type_click_here_please(self):
        assert _classify_step_intent('Type "Click here please"') == "OTHER"

    def test_pure_type_step(self):
        # No click verb at all — already OTHER for the not-found reason.
        assert _classify_step_intent("Type 'also not applicable'") == "OTHER"

    def test_enter_with_click_in_string(self):
        assert _classify_step_intent('Enter "click ok to continue"') == "OTHER"

    def test_input_with_click_in_string(self):
        assert _classify_step_intent('Input "clicked yesterday"') == "OTHER"


class TestNonClickSteps:
    """Steps that are clearly not clicks — wait, navigate, ambiguous."""

    def test_wait_for_load(self):
        assert _classify_step_intent("Wait for the form titled 'X' to load") == "OTHER"

    def test_navigate(self):
        assert _classify_step_intent(
            "Navigate to https://docs.google.com/forms/d/e/abc/viewform"
        ) == "OTHER"

    def test_submit_without_click_verb(self):
        # "Submit the form" lacks a click verb — 'submit' alone here is the
        # action target, not preceded by click/press/tap/etc.
        assert _classify_step_intent("Submit the form") == "OTHER"


class TestDefensiveInput:
    """Edge cases — empty, None, non-string."""

    def test_empty_string(self):
        assert _classify_step_intent("") == "OTHER"

    def test_whitespace_only(self):
        assert _classify_step_intent("   \n  ") == "OTHER"

    def test_none(self):
        assert _classify_step_intent(None) == "OTHER"

    def test_not_a_string(self):
        assert _classify_step_intent(42) == "OTHER"

    def test_only_click_word(self):
        # 'click' alone without an action target = OTHER (no target found).
        assert _classify_step_intent("Click") == "OTHER"


class TestNarrowedActionTargets:
    """'menu' and 'tab' removed from action targets
    because both can appear inside matrix UIs."""

    def test_menu_alone_no_longer_qualifies(self):
        # Previously 'menu' would route this to ACTION_CLICK; the fix
        # makes 'click the X menu' an OTHER unless other targets present.
        assert _classify_step_intent("Click the user menu") == "OTHER"

    def test_tab_alone_no_longer_qualifies(self):
        # Same for 'tab'.
        assert _classify_step_intent("Click the Profile tab") == "OTHER"

    def test_button_still_qualifies(self):
        # 'button' and 'link' remain as essential generic fallbacks.
        assert _classify_step_intent("Click the green button") == "ACTION_CLICK"

    def test_link_still_qualifies(self):
        assert _classify_step_intent("Click the help link") == "ACTION_CLICK"


class TestDemoFix:
    """REQ-521 production-failure regression guard.

    On 2026-05-29 the deployed v0.1.0.18 build exhausted 9 confirmation
    rounds on step 14 (no click_at, run finished). Root cause: bare
    `checkbox` + ordinals + `option`/`choice`/`question` in
    _MATRIX_VOCAB_RE routed a single CTA checkbox into the matrix-strict
    path. The strict prompt asks for row+column evidence; a standalone
    checkbox has no row or column → orchestrator rejects the confirm
    every round → 9 rounds exhaust → no click.

    These cases lock the new routing: single CTA goes ACTION_CLICK;
    matrix safety is preserved by explicit positional words only.
    """

    def test_bare_checkbox_is_action_click(self):
        # The exact failure shape from step 14 production run 2026-05-29.
        assert _classify_step_intent(
            "Click the 'I agree' checkbox"
        ) == "ACTION_CLICK"

    def test_consent_checkbox_with_button_target(self):
        # 'Accept' is also a target word — would have classified as
        # ACTION_CLICK if the bare 'checkbox' veto were lifted.
        assert _classify_step_intent(
            "Click the checkbox labeled Accept Terms"
        ) == "ACTION_CLICK"

    def test_bare_radio_button_is_action_click(self):
        # 'radio button' contains 'button' which IS an action target.
        # Previously matrix-veto'd via 'radio button' vocab; the fix
        # lets the action target win.
        assert _classify_step_intent(
            "Click the 'Other:' radio button"
        ) == "ACTION_CLICK"

    def test_choose_option_to_clear_the_form(self):
        # Hypothesized "Clear form" failure: natural-language phrasing
        # 'Choose the option to clear the form' previously got vetoed by
        # 'option' AND missed the original 'clear\s+form' regex because
        # of the inserted 'the'. The fix removes the veto AND
        # expands the target to 'clear(?:\s+the)?\s+form'.
        assert _classify_step_intent(
            "Choose the option to clear the form"
        ) == "ACTION_CLICK"

    # REQ-421 safety preservation — bake explicit row/column words into
    # the matrix steps. These cases verify the safety contract still
    # holds for HONEST matrix steps (the ones a user
    # actually writes).

    def test_explicit_row_still_routes_matrix(self):
        assert _classify_step_intent(
            "Click the 'Rarely' checkbox in the DCA row"
        ) == "OTHER"

    def test_explicit_column_still_routes_matrix(self):
        assert _classify_step_intent(
            "Select the first option in column 3"
        ) == "OTHER"

    # Regression coverage: lock the NEW behavior
    # for bare ordinals + bare options. Previously these forced OTHER
    # via matrix vocab; now they route ACTION_CLICK and rely on the
    # human-author convention "name the row/column when you mean matrix".

    def test_bare_ordinal_checkbox_is_action_click(self):
        # "Click the first checkbox" — no explicit row/column word, no
        # matrix structure. Earlier code would have routed to OTHER via
        # the ordinal "first" + bare "checkbox". Now it's a clean CTA.
        assert _classify_step_intent("Click the first checkbox") == "ACTION_CLICK"

    def test_bare_third_button_is_action_click(self):
        # "Click the third button" — explicit ordinal + action target.
        # Ordinals no longer matrix-veto; "button" is a target.
        assert _classify_step_intent("Click the third button") == "ACTION_CLICK"

    def test_third_option_routes_other_via_no_target(self):
        # "Click the third option" still routes to OTHER, but
        # NOT because matrix vocab claims it (it doesn't anymore — `option`
        # was removed). It routes OTHER via the no-target fallback because
        # 'option' isn't in action targets either. Locking this so a future
        # agent doesn't accidentally re-introduce 'option' as either a
        # target or matrix vocab and break the no-target safety net.
        assert _classify_step_intent("Click the third option") == "OTHER"

    def test_third_checkbox_is_the_real_known_regression(self):
        # THIS is the actual regression case worth knowing about:
        # 'checkbox' IS in action targets (added so bare consent
        # checkboxes route ACTION_CLICK). Combined with 'third' no longer
        # forcing OTHER via matrix vocab, this means a user who writes a
        # positional matrix step ('Click the third checkbox') bypasses
        # REQ-421 row/column protection.
        #
        # Per the decision of 2026-05-29 and the architecture notes, "Test Authoring
        # Principle": this is acceptable because positional matrix steps
        # are anti-patterns. Real test authors write semantically
        # ("Click Rarely for the DCA question"), which contains neither
        # 'checkbox' nor any ordinal — and routes OTHER cleanly via
        # no-target. The regression only affects an anti-pattern grammar.
        # REQ-457 LLM classifier obsoletes the whole regex entirely.
        assert _classify_step_intent("Click the third checkbox") == "ACTION_CLICK"

    def test_semantic_matrix_step_routes_other_cleanly(self):
        # The honest matrix-step grammar per ARCHITECTURE.md: 'For
        # <question> the answer is <value>' OR 'Click <value> for
        # <question>'. Neither names a widget (checkbox/radio) nor a
        # position (third/fourth). The classifier routes OTHER via the
        # no-target fallback — which is exactly the right answer for
        # matrix safety. The matrix-strict prompt then asks the AI for
        # row + column evidence, which it can produce by reading the
        # question + answer labels off the screenshot.
        assert _classify_step_intent(
            "Click Rarely for the DCA question"
        ) == "OTHER"
