# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Tenant-isolated MediaVault, magic-byte MIME verification, and media normalization."""

from core.media.sniff import SniffedMedia, UnsupportedMediaError, sniff_media
from core.media.vault import (
    MediaAssetNotFoundError,
    MediaQuarantinedError,
    MediaTooLargeError,
    MediaVault,
    StoredMediaAsset,
    get_media_vault,
)

__all__ = [
    "MediaAssetNotFoundError",
    "MediaQuarantinedError",
    "MediaTooLargeError",
    "MediaVault",
    "SniffedMedia",
    "StoredMediaAsset",
    "UnsupportedMediaError",
    "get_media_vault",
    "sniff_media",
]
