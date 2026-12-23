"""Real Chromium computed-state and interaction checks for the email
verification surfaces (issues #52/#53/#54) — light/dark, desktop/mobile,
keyboard/focus/tap, no overflow, no console errors. Synthetic identities
against the isolated loopback server; external requests are blocked and no
live mail/provider is ever touched."""
import os
import sys
import threading
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WEBAPP not in sys.path:
    sys.path.insert(0, WEBAPP)

os.environ["LCSW_SECRET_KEY"] = "evv-verify-browser-test-secret"

from test_app import _mk_app, _signup, _csrf  # noqa: E402
import db as db_mod  # noqa: E402
from test_email_verification import capture_sends, verify_token_from  # noqa: E402

CHROMIUM = "/opt/hermes/tools/chromium-1208/chrome-linux64/chrome"
THEME_WIDTHS = [("light", 390), ("dark", 390), ("light", 1280), ("dark", 1280)]


def _serve(client):
    server = make_server("127.0.0.1", 0, client.application, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_port}"


def _launch(pw):
    executable = (os.environ.get("CLICKCERT_TEST_CHROMIUM")
                  or (CHROMIUM if Path(CHROMIUM).exists()
                      else pw.chromium.executable_path))
    return pw.chromium.launch(headless=True, executable_path=executable,
                              args=["--no-sandbox"])


def _open_page(browser, base, client, errors):
    context = browser.new_context()
    context.add_cookies([{"name": "session",
                          "value": client.get_cookie("session").value,
                          "url": base}])
    page = context.new_page()
    page.route("**/*", lambda route: route.continue_()
               if route.request.url.startswith(base + "/")
               else route.fulfill(status=200, body=""))
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text)
            if m.type == "error" else None)
    return context, page


def _goto(page, base, theme, width, path):
    page.set_viewport_size({"width": width, "height": 900})
    page.add_init_script(f"localStorage.setItem('cc-theme', '{theme}')")
    page.goto(base + path)


def _no_overflow(page):
    return page.evaluate(
        "document.documentElement.scrollWidth - window.innerWidth")


def _db(tmp_path):
    return str(tmp_path / "app.sqlite3")


def _profile_id(tmp_path, email):
    conn = db_mod.connect(_db(tmp_path))
    pid = db_mod.profile_by_email(conn, email)["id"]
    conn.close()
    return pid


