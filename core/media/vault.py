# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Unified Tenant-Isolated MediaVault Service (``core/media/vault.py``).

Every stored blob is sealed with a fresh random 256-bit AES-GCM Data Encryption Key
(DEK) bound via AAD to ``(tenant_id, asset_id, sha256)``. The DEK metadata JSON is
then wrapped under the tenant's BYOK KMS KEK or platform vault keyring via
``core.crypto.tenant_secrets.encrypt_for_tenant`` and persisted in ``media_assets``.
Object storage (GCS or local disk) never sees plaintext media bytes.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
import structlog
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select

from core.config import is_strict_runtime_env, settings
from core.crypto.tenant_secrets import decrypt_for_tenant, encrypt_with_kek, resolve_tenant_kek
from core.database import get_tenant_session
from core.media.sniff import sniff_media
from core.media.transcode import normalize_audio_to_wav16k, strip_image_exif
from core.models.media_asset import MEDIA_SOURCES, MediaAsset

logger = structlog.get_logger()


class MediaVaultError(RuntimeError):
    """Base exception for MediaVault failures."""


class MediaTooLargeError(MediaVaultError):
    """Uploaded payload exceeds ``settings.media_max_upload_bytes``."""


class MediaQuarantinedError(MediaVaultError):
    """Uploaded payload was rejected or quarantined by the malware scanner."""


class MediaAssetNotFoundError(LookupError):
    """Requested asset does not exist or is invisible in the caller's tenant scope."""


