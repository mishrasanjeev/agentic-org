"""``rewrap`` — re-encrypt vault ciphertext under the current active key.

Foundation #4 iteration 3 — the operational counterpart to
``verify_all`` (iter 2). The lifecycle:

    1. Operator adds a new keyring entry as the FIRST (active) entry.
    2. ``encrypt_credential`` writes new ciphertext stamped with the
       new active id; old ciphertext is still decryptable because the
       previous key is still in the keyring.
    3. **rewrap** (this module) walks every encrypted column and
       re-encrypts rows whose stamp != active id, so they get
       restamped with the new active id.
    4. ``verify_all --check=<old_id>`` returns 0 references, so the
       old keyring entry is safe to drop.

Without this loop you cannot retire an old key without leaving live
ciphertext orphaned (the same incident class as the SECRET_KEY
rotation captured in ``feedback_key_rotation_discipline.md``).

Usage::

    # Dry-run — count rows that would be rewrapped, no writes.
    python -m core.crypto.rewrap --dry-run

    # Rewrap everything not on the active key. Idempotent.
    python -m core.crypto.rewrap

    # Limit to one column (registered in core.crypto.verify_all).
    python -m core.crypto.rewrap --column=connector_configs.credentials_encrypted

    # Limit to ciphertext stamped with a specific old key id.
    python -m core.crypto.rewrap --key-id=legacy

    # Verify every row landed on the active key (read-only check).
    python -m core.crypto.rewrap --verify

The script exits 0 on success; 1 on any decrypt/encrypt error, a
failed tenant scan, or a refused vault key (a malformed keyring, or
no key at all outside a local or test runtime); 2 on an unknown
``--column`` or a ``--batch-size`` below 1. A row that cannot be
decrypted rolls back its batch and stops the run; the error names
its column, row id and stamp. Running again fails on the same row
until its cause is fixed. The operator runbook is
``docs/runbooks/vault-key-rotation.md``.

Audit log: every UPDATE prints a single JSONL line to stdout with
``{ts, column, row_id, tenant_id, company_id, old_kid, new_kid}``
so an operator can pipe the run into a file and have a complete
record of what changed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import text

from core.crypto.credential_vault import (
    _GCM_PREFIX_RE,
    _PREFIX_RE,
    _load_keyring,
    decrypt_credential,
    decrypt_credential_with_aad,
    encrypt_credential,
    encrypt_credential_with_aad,
)
from core.crypto.tenant_secrets import connector_config_aad, encrypt_for_tenant
from core.crypto.verify_all import (
    _CACHE_INVALIDATORS,
    _SCANNERS,
    TenantCompanyScope,
    discover_tenant_company_scopes,
    parse_encrypted_container,
    scopes_for_scanner,
)
from core.database import get_tenant_session

logger = structlog.get_logger()


class _RewrapRowError(RuntimeError):
    """Abort the current scoped transaction without committing partial work."""


def _active_kid() -> str:
    """Return the id of the FIRST keyring entry — the active encryption key."""
    keyring = _load_keyring()
    if not keyring:
        raise RuntimeError(
            "rewrap: keyring is empty — set AGENTICORG_VAULT_KEYRING "
            "or AGENTICORG_VAULT_KEY/AGENTICORG_SECRET_KEY before running."
        )
    return keyring[0][0]


def _known_kids() -> tuple[str, ...]:
    """Return the non-secret key IDs present in the configured keyring plus 'legacy'."""
    return tuple(dict.fromkeys([*(kid for kid, _ in _load_keyring()), "legacy"]))


def _audit_kid_label(raw_kids: list[str] | str | None, known_kids: tuple[str, ...]) -> str:
    """Map stamped key IDs strictly onto configured keyring IDs for audit output.

    Prevents any byte sliced from an encrypted column or secret-named JSON key
    from flowing directly into stdout logs.
    """
    candidates = [raw_kids] if isinstance(raw_kids, str) else list(raw_kids or [])
    matched = [known for known in known_kids if known in candidates]
    return ",".join(sorted(matched)) if matched else "unknown"


def _stamp_kid(ciphertext: str | None) -> str | None:
    """Return the key id stamped in the ciphertext, or 'legacy' if unstamped.

    Mirrors the parser logic in ``verify_all.parse_ciphertext`` but only
    for the vault format (envelope rewrap is a separate concern handled
    by the envelope module).
    """
    if not isinstance(ciphertext, str) or not ciphertext.strip():
        return None
    try:
        key_ref = parse_encrypted_container(ciphertext)
    except ValueError:
        raise _RewrapRowError("Malformed KMS envelope; refusing vault rotation") from None
    if ciphertext.startswith(("env1:", "env2:")) and (key_ref is None or key_ref.kind != "envelope"):
        raise _RewrapRowError("Malformed KMS envelope; refusing vault rotation")
    if key_ref is not None and key_ref.kind == "envelope":
        return None  # KMS key references are tracked by verify-all, not vault rotation.
    m_gcm = _GCM_PREFIX_RE.match(ciphertext)
    if m_gcm:
        return m_gcm.group(1)
    m = _PREFIX_RE.match(ciphertext)
    if m:
        return m.group(1)
    return "legacy"


def _split_column_label(label: str) -> tuple[str, str]:
    """``connector_configs.credentials_encrypted`` -> (table, column)."""
    if "." not in label:
        raise ValueError(f"rewrap: column label missing '.': {label!r}")
    table, column = label.split(".", 1)
    return table, column


def _fire_cache_invalidators(label: str) -> None:
    """Run every cache-invalidator registered for ``label``.

    Each invalidator is a ``"module.path:callable"`` string. We import
    on demand so verify_all/rewrap stay importable in environments
    where the consuming module isn't loaded (CLI before app startup).
    Errors are logged but never block the rewrap — the worst case is
    callers get cached plaintext for up to one TTL window after
    rewrap completes, which is the same as the pre-iter-4 baseline.
    """
    for dotted in _CACHE_INVALIDATORS.get(label, []):
        try:
            mod_path, attr = dotted.split(":", 1)
            mod = __import__(mod_path, fromlist=[attr])
            callable_obj = getattr(mod, attr, None)
            if callable(callable_obj):
                callable_obj()
                logger.info(
                    "rewrap_cache_invalidated",
                    column=label,
                    invalidator=dotted,
                )
            else:
                logger.warning(
                    "rewrap_cache_invalidator_not_callable",
                    column=label,
                    invalidator=dotted,
                )
        # enterprise-gate: broad-except-ok reason=rewrap-cache-invalidator-failure-logs-after-durable-rewrap
        except Exception as exc:
            logger.warning(
                "rewrap_cache_invalidator_failed",
                column=label,
                invalidator=dotted,
                error=str(exc),
            )


# ──────────────────────────────────────────────────────────────────────
# Per-column helpers
# ──────────────────────────────────────────────────────────────────────
#
# The two registered encrypted columns ship two different storage
# shapes:
#
#   1. ``connector_configs.credentials_encrypted`` JSONB column with
#      ``{"_encrypted": "<ciphertext>"}``. Read + UPDATE need the JSON
#      shape preserved.
#   2. ``gstn_credentials.password_encrypted`` plain TEXT column.
#
# These two helpers normalise the load + store paths so the main loop
# can stay column-shape-agnostic.


_JSONB_ENCRYPTED_COLUMNS = frozenset(
    {
        "connector_configs.credentials_encrypted",
        "tenant_ai_credentials.credentials_encrypted",
        "voice_calls.transcript_encrypted",
        "case_pseudonym_maps.mapping_encrypted",
        "speech_recordings.transcript_encrypted",
        "speech_recordings.summary_encrypted",
        "speech_live_sessions.turns_encrypted",
        "personalisation_profiles.attributes",
        "case_push_endpoints.signing_keys_encrypted",
        "commerce_order_webhook_subscriptions.signing_keys_encrypted",
    }
)

# Structured JSONB columns that carry encrypted strings nested inside clear-text
# containers; rewrap must update only the ciphertext entries and preserve all
# surrounding metadata fields.
_NESTED_JSONB_COLUMNS = frozenset(
    {
        "sso_configs.config",
        "governed_cases.excerpts_encrypted",
        "commerce_c6z_merchant_configs.public_publishing",
    }
)

_BYTEA_ENCRYPTED_COLUMNS = frozenset({"speech_recordings.content"})

# Columns whose readers call ``decrypt_credential`` directly (keyring vault only,
# never ``decrypt_for_tenant``). ``--to-envelope`` MUST NOT rewrite these into
# KMS envelopes or MFA verification will fail closed.
_VAULT_ONLY_COLUMNS = frozenset(
    {
        "users.mfa_totp_secret",
        "users.mfa_pending_secret",
    }
)


def _extract_ciphertext(label: str, raw: Any) -> str | None:
    """Pull the actual vault ciphertext string out of the column value."""
    if raw is None:
        return None
    if label in _BYTEA_ENCRYPTED_COLUMNS:
        if not isinstance(raw, (bytes, bytearray, memoryview)):
            raise _RewrapRowError("Encrypted audio must retain BYTEA storage")
        try:
            return bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            raise _RewrapRowError("Encrypted audio is not UTF-8 ciphertext; refusing vault rotation") from None
    if label in _JSONB_ENCRYPTED_COLUMNS:
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError:
                return raw  # bare ciphertext — treat it as such
        if isinstance(raw, dict):
            ct = raw.get("_encrypted")
            return ct if isinstance(ct, str) else None
        return None
    return raw if isinstance(raw, str) else None


def _wrap_ciphertext_for_column(label: str, ct: str) -> Any:
    """Reverse of ``_extract_ciphertext`` — wrap rewrapped ciphertext for UPDATE."""
    if label in _JSONB_ENCRYPTED_COLUMNS:
        return {"_encrypted": ct}
    if label in _BYTEA_ENCRYPTED_COLUMNS:
        return ct.encode("utf-8")
    return ct


def _nested_pending_kids(
    label: str,
    raw: Any,
    *,
    only_kid: str | None,
    active_kid: str,
) -> list[str]:
    """Return every pending vault key id inside a structured JSONB column value."""
    from core.crypto.verify_all import iter_encrypted_values

    kids: list[str] = []
    for item in iter_encrypted_values(label, raw):
        if not isinstance(item, str):
            continue
        kid = _stamp_kid(item)
        if kid is None or kid == active_kid:
            continue
        if only_kid is not None and kid != only_kid:
            continue
        kids.append(kid)
    return kids


def _rewrap_nested_jsonb(
    label: str,
    raw: Any,
    *,
    only_kid: str | None,
    active_kid: str,
    row_id: Any,
) -> tuple[Any, list[str]]:
    """Re-encrypt pending vault ciphertexts inside structured JSONB, preserving siblings."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise _RewrapRowError(f"Malformed JSON in {label} row {row_id}: {exc}") from exc

    old_kids: list[str] = []

    def _rotate(ct: Any) -> Any:
        if not isinstance(ct, str) or not ct.strip():
            return ct
        kid = _stamp_kid(ct)
        if kid is None or kid == active_kid:
            return ct
        if only_kid is not None and kid != only_kid:
            return ct
        try:
            plaintext = decrypt_credential(ct)
        # enterprise-gate: broad-except-ok reason=rewrap-decrypt-failure-rolls-back-scoped-batch
        except Exception as exc:
            raise _RewrapRowError(
                f"decrypt failed on {label} row {row_id} (stamp={kid!r}): {type(exc).__name__}: {exc}"
            ) from exc
        old_kids.append(kid)
        return encrypt_credential(plaintext)

    if label == "sso_configs.config" and isinstance(raw, dict):
        updated = dict(raw)
        if "client_secret_enc" in updated:
            updated["client_secret_enc"] = _rotate(updated.get("client_secret_enc"))
        return updated, old_kids

    if label == "governed_cases.excerpts_encrypted" and isinstance(raw, list):
        updated_list = []
        for entry in raw:
            if isinstance(entry, dict) and "text_encrypted" in entry:
                item = dict(entry)
                item["text_encrypted"] = _rotate(item.get("text_encrypted"))
                updated_list.append(item)
            else:
                updated_list.append(entry)
        return updated_list, old_kids

    if label == "commerce_c6z_merchant_configs.public_publishing" and isinstance(raw, dict):
        updated_pub = dict(raw)
        ucp = updated_pub.get("ucp")
        if isinstance(ucp, dict) and isinstance(ucp.get("signing_keys"), list):
            updated_ucp = dict(ucp)
            rotated_keys = []
            for key_rec in ucp["signing_keys"]:
                if isinstance(key_rec, dict) and "private_key_ciphertext" in key_rec:
                    rec = dict(key_rec)
                    rec["private_key_ciphertext"] = _rotate(rec.get("private_key_ciphertext"))
                    rotated_keys.append(rec)
                else:
                    rotated_keys.append(key_rec)
            updated_ucp["signing_keys"] = rotated_keys
            updated_pub["ucp"] = updated_ucp
        return updated_pub, old_kids

    return raw, old_kids


