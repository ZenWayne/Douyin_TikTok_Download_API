"""Static SKILL.md YAML frontmatter, path security, and ZIP bundle validator.

Aligned with ``video_maker/backend/app/services/skill_validator.py`` so every
director skill draft exported from Workflow Lab passes ``video_maker`` import
checks without modification:
- Strict slug format ``^[a-z0-9]+(-[a-z0-9]+)*$`` (length 1..64, excluding reserved slugs)
- Required root ``SKILL.md`` with YAML frontmatter containing non-empty ``name`` and ``description``
- Safe POSIX relative paths (no ``..``, leading ``/``, backslashes, drive letters, dotfiles, NUL bytes)
- Directory and extension whitelists, file count cap, per-file and total byte ceilings
- Deterministic ``<slug>/...`` ZIP archive builder guarded by full static validation
"""

from __future__ import annotations

import hashlib
import io
import posixpath
import re
import zipfile
from collections.abc import Sequence
from typing import Final

import yaml
from pydantic import BaseModel, Field

SLUG_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
RESERVED_SLUGS: Final[frozenset[str]] = frozenset({"public", "system", "import", "validate"})
SLUG_MAX_LEN: Final[int] = 64
TITLE_MAX_LEN: Final[int] = 120
DESCRIPTION_MAX_LEN: Final[int] = 1024
CATEGORY_MAX_LEN: Final[int] = 40
MAX_PATH_DEPTH: Final[int] = 3
MAX_PATH_LEN: Final[int] = 256

MAX_FILES_PER_SKILL: Final[int] = 30
MAX_FILE_BYTES: Final[int] = 256 * 1024  # 256 KiB
MAX_BUNDLE_BYTES: Final[int] = 2 * 1024 * 1024  # 2 MiB

ALLOWED_SUBDIRS: Final[frozenset[str]] = frozenset({"references", "scripts", "templates"})
ALLOWED_ROOT_EXTENSIONS: Final[frozenset[str]] = frozenset({".md"})
ALLOWED_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".md", ".txt", ".json", ".yaml", ".yml", ".py", ".mjs", ".js", ".ts", ".sh", ".csv"}
)

_ZIP_FIXED_DATE_TIME: Final[tuple[int, int, int, int, int, int]] = (2026, 1, 1, 0, 0, 0)


class SkillValidationIssue(BaseModel):
    """Single structured validation issue discovered in a skill draft."""

    code: str = Field(description="Stable machine-readable validation issue code.")
    field: str = Field(description="Logical field or section that failed validation.")
    message: str = Field(description="Human-readable English diagnostic message.")
    line: int | None = Field(default=None, description="1-based line number when applicable.")
    path: str | None = Field(default=None, description="Relative file path when applicable.")


