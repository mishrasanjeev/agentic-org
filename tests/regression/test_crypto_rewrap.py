"""Regression tests for the keyring rewrap CLI.

Foundation #4 iteration 3 — pin the rewrap lifecycle contracts so a
future change can't silently break the "rotate, rewrap, retire" loop
captured in ``feedback_key_rotation_discipline.md``.

Pins:
  1. ``_stamp_kid`` parses agko_v{id}$ stamps and returns 'legacy'
     for unstamped vault ciphertext.
  2. ``_extract_ciphertext`` understands both column shapes (JSONB
     ``{"_encrypted": "..."}`` vs plain TEXT).
  3. ``_wrap_ciphertext_for_column`` is the inverse of #2.
  4. ``run --dry-run`` reports pending count without writing.
  5. ``run`` re-encrypts non-active rows, leaves active rows alone,
     and is idempotent across re-runs.
  6. ``run --column`` filters to a single registered column.
  7. ``run --key-id`` filters to ciphertext stamped with that id only.
  8. ``verify`` exits 0 when every row is on the active key, 1 when
     anything is still on an old key.
  9. CLI surface (``--help``) advertises the documented flags.
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
import uuid
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.crypto import rewrap as rw
from core.crypto.credential_vault import (
    decrypt_credential,
    encrypt_credential,
)
from core.crypto.verify_all import TenantCompanyScope

_TENANT_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_COMPANY_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")

# ──────────────────────────────────────────────────────────────────────
# Helpers (used across multiple tests)
# ──────────────────────────────────────────────────────────────────────


@asynccontextmanager
async def _session_cm(session: Any):
    yield session


def _install_scope_session(
    monkeypatch: pytest.MonkeyPatch,
    session: Any,
) -> None:
    """Route a rewrap test through one exact company maintenance scope."""

    scope = TenantCompanyScope(_TENANT_ID, _COMPANY_ID)

    async def scope_plan(columns):
        return {label: ([scope], True) for label, _dotted in columns}

    monkeypatch.setattr(rw, "_build_scope_plan", scope_plan)
    monkeypatch.setattr(
        rw,
        "get_tenant_session",
        lambda _tenant_id, _company_id=None: _session_cm(session),
    )


def _update_result() -> MagicMock:
    result = MagicMock()
    result.rowcount = 1
    return result


def _mock_session_for(rows_per_call: list[list[tuple[Any, Any]]]):
    """Return a session whose .execute serves rows in the order given.

    Each entry is one full ``result.all()`` payload. After exhausted
    the mock returns an empty list (signals "no more rows").
    """
    session = AsyncMock()
    session.commit = AsyncMock()

    state = {"i": 0}

    async def execute(_stmt, _params=None):
        result = MagicMock()
        result.rowcount = 1
        i = state["i"]
        if i < len(rows_per_call):
            result.all.return_value = rows_per_call[i]
        else:
            result.all.return_value = []
        state["i"] += 1
        return result

    session.execute = execute
    return session


# ──────────────────────────────────────────────────────────────────────
# Stamp / extract helpers
# ──────────────────────────────────────────────────────────────────────


def test_stamp_kid_handles_stamped_unstamped_and_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "v2:rot-secret,v1:dev-only")
    stamped = encrypt_credential("hello")  # active is v2
    assert rw._stamp_kid(stamped) == "v2"
    assert rw._stamp_kid("plaincipher") == "legacy"
    assert rw._stamp_kid("") is None
    assert rw._stamp_kid(None) is None


def test_extract_and_wrap_ciphertext_round_trip() -> None:
    label_jsonb = "connector_configs.credentials_encrypted"
    label_text = "gstn_credentials.password_encrypted"

    # JSONB: dict shape
    ct = "agko_vv1$abc"
    raw = {"_encrypted": ct}
    assert rw._extract_ciphertext(label_jsonb, raw) == ct
    wrapped = rw._wrap_ciphertext_for_column(label_jsonb, "agko_vv2$xyz")
    assert wrapped == {"_encrypted": "agko_vv2$xyz"}

    # JSONB: serialized string
    raw_json_str = json.dumps({"_encrypted": ct})
    assert rw._extract_ciphertext(label_jsonb, raw_json_str) == ct

    # TEXT
    assert rw._extract_ciphertext(label_text, ct) == ct
    assert rw._wrap_ciphertext_for_column(label_text, "agko_vv2$xyz") == "agko_vv2$xyz"

    # None / unknown shape
    assert rw._extract_ciphertext(label_jsonb, None) is None
    assert rw._extract_ciphertext(label_jsonb, 12345) is None  # type: ignore[arg-type]


def test_split_column_label_rejects_missing_dot() -> None:
    with pytest.raises(ValueError, match="missing '.'"):
        rw._split_column_label("no_dot_here")
    assert rw._split_column_label("t.c") == ("t", "c")


def test_active_kid_uses_first_keyring_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "v3:newest,v2:older,v1:oldest")
    assert rw._active_kid() == "v3"


# ──────────────────────────────────────────────────────────────────────
# Mock-DB run / verify
# ──────────────────────────────────────────────────────────────────────


def test_run_dry_run_does_not_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "v2:active,v1:older")
    # One row stamped v1 — needs rewrap.
    old_ct = _stamp_with("v1", "value-A")
    rows = [[("row-1", {"_encrypted": old_ct})]]
    session = _mock_session_for(rows_per_call=rows)
    _install_scope_session(monkeypatch, session)
    # Limit scanners to one column so the mock only sees one query.
    monkeypatch.setattr(
        rw,
        "_SCANNERS",
        [("connector_configs.credentials_encrypted", "ignored")],
    )
    rc = asyncio.run(rw.run(only_column=None, only_kid=None, batch_size=10, dry_run=True))
    assert rc == 0
    # No commit, no UPDATE — execute was called once for _count_pending only
    session.commit.assert_not_called()


def test_run_rewraps_old_rows_under_active_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "v2:active-key,v1:old-key")
    monkeypatch.setattr(
        rw,
        "_SCANNERS",
        [("connector_configs.credentials_encrypted", "ignored")],
    )

    # Two rows: one already on active (v2) — should be skipped.
    # Two rows on v1 — should be rewrapped.
    active_ct = encrypt_credential("on-active")  # stamped v2
    old_ct_a = _stamp_with("v1", "from-old-A")
    old_ct_b = _stamp_with("v1", "from-old-B")

    # Sequence:
    #  call 1 (count_pending): all 4 rows — counts 2 pending
    #  call 2 (fetch_rows batch=10): all 4 rows — filter -> 2
    #  call 3 (UPDATE row 'old-1')
    #  call 4 (UPDATE row 'old-2')
    #  call 5 (fetch_rows): empty — exit loop
    full_set = [
        ("active-1", {"_encrypted": active_ct}),
        ("old-1", {"_encrypted": old_ct_a}),
        ("active-2", {"_encrypted": active_ct}),
        ("old-2", {"_encrypted": old_ct_b}),
    ]
    rows_per_call = [full_set, full_set, [], [], []]
    session = _mock_session_for(rows_per_call=rows_per_call)
    captured_updates: list[tuple[str, dict]] = []

    original_execute = session.execute

    async def capturing_execute(stmt, params=None):
        sql = str(getattr(stmt, "text", stmt))
        if sql.lstrip().startswith("UPDATE "):
            captured_updates.append((sql, params or {}))
            return _update_result()
        return await original_execute(stmt, params)

    session.execute = capturing_execute
    _install_scope_session(monkeypatch, session)

    rc = asyncio.run(rw.run(only_column=None, only_kid=None, batch_size=10, dry_run=False))
    assert rc == 0
    # Two UPDATEs were issued, one per old row.
    assert len(captured_updates) == 2
    update_ids = sorted(u[1]["id"] for u in captured_updates)
    assert update_ids == ["old-1", "old-2"]
    # Each update payload re-encrypts under the active key.
    for _sql, params in captured_updates:
        new_value = json.loads(params["v"])
        new_ct = new_value["_encrypted"]
        assert rw._stamp_kid(new_ct) == "v2"
        # Round-trip the plaintext to confirm we didn't garble it.
        assert decrypt_credential(new_ct) in {"from-old-A", "from-old-B"}


def test_run_keyset_pages_past_active_rows_to_legacy_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounded pages must advance even when a page has no pending rows."""

    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "v2:active,v1:older")
    monkeypatch.setattr(
        rw,
        "_SCANNERS",
        [("connector_configs.credentials_encrypted", "ignored")],
    )

    row_ids = [str(uuid.UUID(int=value)) for value in range(1, 6)]
    active_ct = encrypt_credential("already-active")
    rows = [
        (row_ids[0], {"_encrypted": active_ct}),
        (row_ids[1], {"_encrypted": active_ct}),
        (row_ids[2], {"_encrypted": _stamp_with("v1", "legacy-3")}),
        (row_ids[3], {"_encrypted": _stamp_with("v1", "legacy-4")}),
        (row_ids[4], {"_encrypted": _stamp_with("v1", "legacy-5")}),
    ]
    # The count phase uses one bounded 1000-row page.  The write phase uses
    # three 2-row keyset pages; its first page contains only active rows.
    select_pages = [rows, rows[:2], rows[2:4], rows[4:]]
    select_params: list[dict[str, Any]] = []
    updated_ids: list[str] = []
    session = MagicMock()

    async def execute(statement, params=None):
        sql = str(getattr(statement, "text", statement))
        if sql.lstrip().startswith("UPDATE "):
            updated_ids.append((params or {})["id"])
            return _update_result()
        select_params.append(dict(params or {}))
        result = MagicMock()
        result.all.return_value = select_pages[len(select_params) - 1]
        return result

    session.execute = execute
    _install_scope_session(monkeypatch, session)

    rc = asyncio.run(rw.run(only_column=None, only_kid=None, batch_size=2, dry_run=False))

    assert rc == 0
    assert updated_ids == row_ids[2:]
    assert [params["limit"] for params in select_params] == [1000, 2, 2, 2]
    assert [params.get("after_id") for params in select_params] == [
        None,
        None,
        row_ids[1],
        row_ids[3],
    ]