# ──────────────────────────────────────────────────────────────────────
# DB helpers
# ──────────────────────────────────────────────────────────────────────


def _scope_sql(
    scope: TenantCompanyScope | None,
    *,
    exact_company_scope: bool,
) -> tuple[str, dict[str, Any]]:
    """Return explicit predicates in addition to the session's RLS GUCs."""

    if scope is None:
        return "", {}
    clauses = ["tenant_id = CAST(:tenant_id AS UUID)"]
    params: dict[str, Any] = {"tenant_id": str(scope.tenant_id)}
    if exact_company_scope:
        clauses.append("company_id IS NOT DISTINCT FROM CAST(:company_id AS UUID)")
        params["company_id"] = str(scope.company_id) if scope.company_id is not None else None
    return " AND " + " AND ".join(clauses), params


async def _fetch_rows(
    session: Any,
    label: str,
    *,
    only_kid: str | None,
    active_kid: str,
    limit: int,
    scope: TenantCompanyScope | None = None,
    exact_company_scope: bool = False,
    after_id: Any | None = None,
    for_update: bool = False,
) -> tuple[list[tuple[Any, Any]], Any | None, bool]:
    """Return one bounded keyset page and its pending rows.

    ``only_kid`` filter is applied client-side because the column may
    be JSONB.  The cursor always advances across the raw page, even when all
    rows in that page are already active or do not match ``only_kid``.  This
    avoids both unbounded ``result.all()`` calls and LIMIT starvation.
    """
    table, column = _split_column_label(label)
    scope_sql, params = _scope_sql(scope, exact_company_scope=exact_company_scope)
    cursor_sql = ""
    if after_id is not None:
        cursor_sql = " AND id > CAST(:after_id AS UUID)"
        params["after_id"] = str(after_id)
    params["limit"] = limit
    lock_sql = " FOR UPDATE" if for_update else ""
    q = (
        f"SELECT id, {column} FROM {table} "  # nosec B608 — table/column from _SCANNERS module-level constants
        f"WHERE {column} IS NOT NULL{scope_sql}{cursor_sql} "
        f"ORDER BY id LIMIT CAST(:limit AS INTEGER){lock_sql}"
    )
    result = await session.execute(text(q), params)
    raw_rows = result.all()
    out: list[tuple[Any, Any]] = []
    for row in raw_rows:
        if label in _NESTED_JSONB_COLUMNS:
            if _nested_pending_kids(label, row[1], only_kid=only_kid, active_kid=active_kid):
                out.append((row[0], row[1]))
            continue
        ct = _extract_ciphertext(label, row[1])
        kid = _stamp_kid(ct)
        if kid is None:
            continue
        if only_kid is not None and kid != only_kid:
            continue
        if kid == active_kid:
            continue
        out.append((row[0], row[1]))
    last_id = raw_rows[-1][0] if raw_rows else after_id
    return out, last_id, len(raw_rows) < limit


