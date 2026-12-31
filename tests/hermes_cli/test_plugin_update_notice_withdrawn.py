"""The auto-apply tick tells the user once that a plugin update needs review; the notice asks them to run
``hermes plugins update <name>``. Once that update lands — a later pass, the CLI, or Desktop — the kept
notice must go with it, or the next turn sends the user back to a command that does nothing."""

from __future__ import annotations

import json
import logging

import pytest


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    (home / "plugins").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


class _Row:
    def __init__(self, name, klass, update_available=True):
        self.name, self.klass, self.update_available = name, klass, update_available
        self.needs_fixing = self.reason = self.min_hermes = None
        self.current, self.latest = "a" * 40, "b" * 40

    def to_json(self):
        return {"name": self.name, "class": self.klass, "update_available": self.update_available}


def _install(home, *names, revision="a" * 40):
    """The install records the tick compared; the reporter re-reads them before queueing a review."""
    path = home / "plugins" / ".install-metadata.json"
    rows = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    rows.update({name: {"source": "https://example.invalid/repo", "revision": revision} for name in names})
    path.write_text(json.dumps(rows), encoding="utf-8")


def _queue_review(home, *names, latest="b" * 40):
    """The gateway's own notice path: an auto-apply pass that left each plugin for review."""
    from hermes_cli.plugins_cadence import _report_auto_apply

    _install(home, *names)
    outcomes = [{"name": name, "status": "needs_review", "detail": f"{name} adds tools",
                 "current": "a" * 40, "latest": latest} for name in names]
    _report_auto_apply(outcomes, logging.getLogger("test"), plugins_dir=home / "plugins")


def _claim(home):
    from hermes_cli.left_core_migration.notices import _claim_notices

    return _claim_notices(home)


def _review_lines(home, *names):
    return [n for n in _claim(home)
            if any(n.startswith(f"Plugin update for {name} needs your review;") for name in names)]


@pytest.mark.parametrize("moved", [True, False])
def test_update_one_withdraws_only_this_plugins_review_notice(home, monkeypatch, moved):
    """`hermes plugins update <name>` (and the gateway tick that shares update_one) clears the kept
    review it just walked — moved or already at the target — while another plugin's review stays kept."""
    from hermes_cli import plugins_cmd_update

    _queue_review(home, "wide", "wide-extra")
    target = home / "plugins" / "wide"
    target.mkdir()
    monkeypatch.setattr(plugins_cmd_update, "_update_one_locked", lambda *a, **kw: moved)

    assert plugins_cmd_update.update_one("wide", target, console=None) is moved

    kept = _claim(home)
    assert not [n for n in kept if n.startswith("Plugin update for wide ")]
    assert [n for n in kept if n.startswith("Plugin update for wide-extra ")]


def test_second_auto_update_pass_withdraws_the_notice_its_apply_made_stale(home, monkeypatch):
    """A later gateway pass applies the plugin the earlier pass left for review (or finds it already
    at the pin): the review notice is withdrawn, the pass's own update line is kept."""
    from hermes_cli import plugins_cadence, plugins_cmd_update

    _queue_review(home, "wide")
    target = home / "plugins" / "wide"
    target.mkdir()
    monkeypatch.setattr(plugins_cmd_update, "_update_one_locked", lambda *a, **kw: True)

    plugins_cadence.run_scheduled_check(
        run_checks_fn=lambda _dir: [_Row("wide", "catalog")], plugins_dir=home / "plugins",
        apply_updates_fn=lambda name: plugins_cmd_update.update_one(name, target, console=None),
        config_get=lambda _s, key: True if key == "auto_apply" else 24)

    kept = _claim(home)
    assert not [n for n in kept if n.startswith("Plugin update for wide ")]
    assert any("Plugins updated automatically" in n and "wide" in n for n in kept)


def test_desktop_update_withdraws_the_review_notice(home, monkeypatch):
    """Desktop's Update click goes through dashboard_update_user_plugin: a successful (or unchanged)
    update withdraws the same kept review."""
    from hermes_cli import plugins_cmd, plugins_cmd_update

    _queue_review(home, "wide")
    target = home / "plugins" / "wide"
    target.mkdir()
    monkeypatch.setattr(plugins_cmd, "_user_installed_plugin_dir", lambda _name: target)
    monkeypatch.setattr(plugins_cmd_update, "_dashboard_update_locked",
                        lambda *a, **kw: {"ok": True, "name": "wide", "unchanged": True})

    assert plugins_cmd_update.dashboard_update_user_plugin("wide")["ok"] is True
    assert not _review_lines(home, "wide")


def test_refused_update_keeps_the_review_notice(home, monkeypatch):
    """Nothing changed: the user still has to walk the review, so its notice stays."""
    from hermes_cli import plugins_cmd, plugins_cmd_update

    _queue_review(home, "wide")
    target = home / "plugins" / "wide"
    target.mkdir()
    monkeypatch.setattr(plugins_cmd, "_user_installed_plugin_dir", lambda _name: target)
    monkeypatch.setattr(plugins_cmd_update, "_dashboard_update_locked",
                        lambda *a, **kw: {"ok": False, "consent_required": True, "name": "wide",
                                          "error": "adds tools"})

    assert plugins_cmd_update.dashboard_update_user_plugin("wide")["consent_required"] is True
    assert _review_lines(home, "wide")