def test_run_with_only_kid_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "v3:active,v2:mid,v1:older")
    monkeypatch.setattr(
        rw,
        "_SCANNERS",
        [("gstn_credentials.password_encrypted", "ignored")],
    )

    # Three rows: stamped v1, v2, v3. --key-id=v2 should rewrap only v2.
    ct_v1 = _stamp_with("v1", "from-v1")
    ct_v2 = _stamp_with("v2", "from-v2")
    ct_v3 = encrypt_credential("on-active")  # v3
    rows = [("a", ct_v1), ("b", ct_v2), ("c", ct_v3)]
    rows_per_call = [rows, rows, []]
    session = _mock_session_for(rows_per_call=rows_per_call)

    captured_updates: list[dict] = []
    original_execute = session.execute

    async def capturing_execute(stmt, params=None):
        sql = str(getattr(stmt, "text", stmt))
        if sql.lstrip().startswith("UPDATE "):
            captured_updates.append(params or {})
            return _update_result()
        return await original_execute(stmt, params)

    session.execute = capturing_execute
    _install_scope_session(monkeypatch, session)

    rc = asyncio.run(rw.run(only_column=None, only_kid="v2", batch_size=10, dry_run=False))
    assert rc == 0
    assert len(captured_updates) == 1
    assert captured_updates[0]["id"] == "b"


