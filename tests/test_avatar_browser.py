"""Real-browser avatar upload/render/remove using isolated synthetic data."""
import pytest
from playwright.sync_api import expect

from test_avatar_security import image_bytes
from test_verify_browser import unverified_browser  # noqa: F401


@pytest.mark.parametrize("fmt,mime", [
    ("PNG", "image/png"), ("JPEG", "image/jpeg"),
    ("WEBP", "image/webp"), ("GIF", "image/gif"),
])
def test_avatar_upload_renders_and_removes(unverified_browser, fmt, mime):
    page, base, client, errors, _tmp, _sent = unverified_browser
    page.goto(base + "/profile")
    page.locator("#photo-input").set_input_files({
        "name": "qa-avatar." + fmt.lower(), "mimeType": mime,
        "buffer": image_bytes(fmt)})
    expect(page.locator("#upload-btn")).to_be_enabled()
    with page.expect_response(lambda response:
                              response.url == base + "/profile/avatar") as image_response:
        page.locator("#upload-btn").click()
    avatar = page.locator(".avatar-frame .avatar-img")
    expect(avatar).to_be_visible()
    expect(avatar).to_have_js_property("naturalWidth", 2)
    expect(avatar).to_have_js_property("naturalHeight", 2)
    assert image_response.value.headers["content-type"].startswith(mime)
    assert image_response.value.headers["x-content-type-options"] == "nosniff"
    page.reload()
    expect(page.locator(".avatar-frame .avatar-img")).to_have_js_property("naturalWidth", 2)
    page.locator('.avatar-form button[name="remove"]').click()
    expect(page.locator(".avatar-frame .avatar-blank")).to_be_visible()
    assert client.get("/profile/avatar").status_code == 404
    assert not errors
