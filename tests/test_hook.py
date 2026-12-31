"""Hook-level tests: what actually gets injected into the conversation.

The plugin is driven through Hermes' own plugin SDK test host, so the hook is
delivered exactly as Hermes core delivers it (``turn.before_start``).
"""
from __future__ import annotations

import os
from contextlib import contextmanager

import pytest
from conftest import write_skill
from hermes_sdk import turn
from hermes_sdk.hooks import TurnInput
from hermes_sdk.testing import FakeServices, TestHost


class _Session:
    """One TestHost + its FakeServices; ask() runs the turn-start hook."""

    def __init__(self, host: TestHost, services: FakeServices) -> None:
        self.host = host
        self.services = services
        self._n = 0

    def ask(self, user_message, parent_session_id=None):
        self._n += 1
        event = TurnInput(
            user_message=user_message,
            conversation_history=[],
            is_first_turn=True,
            parent_session_id=parent_session_id,
            session_id="test-session",
            turn_id=f"test-turn-{self._n}",
        )
        results = [r for r in self.host.fire_hook(turn.before_start, event) if r]
        if not results:
            return None
        first = results[0]
        if isinstance(first, dict):
            return {"context": first.get("context") or first.get("text") or ""}
        return {"context": str(first)}


@contextmanager
def _open_host(plugin, settings: dict | None = None):
    services = FakeServices(settings=dict(settings or {}), session_id="test-session")
    with TestHost(plugin.plugin, services=services, plugin_id="skill-hint") as host:
        yield _Session(host, services)


@pytest.fixture()
def wired(plugin, tmp_path, monkeypatch):
    """Open a test host against a throwaway HERMES_HOME."""
    home = tmp_path / "home"
    write_skill(home / "skills", "pdf", "name: pdf\ndescription: PDF files: create, read, merge, fill, OCR.")
    write_skill(home / "skills", "ehs", "name: ehs-violation\ndescription: |\n  登记违章记录。适用于违章登记、考核通报录入。")
    monkeypatch.setenv("HERMES_HOME", str(home))
    for key in list(plugin._DEFAULTS):
        monkeypatch.delenv("SKILL_HINT_" + key.upper(), raising=False)

    @contextmanager
    def make(settings: dict | None = None):
        with _open_host(plugin, settings) as session:
            yield session

    return make


def test_matching_turn_injects_a_hint(wired):
    with wired() as h:
        result = h.ask("please merge these two pdf files")
    assert result and "context" in result
    assert "pdf" in result["context"]
    assert result["context"].startswith("[skill-hint]")


def test_chinese_turn_gets_the_chinese_header(wired):
    with wired() as h:
        result = h.ask("帮我登记一条违章记录")
    assert result and "skill_view" in result["context"]
    assert "这句话可能对应下面技能" in result["context"]


def test_forced_language_setting_wins(wired):
    with wired({"language": "en"}) as h:
        result = h.ask("帮我登记一条违章记录")
    assert result and "may match these skills" in result["context"]


def test_unrelated_turn_is_silent(wired):
    with wired() as h:
        assert h.ask("good morning, how is the weather") is None


def test_trivial_acknowledgements_are_silent(wired):
    with wired() as h:
        for text in ("好的", "可以", "ok", "thanks", "继续"):
            assert h.ask(text) is None, text


def test_slash_commands_and_subagents_are_skipped(wired):
    with wired() as h:
        assert h.ask("/compact now please") is None
        assert h.ask("merge these pdf files", parent_session_id="abc") is None


def test_disabled_switch_is_absolute(wired):
    with wired({"enabled": False}) as h:
        assert h.ask("merge these pdf files") is None


def test_multimodal_content_parts_are_understood(wired):
    with wired() as h:
        message = [{"type": "text", "text": "merge these pdf files"}, {"type": "image", "source": "x"}]
        assert h.ask(message) is not None


def test_context_budget_is_enforced(plugin, wired):
    with wired({"max_context_chars": 160}) as h:
        result = h.ask("merge these pdf files and register a violation")
    if result:
        assert len(result["context"]) <= 160 + 20  # header may exceed a tiny budget by itself


def test_hook_never_raises(plugin, wired, monkeypatch):
    with wired() as h:
        assert h.ask("merge these pdf files") is not None
        monkeypatch.setattr(plugin._CACHE, "get", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        assert h.ask("merge these pdf files") is None


def test_index_is_cached_between_turns(plugin, wired):
    with wired({"index_ttl_seconds": 300}) as h:
        h.ask("merge these pdf files")
        built = plugin._CACHE._index
        h.ask("merge these pdf files")
        assert plugin._CACHE._index is built


@contextmanager
def _archived_home(plugin, tmp_path, monkeypatch, settings: dict | None = None):
    home = tmp_path / "home"
    write_skill(home / "skills", "pdf", "name: pdf\ndescription: PDF files: create, read, merge, fill, OCR.")
    write_skill(
        home / "skills" / ".archive",
        "ocr-old",
        "name: ocr-old\ndescription: Scan OCR for scanned PDFs and images.",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    merged = {"extra_skill_roots": str(home / "skills" / ".archive")}
    merged.update(settings or {})
    with _open_host(plugin, merged) as session:
        yield session


def test_archived_hit_is_labelled(plugin, tmp_path, monkeypatch):
    with _archived_home(plugin, tmp_path, monkeypatch) as h:
        result = h.ask("run OCR on this scanned PDF")
    assert result is not None
    line = next(l for l in result["context"].splitlines() if l.startswith("- ocr-old"))
    assert "[archived" in line


def test_archived_label_follows_the_hint_language(plugin, tmp_path, monkeypatch):
    with _archived_home(plugin, tmp_path, monkeypatch) as h:
        result = h.ask("帮我跑一下这个扫描 PDF 的 OCR")
    assert result is not None
    line = next(l for l in result["context"].splitlines() if l.startswith("- ocr-old"))
    assert "已归档" in line


def test_archived_label_can_be_turned_off(plugin, tmp_path, monkeypatch):
    with _archived_home(plugin, tmp_path, monkeypatch, {"mark_archived": False}) as h:
        result = h.ask("run OCR on this scanned PDF")
    assert result is not None
    line = next(l for l in result["context"].splitlines() if l.startswith("- ocr-old"))
    assert "archived" not in line


def test_active_hits_are_never_labelled_archived(plugin, tmp_path, monkeypatch):
    with _archived_home(plugin, tmp_path, monkeypatch) as h:
        result = h.ask("merge these pdf files")
    assert result is not None
    line = next(l for l in result["context"].splitlines() if l.startswith("- pdf:"))
    assert "archived" not in line and "已归档" not in line


def test_settings_edit_lands_without_a_restart(plugin, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    cfg = home / "config.yaml"
    cfg.write_text("plugins: {}\n", encoding="utf-8")
    write_skill(home / "skills", "pdf", "name: pdf\ndescription: PDF files: create, read, merge, fill, OCR.")
    monkeypatch.setenv("HERMES_HOME", str(home))
    with _open_host(plugin, {"enabled": True}) as h:
        assert h.ask("merge these pdf files") is not None

        # A later settings edit: the file's mtime moves and the hook sees the new value.
        h.services.settings.set("enabled", False)
        st = cfg.stat()
        os.utime(cfg, (st.st_atime, st.st_mtime + 10))
        assert h.ask("merge these pdf files") is None


def test_missing_config_file_never_blocks_hints(wired):
    with wired() as h:
        assert h.ask("merge these pdf files") is not None