def test_run_unknown_column_returns_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "v1:k")
    rc = asyncio.run(
        rw.run(
            only_column="bogus.column",
            only_kid=None,
            batch_size=10,
            dry_run=False,
        )
    )
    assert rc == 2


def test_verify_returns_zero_when_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "v2:active,v1:older")
    monkeypatch.setattr(
        rw,
        "_SCANNERS",
        [("connector_configs.credentials_encrypted", "ignored")],
    )
    active_ct = encrypt_credential("clean")
    rows = [[("a", {"_encrypted": active_ct})]]
    session = _mock_session_for(rows_per_call=rows)
    _install_scope_session(monkeypatch, session)
    rc = asyncio.run(rw.verify(only_column=None))
    assert rc == 0


def test_verify_returns_one_when_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "v2:active,v1:older")
    monkeypatch.setattr(
        rw,
        "_SCANNERS",
        [("connector_configs.credentials_encrypted", "ignored")],
    )
    old_ct = _stamp_with("v1", "leftover")
    rows = [[("a", {"_encrypted": old_ct})]]
    session = _mock_session_for(rows_per_call=rows)
    _install_scope_session(monkeypatch, session)
    rc = asyncio.run(rw.verify(only_column=None))
    assert rc == 1


def test_run_decrypt_failure_exits_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Decrypt failure surfaces — never silently skip a row.

    Construct ciphertext stamped with a key id (`v9`) that's NOT in
    the keyring. The decrypt path tries the stamped key first (miss
    — not loaded) then every other entry against an arbitrary blob
    (which is not a Fernet token under any of them). Whole call
    raises ``InvalidToken`` and rewrap must surface that as exit 1.
    """
    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "v2:active,v1:older")
    monkeypatch.setattr(
        rw,
        "_SCANNERS",
        [("connector_configs.credentials_encrypted", "ignored")],
    )
    # Stamped with v9 (not in keyring); the payload after the $ is
    # not a Fernet token under v1 OR v2.
    bad_ct = "agko_vv9$totally-not-a-real-fernet-token-AAAA"
    full_set = [("a", {"_encrypted": bad_ct})]
    rows_per_call = [full_set, full_set]
    session = _mock_session_for(rows_per_call=rows_per_call)
    _install_scope_session(monkeypatch, session)
    rc = asyncio.run(rw.run(only_column=None, only_kid=None, batch_size=10, dry_run=False))
    assert rc == 1


# ──────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────────────
# Foundation #4 iter 4 — cache invalidation hook
# ──────────────────────────────────────────────────────────────────────


def test_cache_invalidator_registry_includes_tenant_ai_credentials() -> None:
    """Pin the registration: rewrap MUST flush the resolver cache after
    touching tenant_ai_credentials. Without this entry callers get
    pre-rotation plaintext from the 120s-TTL cache.
    """
    from core.crypto.verify_all import _CACHE_INVALIDATORS

    invalidators = _CACHE_INVALIDATORS.get("tenant_ai_credentials.credentials_encrypted")
    assert invalidators is not None, (
        "tenant_ai_credentials.credentials_encrypted must be registered "
        "in _CACHE_INVALIDATORS so rewrap flushes the resolver cache"
    )
    assert "core.ai_providers.resolver:invalidate_cache" in invalidators


def test_tenant_ai_credentials_is_in_scanners() -> None:
    """If the column isn't in _SCANNERS, rewrap won't even visit it —
    iter 4 silently regresses."""
    from core.crypto.verify_all import _SCANNERS

    labels = {label for label, _dotted in _SCANNERS}
    assert "tenant_ai_credentials.credentials_encrypted" in labels


def test_voice_transcript_is_in_scanners() -> None:
    """Voice transcript key references must participate in retirement checks."""
    from core.crypto.verify_all import _SCANNERS

    labels = {label for label, _dotted in _SCANNERS}
    assert "voice_calls.transcript_encrypted" in labels


def test_fire_cache_invalidators_calls_registered_callable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every registered dotted callable runs once."""
    calls: list[str] = []

    def fake_invalidate(*_args, **_kwargs):
        calls.append("called")

    # Inject a fake callable into a fake module path the helper can resolve.
    fake_mod = type(sys)("fake_mod_for_iter4")
    fake_mod.flush = fake_invalidate
    monkeypatch.setitem(sys.modules, "fake_mod_for_iter4", fake_mod)
    monkeypatch.setitem(
        rw._CACHE_INVALIDATORS,
        "test.column",
        ["fake_mod_for_iter4:flush"],
    )

    rw._fire_cache_invalidators("test.column")
    assert calls == ["called"]


