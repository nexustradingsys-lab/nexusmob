import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from app.automation.run_manager import APPROVED_SOP_V6_SHA256


SOP_ID = "nexus_institutional_equity_trading_desk"
SOP_VERSION = "6.0"
CONTEXT_SCHEMA_VERSION = "nexus_sop_context_v1"
DEFAULT_CONTEXT_DIRECTORY = (
    Path(__file__).resolve().parents[2] / "docs" / "sop" / "v6.0" / "stages"
)


class Stage(StrEnum):
    STAGE_0 = "STAGE_0"
    STAGE_1 = "STAGE_1"
    STAGE_2 = "STAGE_2"


RESOURCE_FILES = {
    "GLOBAL": "global_safety.json",
    Stage.STAGE_0: "stage0.json",
    Stage.STAGE_1: "stage1.json",
    Stage.STAGE_2: "stage2.json",
}

TRUSTED_RESOURCE_SHA256 = {
    "global_safety.json": "1f288c519d6fb90946dd9d67afe7f187b135ef165448c8da6b15ae123ad616c7",
    "stage0.json": "c86f2062d64b13cb6cce25388d54479d4ac753213ea84eb45c86a1d2c6927bbd",
    "stage1.json": "e1f012a5c450c0cc033e63ffb19a38635b974fa4608f980016617ec79610d538",
    "stage2.json": "64cdee320220bc9f8720dbb0f1abdb5bbd4eea032cc45e19106940345a3816c1",
}


class SopContextError(RuntimeError):
    pass


@dataclass(frozen=True)
class SopReference:
    section: str
    pdf_pages: tuple[int, ...]


@dataclass(frozen=True)
class _SopResource:
    context_id: str
    context_version: str
    stage: str
    references: tuple[SopReference, ...]
    instructions: str
    source_gaps: tuple[str, ...]
    implementation_guardrails: tuple[str, ...]


@dataclass(frozen=True)
class StageSopContext:
    stage: Stage
    context_id: str
    context_version: str
    sop_id: str
    sop_version: str
    sop_sha256: str
    global_references: tuple[SopReference, ...]
    stage_references: tuple[SopReference, ...]
    global_safety_rules: str
    instructions: str
    source_gaps: tuple[str, ...]
    implementation_guardrails: tuple[str, ...]

    def render(self) -> str:
        references = "; ".join(
            f"{reference.section} (PDF pp. {', '.join(map(str, reference.pdf_pages))})"
            for reference in self.stage_references
        )
        global_references = "; ".join(
            f"{reference.section} (PDF pp. {', '.join(map(str, reference.pdf_pages))})"
            for reference in self.global_references
        )
        parts = [
            f"GLOBAL SAFETY — SOP {self.sop_version}; {global_references}",
            self.global_safety_rules,
            (
                f"{self.stage.value} — SOP {self.sop_version}; "
                f"SHA-256 {self.sop_sha256}; {references}"
            ),
            self.instructions,
        ]
        if self.source_gaps:
            parts.extend(
                [
                    "SOURCE GAPS — NOT SOP RULES",
                    *self.source_gaps,
                ]
            )
        if self.implementation_guardrails:
            parts.extend(
                [
                    "IMPLEMENTATION GUARDRAILS — NOT SOP EXCERPTS",
                    *self.implementation_guardrails,
                ]
            )
        return "\n\n".join(parts)


