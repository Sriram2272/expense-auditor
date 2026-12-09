from .conftest import login, stages, submit


def test_single_model_mode_uses_only_the_chosen_model_and_never_auto_approves(client):
    h = login(client, "vikram")
    claim = submit(client, h, "Team lunch on 10 Nov 2026 at Saravana Bhavan, receipt SB-3101, 900",
                   mode="single", model="mock-strong")
    assert claim["ai_mode"] == "single:mock-strong"
    assert {c["provider"] for c in claim["llm_calls"]} == {"mock-strong"}
    assert all(c["task"] == "extract" for c in claim["llm_calls"])
    assert "single-model" in stages(claim)["verify"]["detail"]
    assert claim["status"] == "pending_approval"   # nothing cross-checked it, so a human decides


def test_multi_model_mode_is_the_default(client):
    h = login(client, "vikram")
    claim = submit(client, h, "Team lunch on 11 Nov 2026 at Saravana Bhavan, receipt SB-3102, 800")
    assert claim["ai_mode"] == "multi"
    assert {c["task"] for c in claim["llm_calls"]} >= {"extract", "verify"}


def test_single_model_mode_refuses_an_unknown_model(client):
    h = login(client, "vikram")
    r = client.post("/api/claims", json={"text": "lunch 500", "mode": "single", "model": "gpt-9"}, headers=h)
    assert r.status_code == 422