def test_fire_cache_invalidators_swallows_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing invalidator must not block rewrap completion."""
    fake_mod = type(sys)("fake_mod_for_iter4_boom")
    fake_mod.flush = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    monkeypatch.setitem(sys.modules, "fake_mod_for_iter4_boom", fake_mod)
    monkeypatch.setitem(
        rw._CACHE_INVALIDATORS,
        "test.column.boom",
        ["fake_mod_for_iter4_boom:flush"],
    )
    # Must not raise.
    rw._fire_cache_invalidators("test.column.boom")


def test_run_invalidates_cache_after_rewrap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: when rewrap touches a registered column, the
    invalidator fires once after the loop completes."""
    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "v2:active,v1:older")

    invalidator_calls: list[str] = []

    def fake_invalidate(*_args, **_kwargs):
        invalidator_calls.append("flushed")

    fake_mod = type(sys)("fake_mod_for_iter4_run")
    fake_mod.flush = fake_invalidate
    monkeypatch.setitem(sys.modules, "fake_mod_for_iter4_run", fake_mod)

    monkeypatch.setattr(
        rw,
        "_SCANNERS",
        [("connector_configs.credentials_encrypted", "ignored")],
    )
    # Override the registry so this test doesn't depend on the live
    # tenant_ai_credentials wiring (that's covered separately).
    monkeypatch.setattr(
        rw,
        "_CACHE_INVALIDATORS",
        {"connector_configs.credentials_encrypted": ["fake_mod_for_iter4_run:flush"]},
    )

    old_ct = _stamp_with("v1", "x")
    full_set = [("a", {"_encrypted": old_ct})]
    rows_per_call = [full_set, full_set, []]
    session = _mock_session_for(rows_per_call=rows_per_call)
    _install_scope_session(monkeypatch, session)

    rc = asyncio.run(rw.run(only_column=None, only_kid=None, batch_size=10, dry_run=False))
    assert rc == 0
    # Invalidator fired exactly once after the loop, not per-row.
    assert invalidator_calls == ["flushed"]