class SkillValidationError(ValueError):
    """Raised when a skill bundle fails static validation."""

    def __init__(
        self,
        code: str,
        message: str,
        issues: list[SkillValidationIssue] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.issues = issues or [SkillValidationIssue(code=code, field="skill", message=message)]


class SkillFileInput(BaseModel):
    """One relative text file submitted as part of a skill draft."""

    path: str = Field(description="Relative POSIX path inside the skill bundle (e.g. SKILL.md).")
    content: str = Field(description="UTF-8 text content of the file.")


class ValidatedSkillFile(BaseModel):
    """Normalized and validated file entry inside a skill bundle."""

    relative_path: str = Field(description="Validated relative POSIX path.")
    content_text: str = Field(description="Validated UTF-8 text content.")
    size_bytes: int = Field(ge=0, description="UTF-8 encoded byte length.")
    sha256: str = Field(description="SHA-256 hex digest of the UTF-8 encoded content.")


class ParsedSkillFrontmatter(BaseModel):
    """Parsed and validated YAML frontmatter from ``SKILL.md``."""

    name: str
    description: str
    title: str
    category: str
    body: str
    raw_frontmatter: dict[str, object] = Field(default_factory=dict)


class ValidatedSkillBundle(BaseModel):
    """Immutable validated skill bundle ready for persistence or ZIP export."""

    slug: str
    title: str
    description: str
    category: str
    files: list[ValidatedSkillFile]
    total_bytes: int
    content_sha256: str


class SkillValidationReport(BaseModel):
    """Structured static validation report returned for drafts and live edits."""

    valid: bool = Field(description="True when all static checks pass with zero issues.")
    slug: str | None = Field(default=None, description="Validated skill slug when available.")
    title: str | None = Field(default=None, description="Resolved skill title when available.")
    description: str | None = Field(
        default=None,
        description="Resolved skill description when available.",
    )
    category: str | None = Field(
        default=None, description="Resolved skill category when available."
    )
    file_count: int = Field(default=0, ge=0, description="Number of files evaluated.")
    total_bytes: int = Field(default=0, ge=0, description="Total UTF-8 byte size across all files.")
    content_sha256: str | None = Field(
        default=None,
        description="Deterministic bundle SHA-256 when valid.",
    )
    issues: list[SkillValidationIssue] = Field(
        default_factory=list,
        description="All static validation errors found in the bundle.",
    )


def validate_slug(slug: str) -> str:
    """Validate and normalize a skill slug against ``video_maker`` rules."""
    cleaned = (slug or "").strip()
    if not cleaned or len(cleaned) > SLUG_MAX_LEN or not SLUG_RE.match(cleaned):
        raise SkillValidationError(
            "invalid_slug",
            "slug must match ^[a-z0-9]+(-[a-z0-9]+)*$ and be at most 64 characters",
            [
                SkillValidationIssue(
                    code="invalid_slug",
                    field="slug",
                    message="slug must match ^[a-z0-9]+(-[a-z0-9]+)*$ and be at most 64 characters",
                )
            ],
        )
    if cleaned in RESERVED_SLUGS:
        raise SkillValidationError(
            "invalid_slug",
            f"slug '{cleaned}' is reserved and cannot be used",
            [
                SkillValidationIssue(
                    code="invalid_slug",
                    field="slug",
                    message=f"slug '{cleaned}' is reserved and cannot be used",
                )
            ],
        )
    return cleaned


def validate_relative_path(raw_path: str) -> str:
    """Validate a POSIX relative file path inside a skill bundle."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise SkillValidationError(
            "invalid_file_path",
            "file path must not be empty",
            [
                SkillValidationIssue(
                    code="invalid_file_path",
                    field="files",
                    message="file path must not be empty",
                )
            ],
        )
    if "\x00" in raw_path:
        raise SkillValidationError(
            "invalid_file_path",
            "file path must not contain NUL bytes",
            [
                SkillValidationIssue(
                    code="invalid_file_path",
                    field="files",
                    message="file path must not contain NUL bytes",
                    path=raw_path,
                )
            ],
        )
    if "\\" in raw_path:
        raise SkillValidationError(
            "invalid_file_path",
            f"backslashes are not allowed in file path: {raw_path}",
            [
                SkillValidationIssue(
                    code="invalid_file_path",
                    field="files",
                    message="backslashes are not allowed in file path",
                    path=raw_path,
                )
            ],
        )
    if raw_path.startswith("/") or re.match(r"^[a-zA-Z]:", raw_path):
        raise SkillValidationError(
            "invalid_file_path",
            f"absolute paths are not allowed: {raw_path}",
            [
                SkillValidationIssue(
                    code="invalid_file_path",
                    field="files",
                    message="absolute paths are not allowed",
                    path=raw_path,
                )
            ],
        )

    parts = raw_path.split("/")
    for seg in parts:
        if not seg or seg in (".", ".."):
            raise SkillValidationError(
                "path_traversal",
                f"illegal path traversal or empty segment: {raw_path}",
                [
                    SkillValidationIssue(
                        code="path_traversal",
                        field="files",
                        message="illegal path traversal or empty segment",
                        path=raw_path,
                    )
                ],
            )
        if seg.startswith("."):
            raise SkillValidationError(
                "invalid_file_path",
                f"hidden files or directories are not allowed: {raw_path}",
                [
                    SkillValidationIssue(
                        code="invalid_file_path",
                        field="files",
                        message="hidden files or directories are not allowed",
                        path=raw_path,
                    )
                ],
            )

    if len(parts) > MAX_PATH_DEPTH:
        raise SkillValidationError(
            "invalid_file_path",
            f"file path depth cannot exceed {MAX_PATH_DEPTH} levels: {raw_path}",
            [
                SkillValidationIssue(
                    code="invalid_file_path",
                    field="files",
                    message=f"file path depth cannot exceed {MAX_PATH_DEPTH} levels",
                    path=raw_path,
                )
            ],
        )

    normalized = posixpath.normpath(raw_path)
    if normalized != raw_path or normalized.startswith("..") or normalized.startswith("/"):
        raise SkillValidationError(
            "path_traversal",
            f"unnormalized or traversing path detected: {raw_path}",
            [
                SkillValidationIssue(
                    code="path_traversal",
                    field="files",
                    message="unnormalized or traversing path detected",
                    path=raw_path,
                )
            ],
        )

    ext = posixpath.splitext(parts[-1])[1].lower()
    if len(parts) == 1:
        if normalized != "SKILL.md" and ext not in ALLOWED_ROOT_EXTENSIONS:
            raise SkillValidationError(
                "disallowed_file_type",
                f"root directory only allows SKILL.md or .md files, got: {normalized}",
                [
                    SkillValidationIssue(
                        code="disallowed_file_type",
                        field="files",
                        message="root directory only allows SKILL.md or .md files",
                        path=normalized,
                    )
                ],
            )
    else:
        if parts[0] not in ALLOWED_SUBDIRS:
            raise SkillValidationError(
                "disallowed_directory",
                f"attachments must live under references/, scripts/, or templates/, got: {parts[0]}/",
                [
                    SkillValidationIssue(
                        code="disallowed_directory",
                        field="files",
                        message="disallowed attachment subdirectory",
                        path=normalized,
                    )
                ],
            )
        if ext not in ALLOWED_EXTENSIONS:
            allowed_list = ", ".join(sorted(ALLOWED_EXTENSIONS))
            raise SkillValidationError(
                "disallowed_file_type",
                f"unsupported file extension '{ext or '(none)'}' (allowed: {allowed_list})",
                [
                    SkillValidationIssue(
                        code="disallowed_file_type",
                        field="files",
                        message=f"unsupported file extension '{ext or '(none)'}'",
                        path=normalized,
                    )
                ],
            )

    if len(normalized) > MAX_PATH_LEN:
        raise SkillValidationError(
            "invalid_file_path",
            f"file path length cannot exceed {MAX_PATH_LEN} characters",
            [
                SkillValidationIssue(
                    code="invalid_file_path",
                    field="files",
                    message=f"file path length cannot exceed {MAX_PATH_LEN} characters",
                    path=normalized,
                )
            ],
        )

    return normalized


def parse_and_validate_skill_md(
    content: str,
    *,
    expected_slug: str | None = None,
    fallback_title: str | None = None,
    fallback_category: str | None = None,
) -> ParsedSkillFrontmatter:
    """Parse and validate ``SKILL.md`` YAML frontmatter and Markdown body."""
    if not isinstance(content, str) or not content.strip():
        raise SkillValidationError(
            "invalid_frontmatter",
            "SKILL.md content must not be empty",
            [
                SkillValidationIssue(
                    code="invalid_frontmatter",
                    field="SKILL.md",
                    message="SKILL.md content must not be empty",
                    line=1,
                    path="SKILL.md",
                )
            ],
        )

    normalized = content.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        raise SkillValidationError(
            "invalid_frontmatter",
            "SKILL.md must begin with a YAML frontmatter delimiter (---)",
            [
                SkillValidationIssue(
                    code="invalid_frontmatter",
                    field="frontmatter",
                    message="missing opening YAML frontmatter delimiter (---)",
                    line=1,
                    path="SKILL.md",
                )
            ],
        )

    end_idx = normalized.find("\n---\n", 4)
    if end_idx == -1:
        if normalized.endswith("\n---"):
            end_idx = len(normalized) - 4
            body = ""
        else:
            raise SkillValidationError(
                "invalid_frontmatter",
                "SKILL.md YAML frontmatter is missing its closing delimiter (---)",
                [
                    SkillValidationIssue(
                        code="invalid_frontmatter",
                        field="frontmatter",
                        message="missing closing YAML frontmatter delimiter (---)",
                        line=2,
                        path="SKILL.md",
                    )
                ],
            )
    else:
        body = normalized[end_idx + 5 :]

    front_raw = normalized[4:end_idx]
    try:
        meta = yaml.safe_load(front_raw)
    except yaml.YAMLError as exc:
        line_no: int | None = None
        mark = getattr(exc, "problem_mark", None)
        if mark is not None and isinstance(getattr(mark, "line", None), int):
            line_no = mark.line + 2
        raise SkillValidationError(
            "invalid_frontmatter",
            f"YAML frontmatter syntax error: {exc}",
            [
                SkillValidationIssue(
                    code="invalid_frontmatter",
                    field="frontmatter",
                    message=f"YAML frontmatter syntax error: {exc}",
                    line=line_no,
                    path="SKILL.md",
                )
            ],
        ) from exc

    if not isinstance(meta, dict):
        raise SkillValidationError(
            "invalid_frontmatter",
            "YAML frontmatter must be a key-value mapping",
            [
                SkillValidationIssue(
                    code="invalid_frontmatter",
                    field="frontmatter",
                    message="YAML frontmatter must be a key-value mapping",
                    line=2,
                    path="SKILL.md",
                )
            ],
        )

    issues: list[SkillValidationIssue] = []

    raw_name = meta.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        issues.append(
            SkillValidationIssue(
                code="invalid_frontmatter",
                field="name",
                message="frontmatter must provide a non-empty 'name'",
                path="SKILL.md",
            )
        )
        slug = ""
    else:
        slug = raw_name.strip()
        if len(slug) > SLUG_MAX_LEN or not SLUG_RE.match(slug):
            issues.append(
                SkillValidationIssue(
                    code="invalid_slug",
                    field="name",
                    message="frontmatter 'name' must match ^[a-z0-9]+(-[a-z0-9]+)*$ and be <= 64 chars",
                    path="SKILL.md",
                )
            )
        elif slug in RESERVED_SLUGS:
            issues.append(
                SkillValidationIssue(
                    code="invalid_slug",
                    field="name",
                    message=f"frontmatter 'name' ({slug!r}) is a reserved slug",
                    path="SKILL.md",
                )
            )
        if expected_slug is not None and slug != expected_slug:
            issues.append(
                SkillValidationIssue(
                    code="slug_mismatch",
                    field="name",
                    message=(
                        f"frontmatter 'name' ({slug!r}) must match expected slug ({expected_slug!r})"
                    ),
                    path="SKILL.md",
                )
            )

    raw_desc = meta.get("description")
    if not isinstance(raw_desc, str) or not raw_desc.strip():
        issues.append(
            SkillValidationIssue(
                code="invalid_frontmatter",
                field="description",
                message="frontmatter must provide a non-empty 'description'",
                path="SKILL.md",
            )
        )
        description = ""
    else:
        description = raw_desc.strip()
        if len(description) > DESCRIPTION_MAX_LEN:
            issues.append(
                SkillValidationIssue(
                    code="invalid_frontmatter",
                    field="description",
                    message=f"description length cannot exceed {DESCRIPTION_MAX_LEN} characters",
                    path="SKILL.md",
                )
            )

    raw_title = meta.get("title")
    if raw_title is not None and (
        not isinstance(raw_title, str) or len(raw_title.strip()) > TITLE_MAX_LEN
    ):
        issues.append(
            SkillValidationIssue(
                code="invalid_frontmatter",
                field="title",
                message=f"title must be a string with at most {TITLE_MAX_LEN} characters",
                path="SKILL.md",
            )
        )
    title = (
        raw_title.strip()
        if isinstance(raw_title, str) and raw_title.strip()
        else (fallback_title.strip() if fallback_title and fallback_title.strip() else slug)
    )
    if len(title) > TITLE_MAX_LEN:
        issues.append(
            SkillValidationIssue(
                code="invalid_frontmatter",
                field="title",
                message=f"title length cannot exceed {TITLE_MAX_LEN} characters",
                path="SKILL.md",
            )
        )

    raw_category = meta.get("category")
    if raw_category is not None and (
        not isinstance(raw_category, str) or len(raw_category.strip()) > CATEGORY_MAX_LEN
    ):
        issues.append(
            SkillValidationIssue(
                code="invalid_frontmatter",
                field="category",
                message=f"category must be a string with at most {CATEGORY_MAX_LEN} characters",
                path="SKILL.md",
            )
        )
    category = (
        raw_category.strip()
        if isinstance(raw_category, str) and raw_category.strip()
        else (
            fallback_category.strip()
            if fallback_category and fallback_category.strip()
            else "custom"
        )
    )

    if issues:
        raise SkillValidationError(issues[0].code, issues[0].message, issues)

    return ParsedSkillFrontmatter(
        name=slug,
        description=description,
        title=title,
        category=category,
        body=body.strip(),
        raw_frontmatter={str(k): v for k, v in meta.items()},
    )


def compute_bundle_sha256(files: Sequence[ValidatedSkillFile]) -> str:
    """Compute a deterministic SHA-256 digest over sorted (path, sha256) entries."""
    digest = hashlib.sha256()
    for item in sorted(files, key=lambda f: f.relative_path):
        digest.update(item.relative_path.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(item.sha256.encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def evaluate_skill_files(
    files: Sequence[SkillFileInput],
    *,
    expected_slug: str | None = None,
    fallback_title: str | None = None,
    fallback_category: str | None = None,
    max_files: int = MAX_FILES_PER_SKILL,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES,
) -> tuple[SkillValidationReport, ValidatedSkillBundle | None]:
    """Evaluate all static validation rules and collect every issue found."""
    issues: list[SkillValidationIssue] = []
    normalized_expected_slug: str | None = None
    if expected_slug is not None:
        try:
            normalized_expected_slug = validate_slug(expected_slug)
        except SkillValidationError as exc:
            issues.extend(exc.issues)

    if not files:
        issues.append(
            SkillValidationIssue(
                code="missing_skill_md",
                field="files",
                message="skill bundle must include at least SKILL.md",
                path="SKILL.md",
            )
        )
        return (
            SkillValidationReport(valid=False, file_count=0, total_bytes=0, issues=issues),
            None,
        )

    if len(files) > max_files:
        issues.append(
            SkillValidationIssue(
                code="too_many_files",
                field="files",
                message=f"skill bundle cannot exceed {max_files} files",
            )
        )

    seen_paths: set[str] = set()
    validated_files: list[ValidatedSkillFile] = []
    total_bytes = 0
    skill_md_text: str | None = None
    bundle_limit_reported = False

    for entry in files:
        try:
            rel_path = validate_relative_path(entry.path)
        except SkillValidationError as exc:
            issues.extend(exc.issues)
            continue

        if rel_path in seen_paths:
            issues.append(
                SkillValidationIssue(
                    code="duplicate_file_path",
                    field="files",
                    message=f"duplicate file path: {rel_path}",
                    path=rel_path,
                )
            )
            continue
        seen_paths.add(rel_path)

        if not isinstance(entry.content, str):
            issues.append(
                SkillValidationIssue(
                    code="invalid_file_content",
                    field="files",
                    message=f"file content must be UTF-8 text: {rel_path}",
                    path=rel_path,
                )
            )
            continue
        if "\x00" in entry.content:
            issues.append(
                SkillValidationIssue(
                    code="binary_content_rejected",
                    field="files",
                    message=f"NUL byte detected; only plain UTF-8 text is allowed: {rel_path}",
                    path=rel_path,
                )
            )
            continue

        try:
            encoded = entry.content.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            issues.append(
                SkillValidationIssue(
                    code="binary_content_rejected",
                    field="files",
                    message=f"file content is not valid UTF-8 text: {rel_path}",
                    path=rel_path,
                )
            )
            continue

        size_bytes = len(encoded)
        total_bytes += size_bytes
        if size_bytes > max_file_bytes:
            issues.append(
                SkillValidationIssue(
                    code="file_too_large",
                    field="files",
                    message=(
                        f"file '{rel_path}' exceeds per-file limit ({max_file_bytes // 1024} KiB)"
                    ),
                    path=rel_path,
                )
            )
        if total_bytes > max_bundle_bytes and not bundle_limit_reported:
            bundle_limit_reported = True
            issues.append(
                SkillValidationIssue(
                    code="skill_bundle_too_large",
                    field="files",
                    message=(
                        f"total skill bundle size exceeds limit "
                        f"({max_bundle_bytes // (1024 * 1024)} MiB)"
                    ),
                )
            )

        file_sha = hashlib.sha256(encoded).hexdigest()
        validated_files.append(
            ValidatedSkillFile(
                relative_path=rel_path,
                content_text=entry.content,
                size_bytes=size_bytes,
                sha256=file_sha,
            )
        )
        if rel_path == "SKILL.md":
            skill_md_text = entry.content

    parsed_frontmatter: ParsedSkillFrontmatter | None = None
    if skill_md_text is None:
        issues.append(
            SkillValidationIssue(
                code="missing_skill_md",
                field="files",
                message="skill bundle root must contain SKILL.md",
                path="SKILL.md",
            )
        )
    else:
        try:
            parsed_frontmatter = parse_and_validate_skill_md(
                skill_md_text,
                expected_slug=normalized_expected_slug,
                fallback_title=fallback_title,
                fallback_category=fallback_category,
            )
        except SkillValidationError as exc:
            issues.extend(exc.issues)

    if issues or parsed_frontmatter is None:
        return (
            SkillValidationReport(
                valid=False,
                slug=parsed_frontmatter.name if parsed_frontmatter else normalized_expected_slug,
                title=parsed_frontmatter.title if parsed_frontmatter else fallback_title,
                description=parsed_frontmatter.description if parsed_frontmatter else None,
                category=parsed_frontmatter.category if parsed_frontmatter else fallback_category,
                file_count=len(files),
                total_bytes=total_bytes,
                content_sha256=None,
                issues=issues,
            ),
            None,
        )

    validated_files.sort(key=lambda f: f.relative_path)
    bundle_sha = compute_bundle_sha256(validated_files)
    bundle = ValidatedSkillBundle(
        slug=parsed_frontmatter.name,
        title=parsed_frontmatter.title,
        description=parsed_frontmatter.description,
        category=parsed_frontmatter.category,
        files=validated_files,
        total_bytes=total_bytes,
        content_sha256=bundle_sha,
    )
    report = SkillValidationReport(
        valid=True,
        slug=bundle.slug,
        title=bundle.title,
        description=bundle.description,
        category=bundle.category,
        file_count=len(validated_files),
        total_bytes=total_bytes,
        content_sha256=bundle_sha,
        issues=[],
    )
    return report, bundle


def validate_skill_files(
    files: Sequence[SkillFileInput],
    *,
    expected_slug: str | None = None,
    fallback_title: str | None = None,
    fallback_category: str | None = None,
    max_files: int = MAX_FILES_PER_SKILL,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES,
) -> ValidatedSkillBundle:
    """Validate a skill bundle and raise :class:`SkillValidationError` on any failure."""
    report, bundle = evaluate_skill_files(
        files,
        expected_slug=expected_slug,
        fallback_title=fallback_title,
        fallback_category=fallback_category,
        max_files=max_files,
        max_file_bytes=max_file_bytes,
        max_bundle_bytes=max_bundle_bytes,
    )
    if not report.valid or bundle is None:
        primary = (
            report.issues[0]
            if report.issues
            else SkillValidationIssue(
                code="invalid_skill_bundle",
                field="files",
                message="skill bundle validation failed",
            )
        )
        raise SkillValidationError(primary.code, primary.message, report.issues)
    return bundle


def build_skill_zip_bytes(
    files: Sequence[SkillFileInput],
    *,
    expected_slug: str | None = None,
) -> tuple[ValidatedSkillBundle, bytes]:
    """Validate a skill bundle and pack it into a deterministic ``<slug>/...`` ZIP archive."""
    bundle = validate_skill_files(files, expected_slug=expected_slug)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for entry in bundle.files:
            arcname = f"{bundle.slug}/{entry.relative_path}"
            info = zipfile.ZipInfo(filename=arcname, date_time=_ZIP_FIXED_DATE_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            # Regular file with 0644 permissions (no symlinks).
            info.external_attr = 0o100644 << 16
            zf.writestr(info, entry.content_text.encode("utf-8"))
    return bundle, buffer.getvalue()


__all__ = [
    "ALLOWED_EXTENSIONS",
    "ALLOWED_ROOT_EXTENSIONS",
    "ALLOWED_SUBDIRS",
    "CATEGORY_MAX_LEN",
    "DESCRIPTION_MAX_LEN",
    "MAX_BUNDLE_BYTES",
    "MAX_FILES_PER_SKILL",
    "MAX_FILE_BYTES",
    "MAX_PATH_DEPTH",
    "MAX_PATH_LEN",
    "RESERVED_SLUGS",
    "SLUG_MAX_LEN",
    "SLUG_RE",
    "TITLE_MAX_LEN",
    "ParsedSkillFrontmatter",
    "SkillFileInput",
    "SkillValidationError",
    "SkillValidationIssue",
    "SkillValidationReport",
    "ValidatedSkillBundle",
    "ValidatedSkillFile",
    "build_skill_zip_bytes",
    "compute_bundle_sha256",
    "evaluate_skill_files",
    "parse_and_validate_skill_md",
    "validate_relative_path",
    "validate_skill_files",
    "validate_slug",
]