@pytest.fixture
def unverified_browser(tmp_path, monkeypatch):
    """A fresh (unverified) learner identity on a loopback server. Mail is
    captured (never delivered), so resent verification links can be used."""
    client, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(client, email="browser-unverified@example.com")
    server, thread, base = _serve(client)
    try:
        with sync_playwright() as pw:
            browser = _launch(pw)
            try:
                errors = []
                context, page = _open_page(browser, base, client, errors)
                yield page, base, client, errors, tmp_path, sent
                context.close()
            finally:
                browser.close()
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.fixture
def history_browser(tmp_path, monkeypatch):
    """An admin identity whose account completed a real verified email
    change (history exists) on the same isolated server."""
    client, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(client, email="hist-admin@example.com")
    from test_email_change import _request_change
    _request_change(client, "hist-moved@example.com")
    assert client.get(
        f"/verify-email/{verify_token_from(sent, -2)}").status_code == 200
    conn = db_mod.connect(_db(tmp_path))
    pid = db_mod.profile_by_email(conn, "hist-moved@example.com")["id"]
    db_mod.set_user_role(conn, pid, "admin")
    conn.close()
    server, thread, base = _serve(client)
    try:
        with sync_playwright() as pw:
            browser = _launch(pw)
            try:
                errors = []
                context, page = _open_page(browser, base, client, errors)
                yield page, base, client, errors
                context.close()
            finally:
                browser.close()
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.mark.parametrize("theme,width", [
    (theme, width) for theme in ("light", "dark")
    for width in (320, 390, 768, 1280)
])
def test_profile_shows_unverified_and_resend(unverified_browser, theme,
                                             width):
    """#52: unverified badge + resend control, themed, no overflow,
    keyboard-reachable. The tag/resend now live by the Personal information
    email field (owner request) — real containment geometry, not just
    presence: the pill sits next to the label, resend is inline with the
    input on desktop and stacks on phones, and the identity header carries
    ONLY name + email (no tag, no resend there)."""
    page, base, _client, errors, tmp, _sent = unverified_browser
    _goto(page, base, theme, width, "/profile")
    pill = page.get_by_test_id("email-unverified")
    expect(pill).to_be_visible()
    expect(pill).to_have_text("Unverified")
    bg = pill.evaluate("e => getComputedStyle(e).backgroundColor")
    fg = pill.evaluate("e => getComputedStyle(e).color")
    assert bg not in ("rgba(0, 0, 0, 0)", "transparent")
    assert fg and "rgba(0, 0, 0, 0)" not in fg
    resend = page.locator("#resend-verification-btn")
    expect(resend).to_be_visible()
    assert resend.evaluate("e => getComputedStyle(e).borderRadius") != "0px"
    # Sample synchronously before focus can scroll the page.
    boxes = page.evaluate("""() => {
      const box = selector => {
        const r = document.querySelector(selector).getBoundingClientRect();
        return {x:r.x, y:r.y, width:r.width, height:r.height};
      };
      return {input:box('#email'), field:box('#email-field'),
        pill:box('[data-testid="email-unverified"]'),
        label:box('label[for="email"]'), button:box('#resend-verification-btn'),
        hint:box('#email-field > .hint')};
    }""")
    input_box, field_box = boxes["input"], boxes["field"]
    pill_box, btn_box = boxes["pill"], boxes["button"]
    label_box, hint_box = boxes["label"], boxes["hint"]
    assert input_box["y"] >= field_box["y"]
    assert input_box["x"] >= field_box["x"]
    assert (input_box["x"] + input_box["width"]
            <= field_box["x"] + field_box["width"] + 1)
    assert abs((pill_box["y"] + pill_box["height"] / 2)
               - (label_box["y"] + label_box["height"] / 2)) <= 2
    assert pill_box["x"] >= label_box["x"] + label_box["width"]
    assert pill_box["y"] + pill_box["height"] <= input_box["y"] + 1
    if width >= 768:
        assert abs(btn_box["y"] - input_box["y"]) <= 1
        assert abs(btn_box["height"] - input_box["height"]) <= 1
        assert btn_box["x"] >= input_box["x"] + input_box["width"] + 4
    else:
        assert btn_box["y"] >= input_box["y"] + input_box["height"]
    assert btn_box["height"] >= 44
    assert hint_box["y"] >= input_box["y"] + input_box["height"]
    assert (field_box["x"] <= pill_box["x"]
            and pill_box["x"] + pill_box["width"]
            <= field_box["x"] + field_box["width"] + 1)
    assert (field_box["y"] <= btn_box["y"]
            and btn_box["y"] + btn_box["height"]
            <= field_box["y"] + field_box["height"])
    # absent from the identity header card entirely
    assert page.locator(".profile-card .verify-pill").count() == 0
    assert page.locator(".profile-card #resend-verification-btn").count() == 0
    assert page.locator(".avatar-meta .verify-pill").count() == 0
    assert _no_overflow(page) <= 1, (theme, width)
    page.locator("#email-field").screenshot(
        path=str(tmp / f"email-field-{theme}-{width}.png"))
    resend.focus()
    assert resend.evaluate("e => getComputedStyle(e).outlineStyle") != "none"
    assert not errors, errors


@pytest.mark.parametrize("theme,width", THEME_WIDTHS)
def test_profile_verified_badge_state(unverified_browser, theme, width):
    """#52: a verified address shows the Verified badge with no resend, and
    the state is read fresh from the DB on every render (no session cache)."""
    page, base, client, errors, tmp, _sent, = unverified_browser
    pid = _profile_id(tmp, "browser-unverified@example.com")
    conn = db_mod.connect(_db(tmp))
    conn.execute("UPDATE profiles SET email_verified_at=1 WHERE id=?", (pid,))
    conn.commit()
    conn.close()
    _goto(page, base, theme, width, "/profile")
    expect(page.get_by_test_id("email-verified")).to_be_visible()
    assert page.locator("#resend-verification-btn").count() == 0
    page.reload()
    expect(page.get_by_test_id("email-verified")).to_be_visible()
    assert not errors, errors


