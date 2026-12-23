"""Bounded avatar decoding and actual-content validation (issue #39)."""
from io import BytesIO

from PIL import Image
import pytest

from test_app import _csrf, _mk_app, _signup


def image_bytes(fmt="PNG", size=(2, 2)):
    output = BytesIO()
    Image.new("RGB", size, "blue").save(output, format=fmt)
    return output.getvalue()


def upload(client, blob, mime="image/png"):
    return client.post("/profile", data={
        "csrf_token": _csrf(client), "action": "avatar",
        "photo": (BytesIO(blob), "avatar.bin", mime)},
        content_type="multipart/form-data")


@pytest.mark.parametrize("blob,mime", [
    (b"<svg><script>alert(1)</script></svg>", "image/png"),
    (b"not an image", "image/jpeg"),
    (image_bytes("PNG"), "image/jpeg"),
    (image_bytes("PNG")[:40], "image/png"),
    (image_bytes("PNG", (4097, 1)), "image/png"),
])
def test_spoofed_corrupt_or_excessive_dimensions_rejected(tmp_path, monkeypatch, blob, mime):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    response = upload(client, blob, mime)
    assert response.status_code == 200
    assert b"Use a valid PNG, JPEG, WebP, or GIF" in response.data
    assert client.get("/profile/avatar").status_code == 404


@pytest.mark.parametrize("fmt,mime", [
    ("PNG", "image/png"), ("JPEG", "image/jpeg"),
    ("WEBP", "image/webp"), ("GIF", "image/gif"),
])
def test_supported_images_round_trip_with_private_protections(tmp_path, monkeypatch, fmt, mime):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    blob = image_bytes(fmt)
    assert upload(client, blob, mime).status_code == 200
    response = client.get("/profile/avatar")
    assert response.status_code == 200
    assert response.data == blob
    assert response.mimetype == mime
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "private" in response.headers["Cache-Control"]
    assert "no-store" in response.headers["Cache-Control"]
    assert client.post("/profile", data={
        "csrf_token": _csrf(client), "action": "avatar", "remove": "1"}).status_code == 302
    assert client.get("/profile/avatar").status_code == 404


def test_upload_reads_at_most_limit_plus_one(tmp_path, monkeypatch):
    from werkzeug.datastructures import FileStorage
    import app

    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    from werkzeug.test import EnvironBuilder
    builder = EnvironBuilder(path="/profile", method="POST", data={
        "csrf_token": _csrf(client), "action": "avatar",
        "photo": (BytesIO(b"x" * (app.MAX_AVATAR_BYTES + 100)),
                  "avatar.png", "image/png")})
    environ = builder.get_environ()
    reads = []

    def bounded_read(self, size=-1):
        reads.append(size)
        assert size == app.MAX_AVATAR_BYTES + 1, "avatar read must be bounded"
        return self.stream.read(size)

    monkeypatch.setattr(FileStorage, "read", bounded_read, raising=False)
    try:
        response = client.open(environ)
    finally:
        builder.close()
    assert response.status_code == 200
    assert b"Photo is too large" in response.data
    assert reads == [app.MAX_AVATAR_BYTES + 1]
    assert client.get("/profile/avatar").status_code == 404


def test_oversized_request_rejected_before_multipart_read(tmp_path, monkeypatch):
    import app
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    response = upload(client, b"x" * (3 * 1024 * 1024 + 1))
    assert response.status_code == 413
    assert client.get("/profile/avatar").status_code == 404


def test_bad_replacement_preserves_prior_avatar(tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    original = image_bytes()
    upload(client, original)
    response = upload(client, b"spoofed replacement")
    assert b"Use a valid PNG" in response.data
    assert client.get("/profile/avatar").data == original


def test_animation_keeps_valid_frames_and_rejects_frame_budget():
    import avatar_uploads
    frames = [Image.new("RGB", (2, 2), (i, 0, 0)) for i in range(101)]
    output = BytesIO()
    frames[0].save(output, format="GIF", save_all=True, append_images=frames[1:2])
    assert avatar_uploads.validated_mime(output.getvalue(), "image/gif") == "image/gif"
    output = BytesIO()
    frames[0].save(output, format="GIF", save_all=True, append_images=frames[1:])
    with pytest.raises(ValueError, match="Too many frames"):
        avatar_uploads.validated_mime(output.getvalue(), "image/gif")