def test_a_review_notice_is_not_requeued_after_an_overlapping_update_of_that_plugin(home):
    """While the batch updated plugin b, another surface applied plugin a's review. Re-reading the installs
    before queueing keeps a's now-stale review notice out of the next turn."""
    from hermes_cli import plugins_cadence
    from hermes_cli.plugins_cmd_catalog import RepinConsentRequired

    _install(home, "a", "b")

    def apply(name):
        if name == "a":
            raise RepinConsentRequired(name, "b" * 40, {"tools": ["new_tool"]})
        _install(home, "a", revision="b" * 40)  # the overlapping update of a lands mid-batch
        return True

    plugins_cadence.run_scheduled_check(
        run_checks_fn=lambda _dir: [_Row("a", "catalog"), _Row("b", "git")], plugins_dir=home / "plugins",
        apply_updates_fn=apply, config_get=lambda _s, key: True if key == "auto_apply" else 24)

    kept = _claim(home)
    assert not [n for n in kept if n.startswith("Plugin update for a ")]
    assert any("Plugins updated automatically" in n and "b" in n for n in kept)


def test_invalid_utf8_notice_file_is_left_untouched(home):
    """A corrupt notices file must not crash the post-update path (or break clear_update_notices)."""
    from hermes_cli import plugins_cadence
    from hermes_cli.left_core_migration.notices import _notice_file

    path = _notice_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = b'"\xff\xfe not utf-8"\n'
    path.write_bytes(raw)

    plugins_cadence.clear_update_notices("wide")  # never raises
    assert path.read_bytes() == raw


def test_a_catch_all_predicate_leaves_non_string_json_lines_untouched(home):
    """Only JSON strings are notices: an object, number or list line is not coerced and not withdrawn."""
    from hermes_cli.left_core_migration.notices import _notice_file, withdraw_kept_notices

    path = _notice_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    foreign = ['{"name": "wide"}', "42", '["wide"]']
    notice = ('"Plugin update for wide needs your review; nothing was changed. '
              'Run `hermes plugins update wide` in a terminal. (adds tools)"')
    path.write_text("\n".join([*foreign, notice]) + "\n", encoding="utf-8")

    assert withdraw_kept_notices(lambda _message: True, home=home) == 1
    assert path.read_text(encoding="utf-8").splitlines() == foreign


def test_removing_a_plugin_withdraws_its_review_notice(home):
    """Uninstall: the review's `hermes plugins update <name>` would fail, so the notice goes."""
    from hermes_cli import plugins_cmd

    target = home / "plugins" / "wide"
    target.mkdir()
    (target / "plugin.yaml").write_text("name: wide\nversion: '1.0'\n", encoding="utf-8")
    (target / "__init__.py").write_text("def register(ctx):\n    pass\n", encoding="utf-8")
    _queue_review(home, "wide", "other")

    assert plugins_cmd.dashboard_remove_user_plugin("wide")["ok"] is True
    kept = _claim(home)
    assert not [n for n in kept if n.startswith("Plugin update for wide ")]
    assert [n for n in kept if n.startswith("Plugin update for other ")]


def test_forgetting_a_missing_plugin_withdraws_its_review_notice(home):
    """The tree is already gone and the record is forgotten: its review notice cannot be walked either."""
    from hermes_cli import plugins_cmd

    _install(home, "wide")
    (home / "config.yaml").write_text("plugins:\n  enabled: [wide]\n", encoding="utf-8")
    _queue_review(home, "wide")

    assert plugins_cmd.dashboard_remove_user_plugin("wide")["ok"] is True
    assert not _review_lines(home, "wide")


def test_withdraw_removes_an_emptied_file_and_keeps_foreign_lines(home):
    """Only the selected notice goes: a file whose notices were all withdrawn is removed (the next
    turn has nothing to claim), and a line from outside Hermes stays byte for byte."""
    from hermes_cli import plugins_cadence
    from hermes_cli.left_core_migration.notices import _notice_file

    path = _notice_file(home)
    _queue_review(home, "wide")
    plugins_cadence.clear_update_notices("wide")
    assert not path.exists()

    _queue_review(home, "wide", latest="c" * 40)
    path.write_text(path.read_text(encoding="utf-8") + "not from hermes\n", encoding="utf-8")
    plugins_cadence.clear_update_notices("wide")
    assert path.read_text(encoding="utf-8") == "not from hermes\n"
    plugins_cadence.clear_update_notices("wide")  # nothing selected: no rewrite
    assert path.read_text(encoding="utf-8") == "not from hermes\n"

    path.unlink()
    plugins_cadence.clear_update_notices("wide")  # no file: no error, none created
    assert not path.exists()