async def _count_pending(
    session: Any,
    label: str,
    *,
    only_kid: str | None,
    active_kid: str,
    scope: TenantCompanyScope | None = None,
    exact_company_scope: bool = False,
    page_size: int = 1000,
) -> int:
    """Count pending rows with bounded-memory keyset pagination."""

    n = 0
    after_id: Any | None = None
    while True:
        rows, last_id, exhausted = await _fetch_rows(
            session,
            label,
            only_kid=only_kid,
            active_kid=active_kid,
            limit=page_size,
            scope=scope,
            exact_company_scope=exact_company_scope,
            after_id=after_id,
        )
        n += len(rows)
        if exhausted:
            return n
        if last_id is None or last_id == after_id:
            raise RuntimeError(f"rewrap: keyset cursor did not advance for {label}")
        after_id = last_id


async def _update_row(
    session: Any,
    label: str,
    row_id: Any,
    new_value: Any,
    *,
    scope: TenantCompanyScope | None = None,
    exact_company_scope: bool = False,
) -> None:
    """Persist ``new_value`` on the named column for ``row_id``.

    JSONB columns get cast to JSON; BYTEA retains bytes; TEXT passes through. We
    serialize the new_value to JSON for the JSONB path so SQLAlchemy
    binds the parameter correctly across asyncpg versions.
    """
    table, column = _split_column_label(label)
    scope_sql, scope_params = _scope_sql(scope, exact_company_scope=exact_company_scope)
    if label in _BYTEA_ENCRYPTED_COLUMNS and not isinstance(new_value, bytes):
        raise _RewrapRowError("Encrypted audio UPDATE requires bytes")
    if label in _JSONB_ENCRYPTED_COLUMNS or label in _NESTED_JSONB_COLUMNS:
        params = {"v": json.dumps(new_value), "id": str(row_id), **scope_params}
        result = await session.execute(
            text(
                f"UPDATE {table} SET {column} = CAST(:v AS jsonb) "  # nosec B608 — table/column from _SCANNERS
                f"WHERE id = CAST(:id AS UUID){scope_sql}"
            ),
            params,
        )
    else:
        params = {"v": new_value, "id": str(row_id), **scope_params}
        result = await session.execute(
            text(f"UPDATE {table} SET {column} = :v WHERE id = CAST(:id AS UUID){scope_sql}"),  # nosec B608
            params,
        )
    if scope is not None and getattr(result, "rowcount", None) != 1:
        raise RuntimeError(
            "rewrap: scoped UPDATE did not affect exactly one row "
            f"({label}, row={row_id}, tenant={scope.tenant_id}, "
            f"company={scope.company_id})"
        )