class SopContextProvider:
    def __init__(
        self,
        *,
        sop_sha256: str = APPROVED_SOP_V6_SHA256,
    ) -> None:
        if sop_sha256.lower() != APPROVED_SOP_V6_SHA256.lower():
            raise SopContextError("SOP context checksum does not match approved SOP v6.0.")
        self._resources_directory = DEFAULT_CONTEXT_DIRECTORY
        self._sop_sha256 = sop_sha256.lower()
        for resource_key in ("GLOBAL", *Stage):
            self._load_resource(resource_key)

    def _load_resource(self, resource_key: str | Stage) -> _SopResource:
        filename = RESOURCE_FILES[resource_key]
        path = self._resources_directory / filename
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise SopContextError(
                f"Required SOP context resource is unavailable: {filename}."
            ) from exc

        digest = hashlib.sha256(content).hexdigest()
        if digest != TRUSTED_RESOURCE_SHA256[filename]:
            raise SopContextError(
                f"SOP context resource checksum validation failed: {filename}."
            )
        try:
            data = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SopContextError(
                f"SOP context resource is invalid: {filename}."
            ) from exc

        if not isinstance(data, dict):
            raise SopContextError(f"SOP context resource is invalid: {filename}.")
        expected_fields = {
            "schema_version",
            "context_id",
            "context_version",
            "stage",
            "source_sop",
            "references",
            "instructions",
            "source_gaps",
            "implementation_guardrails",
        }
        if set(data) != expected_fields:
            raise SopContextError(f"SOP context resource schema is invalid: {filename}.")

        expected_stage = str(resource_key)
        source_sop = data["source_sop"]
        if (
            data["schema_version"] != CONTEXT_SCHEMA_VERSION
            or data["stage"] != expected_stage
            or not isinstance(data["context_id"], str)
            or not data["context_id"]
            or not isinstance(data["context_version"], str)
            or not data["context_version"]
            or not isinstance(source_sop, dict)
            or source_sop
            != {
                "sop_id": SOP_ID,
                "version": SOP_VERSION,
                "sha256": APPROVED_SOP_V6_SHA256,
            }
            or not isinstance(data["instructions"], str)
            or not data["instructions"]
        ):
            raise SopContextError(f"SOP context resource provenance is invalid: {filename}.")

        return _SopResource(
            context_id=data["context_id"],
            context_version=data["context_version"],
            stage=data["stage"],
            references=self._parse_references(data["references"], filename),
            instructions=data["instructions"],
            source_gaps=self._parse_text_list(data["source_gaps"], filename),
            implementation_guardrails=self._parse_text_list(
                data["implementation_guardrails"], filename
            ),
        )

    @staticmethod
    def _parse_references(value: Any, filename: str) -> tuple[SopReference, ...]:
        if not isinstance(value, list) or not value:
            raise SopContextError(f"SOP context references are invalid: {filename}.")
        references: list[SopReference] = []
        for item in value:
            if (
                not isinstance(item, dict)
                or set(item) != {"section", "pdf_pages"}
                or not isinstance(item["section"], str)
                or not item["section"]
                or not isinstance(item["pdf_pages"], list)
                or not item["pdf_pages"]
                or any(type(page) is not int or page < 1 for page in item["pdf_pages"])
            ):
                raise SopContextError(f"SOP context references are invalid: {filename}.")
            references.append(
                SopReference(
                    section=item["section"],
                    pdf_pages=tuple(item["pdf_pages"]),
                )
            )
        return tuple(references)

    @staticmethod
    def _parse_text_list(value: Any, filename: str) -> tuple[str, ...]:
        if not isinstance(value, list) or any(
            not isinstance(item, str) or not item for item in value
        ):
            raise SopContextError(f"SOP context metadata is invalid: {filename}.")
        return tuple(value)

    def get_context(self, stage: Stage) -> StageSopContext:
        if not isinstance(stage, Stage):
            raise SopContextError("An explicit supported SOP analysis stage is required.")
        global_resource = self._load_resource("GLOBAL")
        resource = self._load_resource(stage)
        return StageSopContext(
            stage=stage,
            context_id=resource.context_id,
            context_version=resource.context_version,
            sop_id=SOP_ID,
            sop_version=SOP_VERSION,
            sop_sha256=self._sop_sha256,
            global_references=global_resource.references,
            stage_references=resource.references,
            global_safety_rules=global_resource.instructions,
            instructions=resource.instructions,
            source_gaps=resource.source_gaps,
            implementation_guardrails=resource.implementation_guardrails,
        )