@pytest.mark.parametrize("theme,width", THEME_WIDTHS)
def test_profile_pending_on_verified_still_offers_resend(
        unverified_browser, theme, width):
    """Review: a Verified current address with a staged replacement still
    offers the resend control exactly like an unverified address does."""
    page, base, client, errors, tmp, _sent, = unverified_browser
    pid = _profile_id(tmp, "browser-unverified@example.com")
    conn = db_mod.connect(_db(tmp))
    conn.execute("UPDATE profiles SET email_verified_at=1 WHERE id=?", (pid,))
    db_mod.set_pending_email(conn, pid, "staged@example.com")
    conn.commit()
    conn.close()
    _goto(page, base, theme, width, "/profile")
    expect(page.get_by_test_id("email-verified")).to_be_visible()
    resend = page.locator("#resend-verification-btn")
    expect(resend).to_be_visible()
    note = page.get_by_test_id("pending-email-note")
    expect(note).to_be_visible()
    expect(note).to_contain_text("staged@example.com")
    assert _no_overflow(page) <= 1, (theme, width)
    assert not errors, errors


@pytest.mark.parametrize("theme,width", THEME_WIDTHS)
def test_settings_purchase_block_ui(unverified_browser, theme, width):
    """#53: exact prominent note, disabled control, working Profile
    navigation in both themes and widths."""
    page, base, _client, errors, _tmp, _sent, = unverified_browser
    _goto(page, base, theme, width, "/options")
    page.get_by_role("tab", name="Subscription", exact=True).click()
    note = page.locator("#verify-before-purchase")
    expect(note).to_be_visible()
    expect(note.get_by_text(
        "Verify your email address before purchasing a subscription.")
    ).to_be_visible()
    button = page.locator("#checkout-btn")
    expect(button).to_be_disabled()
    assert button.is_visible()  # disabled, not hidden away
    link = page.locator("#goto-profile-btn")
    expect(link).to_be_visible()
    link.click()
    page.wait_for_url("**/profile")
    expect(page.get_by_test_id("email-unverified")).to_be_visible()
    assert _no_overflow(page) <= 1, (theme, width)
    assert not errors, errors


def test_profile_resend_notice_in_browser(unverified_browser):
    """#52: resend posts with the real CSRF cookie and lands on a neutral
    sent-confirmation with no provider detail or token text."""
    page, base, _client, errors, _tmp, _sent, = unverified_browser
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(base + "/profile")
    page.locator("#resend-verification-btn").click()
    page.wait_for_url("**/profile/verify-notice")
    body = page.content()
    assert "Verification email sent" in body
    assert "provider" not in body.lower()
    assert "resend.com" not in body
    assert not errors, errors


def _db_row(tmp, email):
    conn = db_mod.connect(_db(tmp))
    row = db_mod.profile_by_email(conn, email)
    conn.close()
    return row


@pytest.mark.parametrize("theme,width", [("light", 390), ("dark", 1280)])
def test_resend_button_owns_a_separate_form_and_leaks_no_details(
        unverified_browser, theme, width):
    """Owner request: the resend control by the email field must be owned by
    its OWN form (never nested in the details form) so a resend posts only
    the resend endpoint's CSRF — never details (first/last/phone/email) or
    the current-password — and the stored pending/current target stays
    authoritative even when the unsaved form was edited client-side."""
    page, base, client, errors, tmp, sent, = unverified_browser
    pid = _profile_id(tmp, "browser-unverified@example.com")
    conn = db_mod.connect(_db(tmp))
    db_mod.set_pending_email(conn, pid, "pending-form@example.com")
    conn.commit()
    conn.close()
    _goto(page, base, theme, width, "/profile")
    btn = page.locator("#resend-verification-btn")
    expect(btn).to_be_visible()
    # native form ownership: the button belongs to the standalone resend form
    assert btn.evaluate("b => b.form && b.form.id") == "resend-verification-form"
    structure = page.evaluate(
        """() => {
          const details = document.getElementById("email").closest("form");
          const rf = document.getElementById("resend-verification-form");
          return {
            detailsFound: !!details,
            resendsOwnCsrf: !!rf.querySelector("input[name=csrf_token]"),
            nestedInDetails: details ? details.contains(rf) : null,
            buttonInsideResendForm: rf.contains(document
              .getElementById("resend-verification-btn")),
            hiddenFormDisplay: rf
              ? getComputedStyle(rf).display : null,
          };
        }""")
    assert structure == {
        "detailsFound": True,
        "resendsOwnCsrf": True,
        "nestedInDetails": False,
        "buttonInsideResendForm": False,
        "hiddenFormDisplay": "none",
    }, (structure, theme, width)
    # tamper with the unsaved details form, then really click Resend
    page.fill("#email", "unsaved@example.com")
    page.fill("#first_name", "Bobby")
    before = len(sent)
    posts = []
    page.route("**/profile/resend-verification",
               lambda route: (posts.append(route.request.post_data),
                              route.continue_()))
    btn.click()
    page.wait_for_url("**/profile/verify-notice")
    assert posts and posts[0] is not None
    assert "first_name" not in posts[0] and "email=" not in posts[0]
    assert "current_password" not in posts[0]
    # the send went to the STORED pending target, not the edited field
    assert len(sent) == before + 1
    assert sent[-1]["recipient"] == "pending-form@example.com"
    assert sent[-1]["message_type"] == "verification"
    # and no details-save happened: names/phone/pending untouched
    row = _db_row(tmp, "browser-unverified@example.com")
    assert row["first_name"] == "A" and row["pending_email"] == \
        "pending-form@example.com"
    assert row["email"] == "browser-unverified@example.com"
    assert _no_overflow(page) <= 1, (theme, width)
    assert not errors, errors