async def _build_scope_plan(
    columns: list[tuple[str, str]],
) -> dict[str, tuple[list[TenantCompanyScope], bool]]:
    discovered_scopes = await discover_tenant_company_scopes()
    return {label: scopes_for_scanner(dotted, discovered_scopes) for label, dotted in columns}


# ──────────────────────────────────────────────────────────────────────
# Core runs
# ──────────────────────────────────────────────────────────────────────


async def _resolve_row_aad(
    session: Any,
    label: str,
    row_id: Any,
    scope: TenantCompanyScope,
) -> bytes | None:
    """Resolve the canonical AAD context for AAD-bound columns during rewrap."""
    if label == "connector_configs.credentials_encrypted":
        res = await session.execute(
            text("SELECT connector_name FROM connector_configs WHERE id = CAST(:id AS UUID)"),
            {"id": str(row_id)},
        )
        connector_name = res.scalar_one_or_none()
        if connector_name:
            return connector_config_aad(scope.tenant_id, scope.company_id, str(connector_name))
    return None


async def run(
    *,
    only_column: str | None,
    only_kid: str | None,
    batch_size: int,
    dry_run: bool,
    to_envelope: bool = False,
) -> int:
    """Main rewrap loop. Returns process exit code."""
    active_kid = _active_kid()
    known_kids = _known_kids()
    print(f"active key id: {active_kid}" + (" (target: KMS envelope)" if to_envelope else ""))
    columns = [(label, dotted) for label, dotted in _SCANNERS if only_column is None or label == only_column]
    if only_column is not None and not columns:
        print(
            f"abort: --column={only_column!r} is not registered in core.crypto.verify_all._SCANNERS",
            file=sys.stderr,
        )
        return 2
    if to_envelope:
        ineligible = _VAULT_ONLY_COLUMNS | _NESTED_JSONB_COLUMNS
        if only_column is not None and only_column in ineligible:
            print(
                f"abort: --to-envelope is not supported for vault-only/nested column {only_column!r}",
                file=sys.stderr,
            )
            return 2
        skipped = [label for label, _dotted in columns if label in ineligible]
        if skipped:
            print(f"skipping non-envelope columns: {', '.join(skipped)}", file=sys.stderr)
            columns = [(label, dotted) for label, dotted in columns if label not in ineligible]
    if batch_size < 1:
        print("abort: --batch-size must be at least 1", file=sys.stderr)
        return 2

    try:
        scope_plan = await _build_scope_plan(columns)
    # enterprise-gate: broad-except-ok reason=scope-discovery-failure-returns-explicit-nonzero
    except Exception as exc:
        logger.exception("rewrap_scope_discovery_failed")
        print(
            f"abort: exact-scope discovery failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1

    # When migrating vault rows into KMS envelopes, every non-envelope row is pending
    # regardless of whether its vault key id already equals active_kid.
    pending_target_kid = "" if to_envelope else active_kid

    total_pending = 0
    try:
        for label, _dotted in columns:
            label_pending = 0
            scanner_scopes, exact_company_scope = scope_plan[label]
            for scope in scanner_scopes:
                async with get_tenant_session(scope.tenant_id, scope.company_id) as session:
                    label_pending += await _count_pending(
                        session,
                        label,
                        only_kid=only_kid,
                        active_kid=pending_target_kid,
                        scope=scope,
                        exact_company_scope=exact_company_scope,
                    )
            print(f"  {label}: {label_pending} row(s) pending")
            total_pending += label_pending
    # enterprise-gate: broad-except-ok reason=rewrap-scoped-count-failure-must-return-nonzero
    except Exception as exc:
        logger.exception("rewrap_scoped_count_failed")
        print(
            f"abort: exact-scope count failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    print(f"pending total: {total_pending}")
    if dry_run:
        print("dry-run: no writes performed")
        return 0
    if total_pending == 0:
        return 0

    written = 0
    started = time.monotonic()
    touched_columns: set[str] = set()
    for label, _dotted in columns:
        scanner_scopes, exact_company_scope = scope_plan[label]
        for scope in scanner_scopes:
            after_id: Any | None = None
            while True:
                try:
                    async with get_tenant_session(scope.tenant_id, scope.company_id) as session:
                        rows, last_id, exhausted = await _fetch_rows(
                            session,
                            label,
                            only_kid=only_kid,
                            active_kid=pending_target_kid,
                            limit=batch_size,
                            scope=scope,
                            exact_company_scope=exact_company_scope,
                            after_id=after_id,
                            for_update=True,
                        )
                        if rows:
                            touched_columns.add(label)
                        for row_id, raw in rows:
                            if label in _NESTED_JSONB_COLUMNS:
                                new_value, old_kids = _rewrap_nested_jsonb(
                                    label,
                                    raw,
                                    only_kid=only_kid,
                                    active_kid=active_kid,
                                    row_id=row_id,
                                )
                                if not old_kids:
                                    continue
                                audit_old_kid = _audit_kid_label(old_kids, known_kids)
                            else:
                                ct = _extract_ciphertext(label, raw)
                                if ct is None:
                                    continue
                                audit_old_kid = _audit_kid_label(_stamp_kid(ct), known_kids)
                                is_gcm = bool(_GCM_PREFIX_RE.match(ct))
                                row_aad = (
                                    await _resolve_row_aad(session, label, row_id, scope)
                                    if (is_gcm or to_envelope)
                                    else None
                                )
                                try:
                                    if is_gcm:
                                        if row_aad is None:
                                            raise ValueError(f"missing AAD context for {label}")
                                        plaintext = decrypt_credential_with_aad(ct, row_aad)
                                    else:
                                        plaintext = decrypt_credential(ct)
                                # enterprise-gate: broad-except-ok reason=rewrap-decrypt-failure-rolls-back-scoped-batch
                                except Exception as exc:
                                    logger.exception(
                                        "rewrap_decrypt_failed",
                                        column=label,
                                        row_id=str(row_id),
                                        old_kid=audit_old_kid,
                                        tenant_id=str(scope.tenant_id),
                                        company_id=(str(scope.company_id) if scope.company_id is not None else None),
                                    )
                                    raise _RewrapRowError(
                                        f"decrypt failed on {label} row {row_id} "
                                        f"(stamp={audit_old_kid!r}): "
                                        f"{type(exc).__name__}: {exc}"
                                    ) from exc
                                if to_envelope:
                                    new_ct = await encrypt_for_tenant(
                                        plaintext,
                                        scope.tenant_id,
                                        aad=row_aad,
                                    )
                                elif is_gcm and row_aad is not None:
                                    new_ct = encrypt_credential_with_aad(plaintext, row_aad)
                                else:
                                    new_ct = encrypt_credential(plaintext)
                                new_value = _wrap_ciphertext_for_column(label, new_ct)
                            await _update_row(
                                session,
                                label,
                                row_id,
                                new_value,
                                scope=scope,
                                exact_company_scope=exact_company_scope,
                            )
                            written += 1
                            print(
                                json.dumps(
                                    {
                                        "ts": datetime.now(UTC).isoformat(),
                                        "column": label,
                                        "row_id": str(row_id),
                                        "tenant_id": str(scope.tenant_id),
                                        "company_id": (str(scope.company_id) if scope.company_id is not None else None),
                                        "old_kid": audit_old_kid,
                                        "new_kid": active_kid,
                                    }
                                )
                            )
                # enterprise-gate: broad-except-ok reason=rewrap-scoped-batch-failure-rolls-back-and-returns-nonzero
                except Exception as exc:
                    logger.exception(
                        "rewrap_scoped_batch_failed",
                        column=label,
                        tenant_id=str(scope.tenant_id),
                        company_id=(str(scope.company_id) if scope.company_id is not None else None),
                    )
                    print(f"abort: {exc}", file=sys.stderr)
                    return 1
                if exhausted:
                    break
                if last_id is None or last_id == after_id:
                    print(
                        f"abort: keyset cursor did not advance for {label}",
                        file=sys.stderr,
                    )
                    return 1
                after_id = last_id
                elapsed = time.monotonic() - started
                rate = written / elapsed if elapsed > 0 else 0.0
                print(
                    f"  progress: {written}/{total_pending} (rate={rate:.1f} rows/s)",
                    file=sys.stderr,
                )
    # Foundation #4 iter 4: flush downstream credential caches for any
    # column we actually wrote to. Eager flush; cache re-warms on next
    # access. Failures don't propagate — see _fire_cache_invalidators.
    for label in sorted(touched_columns):
        _fire_cache_invalidators(label)
    return 0


async def verify(only_column: str | None) -> int:
    """Read-only check: every row's stamp == active key id, or exit 1."""
    active_kid = _active_kid()
    columns = [(label, dotted) for label, dotted in _SCANNERS if only_column is None or label == only_column]
    if only_column is not None and not columns:
        print(
            f"abort: --column={only_column!r} is not registered in core.crypto.verify_all._SCANNERS",
            file=sys.stderr,
        )
        return 2
    try:
        scope_plan = await _build_scope_plan(columns)
    # enterprise-gate: broad-except-ok reason=verify-scope-discovery-failure-returns-explicit-nonzero
    except Exception as exc:
        logger.exception("rewrap_verify_scope_discovery_failed")
        print(
            f"verify: exact-scope discovery failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    pending: dict[str, int] = {}
    try:
        for label, _dotted in columns:
            n = 0
            scanner_scopes, exact_company_scope = scope_plan[label]
            for scope in scanner_scopes:
                async with get_tenant_session(scope.tenant_id, scope.company_id) as session:
                    n += await _count_pending(
                        session,
                        label,
                        only_kid=None,
                        active_kid=active_kid,
                        scope=scope,
                        exact_company_scope=exact_company_scope,
                    )
            if n:
                pending[label] = n
    # enterprise-gate: broad-except-ok reason=rewrap-verify-scoped-read-failure-must-not-false-green
    except Exception as exc:
        logger.exception("rewrap_verify_scoped_read_failed")
        print(
            f"verify: exact-scope read failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    if not pending:
        print(f"verify: every vault row is on active key {active_kid!r} (OK)")
        return 0
    for label, n in pending.items():
        print(
            f"verify: {label}: {n} row(s) NOT on active key {active_kid!r}",
            file=sys.stderr,
        )
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--column",
        type=str,
        default=None,
        help=("Limit to one registered column (e.g. 'connector_configs.credentials_encrypted')."),
    )
    parser.add_argument(
        "--key-id",
        dest="key_id",
        type=str,
        default=None,
        help=(
            "Only rewrap rows whose stamp matches this id (e.g. 'legacy'). "
            "Default: rewrap every row whose stamp != active key id."
        ),
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=100,
        help="Rows per UPDATE batch (default: 100).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print pending count without writing anything.",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help=("Exit 0 if every row is on the active key, 1 otherwise. No writes."),
    )
    parser.add_argument(
        "--to-envelope",
        action="store_true",
        help=(
            "Migrate vault-encrypted rows into Cloud KMS envelope encryption "
            "(env2: with AAD for connector_configs) using tenant BYOK or AGENTICORG_PLATFORM_KEK."
        ),
    )
    args = parser.parse_args(argv)

    if args.verify:
        return asyncio.run(verify(args.column))
    return asyncio.run(
        run(
            only_column=args.column,
            only_kid=args.key_id,
            batch_size=args.batch_size,
            dry_run=args.dry_run,
            to_envelope=args.to_envelope,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
