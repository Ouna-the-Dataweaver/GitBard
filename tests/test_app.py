import logging

from fastapi.testclient import TestClient

import app


client = TestClient(app.app)


def test_health_includes_gitlab_user():
    response = client.get("/health")

    assert response.status_code == 200
    assert "gitlab_user" in response.json()


def test_webhook_ignores_retired_commands_and_mentions(monkeypatch):
    monkeypatch.setattr(app, "GITLAB_USER", "nid-bugbard")
    for note in ("/oc_review", "/oc_ask", "@nid-bugbard", "@ais-bugbard"):
        response = client.post("/webhook", json={
            "object_kind": "note", "user": {"username": "alice"},
            "project": {"id": 1},
            "object_attributes": {"note": note, "noteable_type": "MergeRequest", "noteable_iid": 42},
        })
        assert response.status_code == 200
        assert response.json() == {"status": "ignored"}


def test_webhook_ignores_self_authored_note(monkeypatch):
    payload = {
        "object_kind": "note",
        "user": {"username": "nid-bugbard"},
        "project": {"id": 1},
        "object_attributes": {
            "note": "@nid-bugbard checking loop prevention",
            "noteable_type": "Issue",
            "noteable_iid": 7,
        },
    }

    monkeypatch.setattr(app, "GITLAB_USER", "nid-bugbard")

    response = client.post("/webhook", json=payload)

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "reason": "self_note"}


def test_webhook_logs_received_note_without_trigger(monkeypatch, caplog):
    payload = {
        "object_kind": "note",
        "user": {"username": "alice"},
        "project": {"id": 1},
        "object_attributes": {
            "note": "plain note without command",
            "noteable_type": "MergeRequest",
            "noteable_iid": 42,
        },
    }

    monkeypatch.setattr(app, "GITLAB_USER", "nid-bugbard")

    with caplog.at_level(logging.INFO, logger=app.logger.name):
        response = client.post("/webhook", json=payload)

    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}
    assert "GitLab webhook received" in caplog.text
    assert "Ignoring webhook note: no supported trigger" in caplog.text
