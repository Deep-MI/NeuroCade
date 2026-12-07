"""Verified image preparation primitives used only by the native bridge."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

from .docker_runtime import detected_docker_host_platform
from .downloads import download_verified_file, sha256_file
from .execution import ProcessObserver, ProgressObserver, run_managed_command
from .protocol import RuntimeImageSpec
from .pull_progress import _DockerPullProgress, _pull_apptainer_image, _pull_docker_image

__all__ = [
    "PreparedImage",
    "clear_platform_resolutions",
    "download_verified_file",
    "is_version_scoped_neurodesk_image",
    "load_image_manifest",
    "load_named_image_manifest",
    "prepare_image",
    "resolve_docker_image_platform",
    "sha256_file",
    "sif_cache_path",
]

_locks_guard = threading.Lock()


_locks: dict[str, threading.Lock] = {}


_GIB = 1024**3


_VERSION_SCOPED_NEURODESK_IMAGE = re.compile(
    r"^vnmd/[A-Za-z0-9][A-Za-z0-9._-]*_[A-Za-z0-9][A-Za-z0-9._-]*:latest$"
)


class PreparedImage(str):
    """A string-compatible prepared reference carrying Docker's resolved platform."""

    platform: str | None

    def __new__(cls, reference: str, platform: str | None = None) -> PreparedImage:
        value = super().__new__(cls, reference)
        value.platform = platform
        return value

    @property
    def reference(self) -> str:
        return str(self)


def _platform_name(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    os_name = str(value.get("os") or "").strip().lower()
    architecture = str(value.get("architecture") or "").strip().lower()
    variant = str(value.get("variant") or "").strip().lower()
    if not os_name or not architecture or os_name == "unknown" or architecture == "unknown":
        return None
    return "/".join(part for part in (os_name, architecture, variant) if part)


def _manifest_platforms(payload: object) -> set[str]:
    platforms: set[str] = set()
    if isinstance(payload, list):
        for value in payload:
            platforms.update(_manifest_platforms(value))
        return platforms
    if not isinstance(payload, dict):
        return platforms
    direct = _platform_name(payload.get("platform"))
    descriptor = payload.get("Descriptor")
    descriptor_platform = _platform_name(descriptor.get("platform")) if isinstance(descriptor, dict) else None
    for candidate in (direct, descriptor_platform):
        if candidate is not None:
            platforms.add(candidate)
    manifests = payload.get("manifests")
    if isinstance(manifests, list):
        for manifest in manifests:
            platforms.update(_manifest_platforms(manifest))
    return platforms


def _platform_manifest_reference(payload: object, reference: str, platform: str) -> str:
    """Resolve only a descriptor belonging to the inspected image and platform."""
    if isinstance(payload, list):
        candidates = payload
    elif isinstance(payload, dict):
        descriptor = payload.get("Descriptor", payload)
        if isinstance(descriptor, dict) and _platform_name(descriptor.get("platform")) == platform:
            digest = descriptor.get("digest")
            if isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                return reference.split("@", 1)[0] + "@" + digest
        candidates = payload.get("manifests", [])
    else:
        return reference
    if isinstance(candidates, list):
        for candidate in candidates:
            resolved = _platform_manifest_reference(candidate, reference, platform)
            if resolved != reference:
                return resolved
    return reference


def resolve_docker_image_platform(reference: str) -> tuple[str, set[str], str]:
    """Prefer the host-native image, with AMD64 as the portable emulation fallback."""
    host = detected_docker_host_platform()
    inspected = run_managed_command(
        ["docker", "manifest", "inspect", "--verbose", reference],
        capture_output=True,
        timeout=60,
    )
    if inspected.returncode != 0:
        detail = (inspected.stderr or inspected.stdout).strip()
        raise RuntimeError(
            f"Could not inspect Docker image platforms for {reference} on detected host {host}"
            + (f": {detail}" if detail else "")
        )
    try:
        payload = json.loads(inspected.stdout)
        supported = _manifest_platforms(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Docker returned invalid platform metadata for {reference} on detected host {host}"
        ) from exc
    # A variant-specific ARM manifest (for example linux/arm64/v8) satisfies
    # the corresponding native architecture request.
    native = next((value for value in sorted(supported) if value == host or value.startswith(host + "/")), None)
    if native is not None:
        return native, supported, _platform_manifest_reference(payload, reference, native)
    amd64 = next(
        (value for value in sorted(supported) if value == "linux/amd64" or value.startswith("linux/amd64/")),
        None,
    )
    if amd64 is not None:
        return amd64, supported, _platform_manifest_reference(payload, reference, amd64)
    rendered = ", ".join(sorted(supported)) or "none reported"
    raise RuntimeError(
        f"Docker image {reference} cannot run on detected host {host}: "
        f"neither a native image nor the linux/amd64 emulation fallback is available. "
        f"Supported image platforms: {rendered}"
    )


# Registry answers to "which platforms does this image offer", kept for the
# bridge's lifetime. Asking takes seconds per run; the answer rarely changes.
_platform_resolutions: dict[str, tuple[str, set[str], str]] = {}


def clear_platform_resolutions() -> None:
    """Forget remembered registry platform answers (tests, or a forced recheck)."""
    with _locks_guard:
        _platform_resolutions.clear()


def _remembered_platform_resolution(reference: str) -> tuple[str, set[str], str]:
    with _locks_guard:
        remembered = _platform_resolutions.get(reference)
    if remembered is not None:
        return remembered
    resolved = resolve_docker_image_platform(reference)
    with _locks_guard:
        _platform_resolutions[reference] = resolved
    return resolved


def _local_docker_platform(reference: str) -> str | None:
    """The platform of a locally stored image, or None when it is not stored."""
    present = run_managed_command(
        ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}{{if .Variant}}/{{.Variant}}{{end}}", reference],
        capture_output=True,
    )
    platform = present.stdout.strip() if present.returncode == 0 else ""
    return platform or None