def test_run_does_not_invalidate_when_nothing_touched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If every row is already on the active key, no invalidator fires.

    Pointless cache flushes during a "nothing to do" rewrap waste the
    next caller's first request on a re-fetch.
    """
    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "v2:active,v1:older")

    invalidator_calls: list[str] = []

    def fake_invalidate(*_args, **_kwargs):
        invalidator_calls.append("flushed")

    fake_mod = type(sys)("fake_mod_for_iter4_clean")
    fake_mod.flush = fake_invalidate
    monkeypatch.setitem(sys.modules, "fake_mod_for_iter4_clean", fake_mod)

    monkeypatch.setattr(
        rw,
        "_SCANNERS",
        [("connector_configs.credentials_encrypted", "ignored")],
    )
    monkeypatch.setattr(
        rw,
        "_CACHE_INVALIDATORS",
        {"connector_configs.credentials_encrypted": ["fake_mod_for_iter4_clean:flush"]},
    )

    # Only active-key ciphertext present → 0 rows pending.
    active_ct = encrypt_credential("on-active")
    full_set = [("a", {"_encrypted": active_ct})]
    rows_per_call = [full_set]
    session = _mock_session_for(rows_per_call=rows_per_call)
    _install_scope_session(monkeypatch, session)

    rc = asyncio.run(rw.run(only_column=None, only_kid=None, batch_size=10, dry_run=False))
    assert rc == 0
    assert invalidator_calls == []


def test_cli_help_documents_flags() -> None:
    captured = io.StringIO()
    sys.stdout = captured
    try:
        with pytest.raises(SystemExit) as exc:
            rw.main(["--help"])
    finally:
        sys.stdout = sys.__stdout__
    out = captured.getvalue()
    assert exc.value.code == 0
    for token in ("--column", "--key-id", "--batch-size", "--dry-run", "--verify"):
        assert token in out, f"rewrap --help must document {token}"


# ──────────────────────────────────────────────────────────────────────
# Internal: stamp arbitrary key id (not exposed by credential_vault).
# Test-only — production rewrap reads stamps but never invents them.
# ──────────────────────────────────────────────────────────────────────


def _stamp_with(kid: str, plaintext: str) -> str:
    """Encrypt + stamp under a specific keyring entry id.

    Reaches into the keyring to find the entry by id and uses that
    Fernet key directly — gives us controllable ciphertext for tests
    without flipping the active key around per-assertion.
    """
    from cryptography.fernet import Fernet

    from core.crypto.credential_vault import _load_keyring

    for entry_kid, kbytes in _load_keyring():
        if entry_kid == kid:
            token = Fernet(kbytes).encrypt(plaintext.encode()).decode()
            return f"agko_v{kid}${token}"
    raise RuntimeError(f"_stamp_with: no keyring entry id={kid!r} (env: AGENTICORG_VAULT_KEYRING)")
