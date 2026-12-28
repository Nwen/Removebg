"""Tests de l'appli removebg : pages, validations et suppression de fond de bout en bout.

Le premier lancement télécharge le modèle par défaut (isnet-general-use), comme au
démarrage de l'appli.
"""

import io
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image, ImageDraw
from starlette.testclient import TestClient

from app import main
from app.main import app


@pytest.fixture(scope="session")
def client():
    # Le bloc « with » lance le lifespan (préchargement du modèle).
    with TestClient(app) as c:
        yield c


def _png(size=(96, 64)) -> bytes:
    img = Image.new("RGB", size, "white")
    ImageDraw.Draw(img).ellipse((24, 12, 72, 52), fill="red")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ── Pages ─────────────────────────────────────────────────────────────────────

def test_index_renders_template(client):
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    # Les variables du gabarit sont bien rendues.
    assert f'<meta name="max-upload-mb" content="{main.MAX_UPLOAD_MB}">' in r.text
    assert "image/png" in r.text
    assert "{{" not in r.text


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/static/app.js", "/static/styles.css"])
def test_static(client, path):
    assert client.get(path).status_code == 200


def test_openapi(client):
    assert client.get("/docs").status_code == 200
    assert "/api/remove" in client.get("/openapi.json").json()["paths"]


# ── Validations de /api/remove ────────────────────────────────────────────────

def test_remove_rejects_unknown_model(client):
    r = client.post(
        "/api/remove",
        files={"file": ("a.png", _png(), "image/png")},
        data={"model": "inexistant"},
    )
    assert r.status_code == 422


def test_remove_rejects_unsupported_type(client):
    r = client.post("/api/remove", files={"file": ("a.gif", b"GIF89a", "image/gif")})
    assert r.status_code == 415


def test_remove_rejects_too_large(client, monkeypatch):
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 10)
    r = client.post("/api/remove", files={"file": ("a.png", _png(), "image/png")})
    assert r.status_code == 413


def test_remove_rejects_invalid_image(client):
    r = client.post("/api/remove", files={"file": ("a.png", b"pas une image", "image/png")})
    assert r.status_code == 500
    assert "failed" in r.json()["detail"]


# ── Bout en bout ──────────────────────────────────────────────────────────────

def test_remove_background(client):
    r = client.post(
        "/api/remove",
        files={"file": ("a.png", _png(), "image/png")},
        data={"tolerance": "30"},
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/png"
    assert "X-Processing-Time" in r.headers
    out = Image.open(io.BytesIO(r.content))
    assert out.mode == "RGBA"
    assert out.size == (96, 64)
    # Le coin blanc (fond) doit être devenu transparent.
    assert out.getpixel((0, 0))[3] == 0


def test_site_answers_during_removal_one_image_at_a_time(client, monkeypatch):
    started, release = threading.Event(), threading.Event()
    running, peak = 0, 0

    def slow_remove(img, **_):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        started.set()
        release.wait(10)
        running -= 1
        return img.convert("RGBA")

    monkeypatch.setattr(main, "remove", slow_remove)
    with ThreadPoolExecutor(4) as pool:
        posts = [
            pool.submit(client.post, "/api/remove", files={"file": ("a.png", _png(), "image/png")})
            for _ in range(3)
        ]
        try:
            assert started.wait(5)
            assert pool.submit(client.get, "/health").result(timeout=5).status_code == 200
        finally:
            release.set()
        assert [p.result(timeout=10).status_code for p in posts] == [200, 200, 200]
    assert peak == 1


# ── Fonctions utilitaires ─────────────────────────────────────────────────────

def test_downscale(monkeypatch):
    monkeypatch.setattr(main, "MAX_DIMENSION", 50)
    assert main._downscale(Image.new("RGB", (200, 100))).size == (50, 25)
    assert main._downscale(Image.new("RGB", (40, 20))).size == (40, 20)


def test_apply_tolerance():
    alpha = Image.frombytes("L", (256, 1), bytes(range(256)))  # alpha de 0 à 255
    img = Image.new("RGBA", (256, 1), "black")
    img.putalpha(alpha)
    assert main._apply_tolerance(img, 0) is img
    hard = main._apply_tolerance(img, 100).getchannel("A")
    assert hard.getpixel((150, 0)) == 0
    assert hard.getpixel((255, 0)) == 255