@dataclass(frozen=True, slots=True)
class StoredMediaAsset:
    """Immutable view of a persisted ``MediaAsset`` row."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    company_id: uuid.UUID | None
    uploaded_by_user_id: uuid.UUID | None
    thread_id: str | None
    run_id: str | None
    source: str
    modality: str
    mime_type: str
    filename: str
    size_bytes: int
    sha256: str
    storage_backend: str
    metadata: dict[str, Any]
    scan_status: str
    created_at: datetime | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "tenant_id": str(self.tenant_id),
            "company_id": str(self.company_id) if self.company_id else None,
            "uploaded_by_user_id": str(self.uploaded_by_user_id) if self.uploaded_by_user_id else None,
            "thread_id": self.thread_id,
            "run_id": self.run_id,
            "source": self.source,
            "modality": self.modality,
            "mime_type": self.mime_type,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "storage_backend": self.storage_backend,
            "metadata": dict(self.metadata),
            "scan_status": self.scan_status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "content_url": f"/api/v1/media/{self.id}/content",
        }


class MediaStorageBackend(Protocol):
    """Async blob storage transport storing only AES-256-GCM ciphertext bytes."""

    backend_name: str

    async def put_ciphertext(self, key: str, ciphertext: bytes) -> str: ...

    async def get_ciphertext(self, uri: str) -> bytes: ...

    async def delete_ciphertext(self, uri: str) -> None: ...


class LocalEncryptedMediaBackend:
    """Path-traversal-guarded local filesystem storage for encrypted media blobs."""

    backend_name = "local"

    def __init__(self, root_dir: str | Path | None = None) -> None:
        configured = (
            Path(root_dir)
            if root_dir
            else Path(settings.media_local_storage_dir)
            if settings.media_local_storage_dir
            else Path(tempfile.gettempdir()) / "agenticorg-media-vault"
        )
        self._root = configured.resolve()

    def _resolve_safe_path(self, relative_key: str) -> Path:
        clean_parts = [p for p in Path(relative_key).parts if p not in ("", ".", "..", "/")]
        if not clean_parts:
            raise MediaVaultError("Invalid storage key")
        candidate = (self._root.joinpath(*clean_parts)).resolve()
        if self._root != candidate and self._root not in candidate.parents:
            raise MediaVaultError("Refusing path outside MediaVault root")
        return candidate

    def _write_sync(self, target: Path, ciphertext: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_suffix(f".{uuid.uuid4().hex}.tmp")
        tmp_path.write_bytes(ciphertext)
        os.chmod(tmp_path, 0o600)
        tmp_path.replace(target)

    async def put_ciphertext(self, key: str, ciphertext: bytes) -> str:
        target = self._resolve_safe_path(key)
        await asyncio.to_thread(self._write_sync, target, ciphertext)
        return f"local://{key}"

    async def get_ciphertext(self, uri: str) -> bytes:
        key = uri.removeprefix("local://")
        target = self._resolve_safe_path(key)
        if not await asyncio.to_thread(target.exists):
            raise MediaAssetNotFoundError("Encrypted media blob missing from local storage")
        return await asyncio.to_thread(target.read_bytes)

    async def delete_ciphertext(self, uri: str) -> None:
        key = uri.removeprefix("local://")
        target = self._resolve_safe_path(key)
        await asyncio.to_thread(target.unlink, True)


class GCSMediaBackend:
    """Google Cloud Storage backend storing AES-256-GCM ciphertext in ``settings.storage_bucket``."""

    backend_name = "gcs"

    def __init__(self, bucket_name: str | None = None) -> None:
        self._bucket_name = (bucket_name or settings.storage_bucket).strip()
        if not self._bucket_name:
            raise MediaVaultError("storage_bucket is required for GCSMediaBackend")

    def _upload_sync(self, key: str, ciphertext: bytes) -> str:
        from google.cloud import storage  # type: ignore[import-untyped]

        client = storage.Client()
        bucket = client.bucket(self._bucket_name)
        blob = bucket.blob(key)
        blob.upload_from_string(ciphertext, content_type="application/octet-stream")
        return f"gs://{self._bucket_name}/{key}"

    def _download_sync(self, uri: str) -> bytes:
        from google.cloud import storage  # type: ignore[import-untyped]

        without_scheme = uri.removeprefix("gs://")
        bucket_name, _, key = without_scheme.partition("/")
        if not bucket_name or not key:
            raise MediaVaultError("Malformed gs:// media URI")
        client = storage.Client()
        blob = client.bucket(bucket_name).blob(key)
        if not blob.exists():
            raise MediaAssetNotFoundError("Encrypted media blob missing from GCS")
        return bytes(blob.download_as_bytes())

    def _delete_sync(self, uri: str) -> None:
        from google.cloud import storage  # type: ignore[import-untyped]

        without_scheme = uri.removeprefix("gs://")
        bucket_name, _, key = without_scheme.partition("/")
        if not bucket_name or not key:
            return
        client = storage.Client()
        blob = client.bucket(bucket_name).blob(key)
        if blob.exists():
            blob.delete()

    async def put_ciphertext(self, key: str, ciphertext: bytes) -> str:
        return await asyncio.to_thread(self._upload_sync, key, ciphertext)

    async def get_ciphertext(self, uri: str) -> bytes:
        return await asyncio.to_thread(self._download_sync, uri)

    async def delete_ciphertext(self, uri: str) -> None:
        await asyncio.to_thread(self._delete_sync, uri)


class InMemoryMediaBackend:
    """Deterministic in-memory encrypted blob backend for unit testing."""

    backend_name = "memory"

    def __init__(self) -> None:
        self._blobs: dict[str, bytes] = {}

    async def put_ciphertext(self, key: str, ciphertext: bytes) -> str:
        uri = f"memory://{key}"
        self._blobs[uri] = bytes(ciphertext)
        return uri

    async def get_ciphertext(self, uri: str) -> bytes:
        data = self._blobs.get(uri)
        if data is None:
            raise MediaAssetNotFoundError("Encrypted media blob missing from memory backend")
        return data

    async def delete_ciphertext(self, uri: str) -> None:
        self._blobs.pop(uri, None)


def _aad_for_asset(tenant_id: uuid.UUID, asset_id: uuid.UUID, sha256_hex: str) -> bytes:
    return f"{tenant_id}:{asset_id}:{sha256_hex}".encode("ascii")


def _encrypt_blob_with_dek(plaintext: bytes, *, aad: bytes) -> tuple[bytes, dict[str, str]]:
    dek = os.urandom(32)
    nonce = os.urandom(12)
    ciphertext = AESGCM(dek).encrypt(nonce, plaintext, aad)
    envelope = {
        "alg": "AES-256-GCM",
        "dek_b64": base64.b64encode(dek).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
    }
    return ciphertext, envelope


def _decrypt_blob_with_dek(ciphertext: bytes, envelope: dict[str, Any], *, aad: bytes) -> bytes:
    dek = base64.b64decode(str(envelope["dek_b64"]))
    nonce = base64.b64decode(str(envelope["nonce_b64"]))
    return AESGCM(dek).decrypt(nonce, ciphertext, aad)


def _row_to_stored(row: MediaAsset) -> StoredMediaAsset:
    return StoredMediaAsset(
        id=row.id,
        tenant_id=row.tenant_id,
        company_id=row.company_id,
        uploaded_by_user_id=row.uploaded_by_user_id,
        thread_id=row.thread_id,
        run_id=row.run_id,
        source=row.source,
        modality=row.modality,
        mime_type=row.mime_type,
        filename=row.filename,
        size_bytes=int(row.size_bytes),
        sha256=row.sha256,
        storage_backend=row.storage_backend,
        metadata=dict(row.metadata_json or {}),
        scan_status=row.scan_status,
        created_at=row.created_at,
    )


async def _run_malware_scan(data: bytes, *, mime_type: str, filename: str) -> str:
    """Optional external malware scanner hook. Fails closed when enabled in strict runtimes."""
    if not settings.media_malware_scan_enabled:
        return "clean"
    scan_url = (settings.media_malware_scan_url or "").strip()
    if not scan_url:
        if is_strict_runtime_env(settings.env):
            raise MediaQuarantinedError("Malware scanning is enabled but AGENTICORG_MEDIA_MALWARE_SCAN_URL is unset")
        return "clean"

    try:
        async with httpx.AsyncClient(timeout=settings.media_malware_scan_timeout_seconds) as client:
            resp = await client.post(
                scan_url,
                content=data,
                headers={
                    "Content-Type": "application/octet-stream",
                    "X-Media-Mime-Type": mime_type,
                    "X-Media-Filename": filename,
                },
            )
            resp.raise_for_status()
            verdict = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.error("media_malware_scan_failed", error_type=type(exc).__name__)
        if is_strict_runtime_env(settings.env):
            raise MediaQuarantinedError("Malware scanner unavailable; upload refused fail-closed") from exc
        return "pending"

    status = str(verdict.get("status", "clean")).lower()
    if status in {"infected", "quarantined", "malicious"} or verdict.get("clean") is False:
        raise MediaQuarantinedError("Uploaded file failed malware inspection and was quarantined")
    return "clean"


class MediaVault:
    """High-level tenant-isolated media ingestion, encryption, and retrieval service."""

    def __init__(self, backend: MediaStorageBackend | None = None) -> None:
        self._backend = backend or self._build_default_backend()

    @staticmethod
    def _build_default_backend() -> MediaStorageBackend:
        choice = settings.media_storage_backend
        if choice == "gcs":
            return GCSMediaBackend()
        if choice == "memory":
            return InMemoryMediaBackend()
        return LocalEncryptedMediaBackend()

    async def store_bytes(
        self,
        *,
        tenant_id: uuid.UUID,
        data: bytes,
        filename: str | None = None,
        declared_mime: str | None = None,
        source: str = "chat_upload",
        company_id: uuid.UUID | None = None,
        uploaded_by_user_id: uuid.UUID | None = None,
        thread_id: str | None = None,
        run_id: str | None = None,
        extracted_text: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
        normalize_audio: bool = False,
    ) -> StoredMediaAsset:
        """Validate, sanitize, encrypt, and persist a media asset for ``tenant_id``."""
        if len(data) > settings.media_max_upload_bytes:
            raise MediaTooLargeError(
                f"Media payload ({len(data)} bytes) exceeds limit ({settings.media_max_upload_bytes} bytes)"
            )
        if source not in MEDIA_SOURCES:
            raise ValueError(f"Unsupported media source {source!r}")

        sniffed = sniff_media(data, declared_mime=declared_mime, filename=filename)
        scan_status = await _run_malware_scan(data, mime_type=sniffed.mime_type, filename=sniffed.filename)

        clean_bytes = data
        effective_mime = sniffed.mime_type
        meta: dict[str, Any] = dict(extra_metadata or {})

        if sniffed.modality == "image":
            clean_bytes, img_meta = await asyncio.to_thread(strip_image_exif, clean_bytes, sniffed.mime_type)
            meta.update(img_meta)
        elif sniffed.modality == "audio" and normalize_audio:
            try:
                clean_bytes, audio_meta = await normalize_audio_to_wav16k(clean_bytes, sniffed.mime_type)
                effective_mime = "audio/wav"
                meta.update(audio_meta)
            except ValueError as exc:
                logger.info("media_audio_normalization_skipped", mime_type=sniffed.mime_type, reason=str(exc)[:120])

        sha256_hex = hashlib.sha256(clean_bytes).hexdigest()
        asset_id = uuid.uuid4()
        aad = _aad_for_asset(tenant_id, asset_id, sha256_hex)
        ciphertext_blob, dek_envelope = await asyncio.to_thread(
            _encrypt_blob_with_dek,
            clean_bytes,
            aad=aad,
        )

        # Resolve tenant KEK outside the open tenant transaction per tenant_secrets guidance.
        kek = await resolve_tenant_kek(tenant_id)
        dek_ciphertext = await asyncio.to_thread(encrypt_with_kek, json.dumps(dek_envelope), kek)
        extracted_ciphertext = (
            await asyncio.to_thread(encrypt_with_kek, extracted_text, kek)
            if isinstance(extracted_text, str) and extracted_text.strip()
            else None
        )

        storage_key = f"tenants/{tenant_id}/{asset_id.hex[:2]}/{asset_id}.enc"
        storage_uri = await self._backend.put_ciphertext(storage_key, ciphertext_blob)

        row = MediaAsset(
            id=asset_id,
            tenant_id=tenant_id,
            company_id=company_id,
            uploaded_by_user_id=uploaded_by_user_id,
            thread_id=thread_id,
            run_id=run_id,
            source=source,
            modality=sniffed.modality,
            mime_type=effective_mime,
            filename=sniffed.filename,
            size_bytes=len(clean_bytes),
            sha256=sha256_hex,
            storage_backend=self._backend.backend_name,
            storage_uri=storage_uri,
            dek_ciphertext=dek_ciphertext,
            metadata_json=meta,
            scan_status=scan_status,
            extracted_text_ciphertext=extracted_ciphertext,
        )

        try:
            async with get_tenant_session(tenant_id, company_id) as session:
                session.add(row)
                await session.flush()
                stored = _row_to_stored(row)
        # enterprise-gate: broad-except-ok reason=db-persist-failure-cleans-up-orphan-ciphertext-then-reraises
        except Exception:
            await self._backend.delete_ciphertext(storage_uri)
            raise

        logger.info(
            "media_asset_stored",
            asset_id=str(asset_id),
            modality=stored.modality,
            mime_type=stored.mime_type,
            size_bytes=stored.size_bytes,
            backend=stored.storage_backend,
        )
        return stored

    async def get_metadata(
        self,
        *,
        tenant_id: uuid.UUID,
        asset_id: uuid.UUID,
        company_id: uuid.UUID | None = None,
    ) -> StoredMediaAsset:
        """Fetch metadata for ``asset_id`` bound strictly to ``tenant_id`` (and ``company_id`` if scoped)."""
        async with get_tenant_session(tenant_id, company_id) as session:
            stmt = select(MediaAsset).where(
                MediaAsset.id == asset_id,
                MediaAsset.tenant_id == tenant_id,
                MediaAsset.deleted_at.is_(None),
            )
            if company_id is not None:
                stmt = stmt.where((MediaAsset.company_id == company_id) | (MediaAsset.company_id.is_(None)))
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                raise MediaAssetNotFoundError(f"Media asset {asset_id} not found")
            return _row_to_stored(row)

    async def read_bytes(
        self,
        *,
        tenant_id: uuid.UUID,
        asset_id: uuid.UUID,
        company_id: uuid.UUID | None = None,
    ) -> tuple[StoredMediaAsset, bytes, str | None]:
        """Decrypt and verify ``asset_id`` bytes + optional extracted text under tenant RLS."""
        async with get_tenant_session(tenant_id, company_id) as session:
            stmt = select(MediaAsset).where(
                MediaAsset.id == asset_id,
                MediaAsset.tenant_id == tenant_id,
                MediaAsset.deleted_at.is_(None),
            )
            if company_id is not None:
                stmt = stmt.where((MediaAsset.company_id == company_id) | (MediaAsset.company_id.is_(None)))
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                raise MediaAssetNotFoundError(f"Media asset {asset_id} not found")
            if row.scan_status == "quarantined":
                raise MediaQuarantinedError("Quarantined media asset cannot be read")
            stored = _row_to_stored(row)
            storage_uri = row.storage_uri
            dek_ct = row.dek_ciphertext
            extracted_ct = row.extracted_text_ciphertext

        ciphertext_blob = await self._backend.get_ciphertext(storage_uri)
        dek_envelope = json.loads(await asyncio.to_thread(decrypt_for_tenant, dek_ct))
        aad = _aad_for_asset(tenant_id, asset_id, stored.sha256)
        plaintext = await asyncio.to_thread(_decrypt_blob_with_dek, ciphertext_blob, dek_envelope, aad=aad)

        if hashlib.sha256(plaintext).hexdigest() != stored.sha256:
            raise MediaVaultError("Media asset SHA-256 integrity verification failed")

        extracted_text = (
            await asyncio.to_thread(decrypt_for_tenant, extracted_ct) if extracted_ct else None
        )
        return stored, plaintext, extracted_text

    async def delete_asset(
        self,
        *,
        tenant_id: uuid.UUID,
        asset_id: uuid.UUID,
        company_id: uuid.UUID | None = None,
        purge_ciphertext: bool = False,
    ) -> None:
        """Soft-delete metadata row (retaining ciphertext for audit unless ``purge_ciphertext``)."""
        async with get_tenant_session(tenant_id, company_id) as session:
            stmt = select(MediaAsset).where(
                MediaAsset.id == asset_id,
                MediaAsset.tenant_id == tenant_id,
                MediaAsset.deleted_at.is_(None),
            )
            if company_id is not None:
                stmt = stmt.where(MediaAsset.company_id == company_id)
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                raise MediaAssetNotFoundError(f"Media asset {asset_id} not found")
            storage_uri = row.storage_uri
            row.deleted_at = datetime.now(UTC)
            await session.flush()

        if purge_ciphertext:
            await self._backend.delete_ciphertext(storage_uri)


_default_vault_instance: MediaVault | None = None


def get_media_vault() -> MediaVault:
    """Return the configured MediaVault service."""
    global _default_vault_instance
    if _default_vault_instance is None:
        _default_vault_instance = MediaVault()
    return _default_vault_instance


def set_media_vault_for_tests(vault: MediaVault | None) -> None:
    """Override the singleton MediaVault in unit tests."""
    global _default_vault_instance
    _default_vault_instance = vault
