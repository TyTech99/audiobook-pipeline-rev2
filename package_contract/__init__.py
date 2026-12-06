"""Book-package contract package (issue #126, POR hc-0/hc-1).

See package_contract.contract for the implementation and module docstring.
"""

from .contract import (
    ARTIFACT_LOGICAL_NAMES,
    DEFAULT_QUALITY_PROFILE,
    MANIFEST_VERSION,
    QUALITY_PROFILES,
    SUPPORTED_MANIFEST_VERSIONS,
    Violation,
    build_manifest,
    cross_reference_errors,
    pronunciation_errors,
    validate_package_dir,
    validate_package_files,
)

__all__ = [
    "ARTIFACT_LOGICAL_NAMES",
    "DEFAULT_QUALITY_PROFILE",
    "MANIFEST_VERSION",
    "QUALITY_PROFILES",
    "SUPPORTED_MANIFEST_VERSIONS",
    "Violation",
    "build_manifest",
    "cross_reference_errors",
    "pronunciation_errors",
    "validate_package_dir",
    "validate_package_files",
]