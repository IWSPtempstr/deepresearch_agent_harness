"""Content-addressed, path-confined artifact writes."""

import hashlib
import os
import re
import stat
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from deepresearch_agent.harness.errors import AppError, ErrorCode


@dataclass(frozen=True)
class StoredArtifact:
    artifact_id: str
    relative_path: str
    mime_type: str
    size_bytes: int
    sha256: str
    content_proof_version: str | None = None

    @property
    def artifact_sha256(self) -> str:
        """Protocol name for the verified digest; ``sha256`` remains compatible."""
        return self.sha256


class ArtifactStore:
    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _resolve(self, relative_path: str | Path) -> Path:
        candidate = (self.root / relative_path).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise AppError(ErrorCode.ARTIFACT_PATH_INVALID, "Artifact 路径超出允许根目录") from exc
        return candidate

    @staticmethod
    def _validate_sha256(value: str) -> str:
        if not isinstance(value, str) or re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 摘要必须是 64 位十六进制 SHA-256")
        return value.lower()

    def _immutable_target(self, relative_path: str | Path) -> Path:
        path = Path(relative_path)
        if path.is_absolute() or path.name in ("", "..") or "\0" in os.fspath(path):
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 相对路径无效")
        try:
            return self._resolve(path.parent) / path.name
        except (OSError, ValueError, RuntimeError) as exc:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 相对路径无效") from exc

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        if not hasattr(os, "O_DIRECTORY"):
            raise NotImplementedError("directory sync is unavailable")
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    @contextmanager
    def _open_published_file(target: Path) -> Iterator[BinaryIO]:
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_NONBLOCK"):
            raise NotImplementedError("safe artifact file open is unavailable")
        descriptor = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 必须是普通文件")
            with os.fdopen(descriptor, "rb", closefd=False) as handle:
                yield handle
        finally:
            os.close(descriptor)

    def _sync_root_chain(self) -> None:
        if not self.root.is_dir():
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 根目录不存在")
        try:
            self._fsync_directory(self.root)
            for ancestor in self.root.parents:
                self._fsync_directory(ancestor)
        except (OSError, NotImplementedError) as exc:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 根目录耐久化失败") from exc

    def write_immutable_bytes(
        self,
        relative_path: str | Path,
        content: bytes,
        *,
        sha256: str,
        mime_type: str = "application/octet-stream",
        content_proof_version: str | None = None,
    ) -> StoredArtifact:
        """Publish durably and return the full file SHA-256 and canonical default ID.

        The controlled Tavily caller generates ``tavily_v1`` proof metadata and
        supplies its version here. The store carries the version and verifies the
        file bytes. ``StoredArtifact.sha256`` is the caller's ``artifact_sha256``.
        """
        self._sync_root_chain()
        digest = self._validate_sha256(sha256)
        if hashlib.sha256(content).hexdigest() != digest:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 内容与摘要不一致")
        target = self._immutable_target(relative_path)
        canonical_path = target.relative_to(self.root).as_posix()
        artifact_id = "art_" + hashlib.sha256(os.fsencode(f"{canonical_path}:{digest}")).hexdigest()[:32]
        temporary_path = None
        try:
            directory = self.root
            for part in target.parent.relative_to(self.root).parts:
                child = directory / part
                child.mkdir(exist_ok=True)
                # If another writer made the entry, it may still need to sync its parent.
                self._fsync_directory(directory)
                directory = child

            with tempfile.NamedTemporaryFile(prefix=".artifact-", dir=target.parent, delete=False) as handle:
                temporary_path = Path(handle.name)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())

            try:
                if not hasattr(os, "link"):
                    raise NotImplementedError("hard-link publication is unavailable")
                os.link(temporary_path, target)
            except FileExistsError:
                temporary_path.unlink()
                temporary_path = None
                with self._open_published_file(target) as handle:
                    if handle.read() != content:
                        raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 同路径内容冲突")
                    os.fsync(handle.fileno())
            else:
                temporary_path.unlink()
                temporary_path = None

            while directory != self.root:
                self._fsync_directory(directory)
                directory = directory.parent
            self._fsync_directory(self.root)
        except (OSError, NotImplementedError) as exc:
            raise AppError(
                ErrorCode.ARTIFACT_INTEGRITY_FAILED,
                "Artifact 发布或同步失败",
                details={"relative_path": canonical_path},
            ) from exc
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass
        return StoredArtifact(artifact_id, canonical_path, mime_type, len(content), digest, content_proof_version)

    def read_strict(self, relative_path: str | Path, expected_sha256: str) -> bytes:
        """Read only when the registered SHA-256 is present, valid, and exact."""
        digest = self._validate_sha256(expected_sha256)
        target = self._immutable_target(relative_path)
        try:
            with self._open_published_file(target) as handle:
                content = handle.read()
        except (OSError, NotImplementedError) as exc:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 内容校验失败：无法读取文件") from exc
        if hashlib.sha256(content).hexdigest() != digest:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 内容校验失败：文件与登记摘要不一致")
        return content

    def write_bytes(self, relative_path: str | Path, content: bytes, *, mime_type: str = "application/octet-stream") -> StoredArtifact:
        target = self._resolve(relative_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        file_descriptor, temporary_name = tempfile.mkstemp(prefix=".artifact-", dir=str(target.parent))
        try:
            with os.fdopen(file_descriptor, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, target)
        except Exception:
            if os.path.exists(temporary_name):
                os.unlink(temporary_name)
            raise
        digest = hashlib.sha256(content).hexdigest()
        return StoredArtifact(
            artifact_id=f"art_{uuid.uuid4().hex}",
            relative_path=target.relative_to(self.root).as_posix(),
            mime_type=mime_type,
            size_bytes=len(content),
            sha256=digest,
        )

    def write_text(self, relative_path: str | Path, content: str, *, mime_type: str = "text/plain; charset=utf-8") -> StoredArtifact:
        return self.write_bytes(relative_path, content.encode("utf-8"), mime_type=mime_type)

    def verify(self, relative_path: str | Path, expected_sha256: str) -> bool:
        target = self._resolve(relative_path)
        if not target.is_file():
            return False
        return hashlib.sha256(target.read_bytes()).hexdigest() == expected_sha256

    def read_verified(self, relative_path: str | Path, expected_sha256: str) -> bytes:
        """读取并校验内容摘要；缺失或被篡改即抛 ARTIFACT_INTEGRITY_FAILED。

        用于「依据历史内容做后续动作」的路径（如报告章节改写的基线读取）：
        基线被篡改时宁可失败也不能盲目替换。expected_sha256 为空时视为
        未登记摘要，直接放行读取（兼容无记录的调用方）。
        """
        try:
            content = self.read_bytes(relative_path)
        except OSError as exc:
            raise AppError(
                ErrorCode.ARTIFACT_INTEGRITY_FAILED,
                "Artifact 内容校验失败：文件缺失",
                details={"relative_path": str(relative_path)},
            ) from exc
        if expected_sha256 and hashlib.sha256(content).hexdigest() != expected_sha256:
            raise AppError(
                ErrorCode.ARTIFACT_INTEGRITY_FAILED,
                "Artifact 内容校验失败：文件与登记摘要不一致",
                details={"relative_path": str(relative_path)},
            )
        return content

    def read_bytes(self, relative_path: str | Path) -> bytes:
        return self._resolve(relative_path).read_bytes()
