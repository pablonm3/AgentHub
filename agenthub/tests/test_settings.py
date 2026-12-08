"""Settings: the default model and the memory flush's switch and model, through GET and PATCH /api/settings."""


def test_a_new_database_has_the_flush_on_and_on_opus(app):
    # Constraint: AC4 — on a new database the switch is on and the flush model is `opus`, in GET /api/settings and in
    #             the bootstrap.
    # Input: a fresh app.
    # Expected output: memory_flush true and memory_flush_model "opus" in both answers, beside default_model.
    settings = app.get("/api/settings")
    assert settings["memory_flush"] is True and settings["memory_flush_model"] == "opus"
    assert settings["default_model"] == "opus"
    boot = app.get("/api/bootstrap")
    assert (boot["memory_flush"], boot["memory_flush_model"]) == (True, "opus")


def test_each_setting_changes_alone_and_survives_a_restart(app):
    # Constraint: AC5 — the switch and the flush model keep a new value after a restart, and changing one setting
    #             leaves the others as they were.
    # Input: PATCH the flush model to haiku, then the default model to sonnet, then the switch off; restart.
    # Expected output: each answer holds every setting with only the patched one changed; after the restart the
    #                  three values are haiku, sonnet and off.
    after = app.patch("/api/settings", {"memory_flush_model": "haiku"})
    assert (after["default_model"], after["memory_flush"], after["memory_flush_model"]) == ("opus", True, "haiku")
    after = app.patch("/api/settings", {"default_model": "sonnet"})
    assert (after["default_model"], after["memory_flush"], after["memory_flush_model"]) == ("sonnet", True, "haiku")
    after = app.patch("/api/settings", {"memory_flush": False})
    assert (after["default_model"], after["memory_flush"], after["memory_flush_model"]) == ("sonnet", False, "haiku")
    again = app.rebuild()
    try:
        settings = again.get("/api/settings")
        assert (settings["default_model"], settings["memory_flush"], settings["memory_flush_model"]) == ("sonnet", False, "haiku")
    finally:
        again.hub.shutdown()


def test_a_refused_setting_changes_nothing(app):
    # Constraint: AC5 — a model the app does not offer, a switch that is not a boolean, a body without any setting
    #             (the usage figures cannot be set) are refused with a 422 and change nothing.
    # Input: four refused PATCH bodies, one of them with a valid default model beside a bad flush model.
    # Expected output: 422 with the reason each time; the settings as they were.
    before = app.get("/api/settings")
    for body, says in [
        ({"memory_flush_model": "gpt"}, "unknown model"),
        ({"default_model": "sonnet", "memory_flush_model": "gpt"}, "unknown model"),
        ({"memory_flush": "yes"}, "true or false"),
        ({"memory_flush_usage": {"all_time": {"sessions": 9}}}, "send at least one of"),
    ]:
        assert says in app.patch("/api/settings", body, status=422)["message"]
    assert app.get("/api/settings") == before


def test_the_answer_of_a_change_holds_the_usage_figures(app):
    # Constraint: AC30 — the answer of PATCH /api/settings is what GET answers, the flush's usage figures included.
    # Input: PATCH the switch off.
    # Expected output: the answer has memory_flush_usage with zeros for both periods.
    zeros = {"sessions": 0, "tokens": 0, "facts_added": 0}
    after = app.patch("/api/settings", {"memory_flush": False})
    assert after["memory_flush_usage"] == {"last_7_days": zeros, "all_time": zeros}
    assert after == app.get("/api/settings")