def test_resend_button_keyboard_submit_posts_resend_only(unverified_browser):
    """Real keyboard interaction: focusing the resend button and pressing
    Enter submits the resend endpoint alone (no details fields)."""
    page, base, client, errors, tmp, _sent, = unverified_browser
    _goto(page, base, "dark", 1280, "/profile")
    posts = []
    page.route("**/profile/resend-verification",
               lambda route: (posts.append(route.request.post_data),
                              route.continue_()))
    btn = page.locator("#resend-verification-btn")
    btn.focus()
    page.keyboard.press("Enter")
    page.wait_for_url("**/profile/verify-notice")
    assert posts and "first_name" not in posts[0] and "email=" not in posts[0]
    assert not errors, errors


def test_admin_history_popover_hover_focus_tap_escape(history_browser):
    """#54: the (i) card opens on hover, keyboard focus and tap; Escape +
    focus-out close it; aria-expanded truthfully tracks state; safe in both
    widths. Pointer hover is only one of the supported open paths."""
    page, base, _client, errors = history_browser
    for width in (1280, 390):
        page.set_viewport_size({"width": width, "height": 900})
        if width == 390:
            page.add_init_script("localStorage.setItem('cc-theme', 'dark')")
        page.goto(base + "/admin")
        btn = page.locator(".email-info-btn").first
        expect(btn).to_be_visible()
        card = page.locator(".email-info-card").first
        # tap/click reveal
        btn.click()
        expect(card).to_be_visible()
        assert btn.get_attribute("aria-expanded") == "true"
        text = card.inner_text()
        assert "hist-admin@example.com" in text  # previous address listed
        assert "<b>" not in text and "<script>" not in text  # escaped content
        # tap-toggle dismiss (touch users have no lingering hover)
        btn.click()
        assert btn.get_attribute("aria-expanded") == "false"
        page.mouse.move(6, 6)  # move the pointer away to clear CSS hover
        expect(card).to_be_hidden()
        # keyboard: focus + Enter opens; Escape closes
        btn.focus()
        page.keyboard.press("Enter")
        expect(card).to_be_visible()
        assert btn.get_attribute("aria-expanded") == "true"
        page.keyboard.press("Escape")
        page.mouse.move(6, 6)
        expect(card).to_be_hidden()
        assert btn.get_attribute("aria-expanded") == "false"
        # hover reveal (pointer-capable devices); aria tracks it truthfully
        btn.hover()
        expect(card).to_be_visible()
        assert btn.get_attribute("aria-expanded") == "true"
        page.mouse.move(6, 6)
        expect(card).to_be_hidden()
        assert btn.get_attribute("aria-expanded") == "false"
        assert _no_overflow(page) <= 1, width
    assert not errors, errors


def test_admin_history_control_absent_without_history(unverified_browser):
    """#54: learners never reach the admin surface, and an account with no
    completed change never renders the (i) control."""
    page, base, client, errors, _tmp, _sent, = unverified_browser
    # as a standard learner: /admin does not exist (404), history unexposed
    resp = page.request.get(base + "/admin", headers=_cookie_header(client))
    assert resp.status == 404
    body = resp.text()
    assert "email-info-btn" not in body and "Previous addresses" not in body
    assert not errors, errors


def _cookie_header(client):
    cookie = client.get_cookie("session")
    value = cookie.value
    if isinstance(value, bytes):
        value = value.decode()
    return {"Cookie": f"session={value}"}