"""Tests for wendy.prompt."""
from __future__ import annotations

from unittest import mock

from wendy.prompt import (
    _get_base_system_prompt,
    _get_journal_section,
    build_system_prompt,
    get_beads_warning_for_nudge,
    get_journal_listing_for_nudge,
)


def test_get_base_system_prompt_missing_file():
    with mock.patch.dict("os.environ", {"SYSTEM_PROMPT_FILE": "/nonexistent/file.txt"}):
        result = _get_base_system_prompt("general")
        assert result == ""


def test_get_base_system_prompt_replaces_folder(tmp_path):
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Welcome to {folder} channel.")
    with mock.patch.dict("os.environ", {"SYSTEM_PROMPT_FILE": str(prompt_file)}):
        result = _get_base_system_prompt("coding")
        assert "Welcome to coding channel." in result


def test_get_base_system_prompt_chat_mode_filters(tmp_path):
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text(
        "Header\n"
        "<!-- FULL_ONLY_START -->\n"
        "This section should be removed\n"
        "<!-- FULL_ONLY_END -->\n"
        "This should remain\n"
        "<!-- FULL_ONLY_START -->\n"
        "This should also be removed\n"
        "<!-- FULL_ONLY_END -->\n"
    )
    with mock.patch.dict("os.environ", {"SYSTEM_PROMPT_FILE": str(prompt_file)}):
        result = _get_base_system_prompt("chat", mode="chat")
        assert "Header" in result
        assert "This section should be removed" not in result
        assert "This should remain" in result
        assert "This should also be removed" not in result


def test_get_journal_section(tmp_path):
    j_dir = tmp_path / "journal"
    j_dir.mkdir()

    with mock.patch("wendy.prompt.journal_dir", return_value=j_dir):
        result = _get_journal_section("general")

    # Static section always contains journal header and path
    assert "JOURNAL" in result
    assert str(j_dir) in result


def test_get_journal_listing_for_nudge(tmp_path):
    j_dir = tmp_path / "journal"
    j_dir.mkdir()

    (j_dir / "2026-01-01_test.md").write_text("entry 1")
    (j_dir / "2026-01-02_test2.md").write_text("entry 2")

    with mock.patch("wendy.prompt.journal_dir", return_value=j_dir):
        result = get_journal_listing_for_nudge("general")

    assert "2026-01-01_test.md" in result
    assert "2026-01-02_test2.md" in result
    assert "2 files" in result


def test_get_journal_listing_for_nudge_empty(tmp_path):
    j_dir = tmp_path / "journal"
    j_dir.mkdir()

    with mock.patch("wendy.prompt.journal_dir", return_value=j_dir):
        result = get_journal_listing_for_nudge("general")

    assert result == ""


def test_get_beads_warning_for_nudge_silent_when_idle():
    store = mock.Mock()
    store.pending_summary.return_value = []
    store.models.return_value = {"models": [{"name": "fable", "remaining": 3, "limit": 3}],
                                 "resets_at": "2026-09-07T00:00:00-07:00"}
    with mock.patch("wendy.task_store.TaskStore", return_value=store):
        result = get_beads_warning_for_nudge("general")
    assert result == ""
    store.models.assert_not_called()


def test_get_beads_warning_for_nudge_with_active_tasks():
    store = mock.Mock()
    store.pending_summary.return_value = [
        {"bd_id": "task-1", "title": "Do something", "phase": "running"},
        {"bd_id": "task-3", "title": "Another task", "phase": "quota_wait"},
    ]
    store.models.return_value = {"models": [{"name": "fable", "remaining": 0, "limit": 3}],
                                 "resets_at": "2026-09-07T00:00:00-07:00"}
    with mock.patch("wendy.task_store.TaskStore", return_value=store):
        result = get_beads_warning_for_nudge("general")
    assert "task-1 running" in result
    assert "task-3 quota_wait" in result
    assert "fable: 0/3 remaining" in result


def test_build_system_prompt_integration(tmp_path):
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Base prompt for {folder}.")
    j_dir = tmp_path / "journal"
    j_dir.mkdir()

    channel_config = {
        "name": "coding",
        "_folder": "coding",
        "mode": "full",
        "beads_enabled": False,
    }

    with mock.patch.dict("os.environ", {"SYSTEM_PROMPT_FILE": str(prompt_file)}):
        with mock.patch("wendy.prompt.journal_dir", return_value=j_dir):
            with mock.patch("wendy.prompt.load_fragments", return_value={
                "persons": "",  # persons now injected via synthetic messages
                "channel": "\n--- CHANNEL ---\nChannel info\n",
                "topics": "\n--- TOPICS ---\nTopic info\n",
                "anchors": "\n--- ANCHORS ---\nAnchor info\n",
            }):
                with mock.patch("wendy.prompt.get_recent_messages", return_value=[]):
                    result = build_system_prompt(123, channel_config)

    assert "Base prompt for coding." in result
    assert "Person info" not in result  # persons no longer in system prompt
    assert "Channel info" in result
    assert "Topic info" in result
    assert "Anchor info" in result
    assert "JOURNAL" in result


def test_delegation_guidance_is_scoped_to_task_enabled_channels(tmp_path, monkeypatch):
    monkeypatch.setenv("SYSTEM_PROMPT_FILE", str(tmp_path / "missing"))
    monkeypatch.setattr("wendy.prompt._load_fragment_context", lambda *args: {})
    monkeypatch.setattr("wendy.prompt.journal_dir", lambda _: tmp_path)
    for name, mode in (("chat", "chat"), ("coding", "full")):
        cfg = {"name": name, "_folder": name, "mode": mode, "beads_enabled": True}
        prompt = build_system_prompt(123, cfg)
        assert prompt.count("Delegate coding by default") == 1
        assert "tokens" in prompt and "cost of running this server" in prompt
        assert "quick lookups, simple scripts and immediate checks" in prompt
        assert "more than a few turns" in prompt and "across chat replies" in prompt
        assert "hand off your findings" in prompt
        assert "Only you publish sites and games on wendy.monster" in prompt
        assert "use wssh yourself" in prompt and "wssh put ALIAS LOCAL REMOTE" in prompt
        assert "wtask" not in build_system_prompt(123, dict(cfg, beads_enabled=False))


def test_build_system_prompt_thread(tmp_path):
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Base prompt for {folder}.")
    j_dir = tmp_path / "journal"
    j_dir.mkdir()

    channel_config = {
        "name": "thread",
        "_folder": "coding_t_999",
        "mode": "full",
        "beads_enabled": False,
        "_is_thread": True,
        "_parent_folder": "coding",
        "_thread_name": "my-thread",
        "_parent_channel_id": "456",
    }

    with mock.patch.dict("os.environ", {"SYSTEM_PROMPT_FILE": str(prompt_file)}):
        with mock.patch("wendy.prompt.journal_dir", return_value=j_dir):
            with mock.patch("wendy.prompt.load_fragments", return_value={
                "persons": "", "channel": "", "topics": "", "anchors": "",
            }):
                with mock.patch("wendy.prompt.get_recent_messages", return_value=[]):
                    result = build_system_prompt(123, channel_config)

    assert "THREAD CONTEXT" in result
    assert "my-thread" in result