def _is_native(platform: str, host_platform: str) -> bool:
    return platform == host_platform or platform.startswith(host_platform + "/")


def _storage_preflight() -> dict[str, object]:
    """Return host storage headroom without deleting any Docker data."""
    free = shutil.disk_usage(Path.home()).free
    warning_gib = max(1, int(os.environ.get("NEUROCADE_IMAGE_DISK_WARNING_GIB", "30")))
    minimum_gib = max(1, int(os.environ.get("NEUROCADE_IMAGE_DISK_MINIMUM_GIB", "5")))
    if free < minimum_gib * _GIB:
        raise RuntimeError(
            f"Only {free / _GIB:.1f} GiB of disk space is free; image preparation requires at least "
            f"{minimum_gib} GiB. Free Docker storage and retry."
        )
    warning = (
        f"Only {free / _GIB:.1f} GiB of disk space is free. Large images may fail while extracting."
        if free < warning_gib * _GIB
        else None
    )
    return {
        "disk_free_bytes": free,
        "disk_warning": warning,
        "reclaimable_storage": _docker_reclaimable_summary() if warning else {},
    }


def _docker_reclaimable_summary() -> dict[str, str]:
    """Read Docker's cleanup estimates without pruning any data."""
    try:
        result = run_managed_command(
            ["docker", "system", "df", "--format", "{{json .}}"],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode != 0:
        return {}
    summary: dict[str, str] = {}
    for line in result.stdout.splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        resource_type = str(row.get("Type") or "").strip()
        reclaimable = str(row.get("Reclaimable") or "").strip()
        if resource_type and reclaimable:
            summary[resource_type] = reclaimable
    return summary


def _image_lock(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def sif_cache_path(spec: RuntimeImageSpec, image_dir: Path) -> Path:
    stem = spec.oci_reference.replace("/", "_").replace(":", "_")
    return image_dir / f"{stem}.sif"


def prepare_image(
    spec: RuntimeImageSpec,
    *,
    backend: str,
    image_dir: Path,
    process_observer: ProcessObserver | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    progress_observer: ProgressObserver | None = None,
) -> PreparedImage:
    """Prepare a policy-validated runtime image, serializing concurrent cache misses."""
    if backend == "docker":
        host_platform = detected_docker_host_platform()
        tracker = _DockerPullProgress(spec.oci_reference, progress_observer, metadata={"host_platform": host_platform})
        tracker.publish(phase="waiting")

        def use_stored(platform: str, metadata: dict[str, object] | None = None) -> PreparedImage:
            """Report the stored image as ready and run it on ``platform``."""
            _DockerPullProgress(
                spec.oci_reference,
                progress_observer,
                metadata=metadata or {"host_platform": host_platform, "platform": platform},
            ).publish(phase="ready", progress=1.0, cached=True)
            return PreparedImage(spec.docker_reference, platform)
        with _image_lock(f"docker:{spec.docker_reference}"):
            local_platform = _local_docker_platform(spec.docker_reference)
            # A stored image built for this host is already the best choice, so
            # the registry is not asked at all.
            if local_platform is not None and _is_native(local_platform, host_platform):
                return use_stored(local_platform)
            if progress_observer is not None:
                progress_observer({
                    "kind": "image",
                    "image": spec.oci_reference,
                    "phase": "resolving_platform",
                    "host_platform": host_platform,
                })
            try:
                resolved_platform, supported_platforms, pull_reference = _remembered_platform_resolution(
                    spec.docker_reference
                )
            except RuntimeError:
                # The registry is unreachable or unclear, but a stored copy
                # that ran before (the amd64 fallback) still runs.
                if local_platform != "linux/amd64":
                    raise
                return use_stored(local_platform)
            metadata: dict[str, object] = {
                "host_platform": host_platform,
                "platform": resolved_platform,
                "supported_platforms": sorted(supported_platforms),
            }
            if local_platform != resolved_platform:
                preflight = {**_storage_preflight(), **metadata}
                # Docker can suppress all byte updates when pulling an index with
                # attestations. Fetch the selected manifest first, then register the
                # original tag/index using the now-cached layers for normal execution.
                for reference in dict.fromkeys((pull_reference, spec.docker_reference)):
                    _pull_docker_image(
                        reference,
                        platform=resolved_platform,
                        process_observer=process_observer,
                        progress_observer=progress_observer,
                        metadata={**preflight, "image": spec.oci_reference},
                    )
            else:
                return use_stored(resolved_platform, metadata)
        return PreparedImage(spec.docker_reference, resolved_platform)
    if backend != "apptainer":
        raise ValueError(f"Unsupported runtime backend: {backend}")

    def publish_apptainer(payload: dict[str, object]) -> None:
        if progress_observer is not None:
            progress_observer({"kind": "image", "image": spec.oci_reference, **payload})

    publish_apptainer({"phase": "waiting"})
    image_dir.mkdir(parents=True, exist_ok=True)
    target = sif_cache_path(spec, image_dir)
    with _image_lock(str(target)):
        accepted = {checksum for checksum in (spec.sif_sha256, spec.converted_sif_sha256) if checksum}
        if target.is_file() and (not accepted or sha256_file(target) in accepted):
            publish_apptainer({"phase": "ready", "progress": 1.0, "cached": True})
            return PreparedImage(str(target))
        target.unlink(missing_ok=True)
        if spec.sif_url:
            assert spec.sif_sha256 is not None
            download_verified_file(
                spec.sif_url,
                target,
                expected_sha256=spec.sif_sha256,
                is_cancelled=is_cancelled,
                progress_observer=publish_apptainer,
                label="SIF download",
            )
        else:
            partial = target.with_suffix(".sif.partial")
            partial.unlink(missing_ok=True)
            try:
                _pull_apptainer_image(
                    spec.apptainer_reference,
                    partial,
                    process_observer=process_observer,
                    progress_observer=publish_apptainer,
                )
                if spec.converted_sif_sha256:
                    actual = sha256_file(partial)
                    if actual != spec.converted_sif_sha256:
                        raise RuntimeError(
                            f"Converted SIF checksum mismatch: expected {spec.converted_sif_sha256}, got {actual}"
                        )
                os.replace(partial, target)
            finally:
                partial.unlink(missing_ok=True)
        publish_apptainer({"phase": "ready", "progress": 1.0, "cached": False})
    return PreparedImage(str(target))


def is_version_scoped_neurodesk_image(reference: str) -> bool:
    """Return whether a Neurodesk latest tag is scoped by a versioned repository."""
    return _VERSION_SCOPED_NEURODESK_IMAGE.fullmatch(reference) is not None


def load_named_image_manifest(path: Path) -> dict[str, RuntimeImageSpec]:
    """Load installer-managed images with explicit immutable or version-latest policies."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Tool image manifest was not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Tool image manifest is invalid JSON: {path}: {exc}") from exc
    rows = payload.get("images", payload) if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError("Tool image manifest must contain an images array")

    result: dict[str, RuntimeImageSpec] = {}
    references: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"Tool image manifest entry {index} must be an object")
        image_id = row.get("id")
        if not isinstance(image_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", image_id):
            raise ValueError(f"Tool image manifest entry {index} has an invalid or missing id")
        if image_id in result:
            raise ValueError(f"Tool image manifest contains duplicate id: {image_id}")
        image = row.get("oci_reference") or row.get("image")
        if not isinstance(image, str):
            raise ValueError(f"Tool image manifest entry {image_id} has no image reference")
        update_policy = row.get("update_policy", "immutable")
        if update_policy not in {"immutable", "version_latest"}:
            raise ValueError(f"Tool image manifest entry {image_id} has an unsupported update policy")
        if update_policy == "version_latest":
            if not is_version_scoped_neurodesk_image(image):
                raise ValueError(
                    f"Tool image manifest entry {image_id} must use a version-scoped Neurodesk latest image"
                )
            if any(
                row.get(field)
                for field in (
                    "oci_digest",
                    "sif_url",
                    "direct_url",
                    "sif_sha256",
                    "direct_sha256",
                    "converted_sif_sha256",
                    "sha256",
                )
            ):
                raise ValueError(
                    f"Tool image manifest entry {image_id} cannot combine version_latest with immutable pins"
                )
        try:
            spec = RuntimeImageSpec(
                oci_reference=image,
                oci_digest=row.get("oci_digest"),
                sif_url=row.get("sif_url") or row.get("direct_url"),
                sif_sha256=row.get("sif_sha256") or row.get("direct_sha256"),
                converted_sif_sha256=row.get("converted_sif_sha256") or row.get("sha256"),
            )
        except ValueError as exc:
            raise ValueError(f"Invalid tool image manifest entry {image_id}: {exc}") from exc
        if update_policy == "immutable" and not spec.oci_digest:
            raise ValueError(f"Tool image manifest entry {image_id} is missing its immutable OCI image pin")
        if spec.oci_reference in references:
            raise ValueError(f"Tool image manifest contains duplicate image reference: {spec.oci_reference}")
        references.add(spec.oci_reference)
        result[image_id] = spec
    return result


def load_image_manifest(path: Path) -> list[RuntimeImageSpec]:
    """Load installer-managed image specs in their declared order."""
    return list(load_named_image_manifest(path).values())

