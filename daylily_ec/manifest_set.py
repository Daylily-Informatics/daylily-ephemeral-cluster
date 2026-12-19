"""Provider-neutral validation and evidence for DayOA single-JSON inputs.

This module deliberately has no AWS, HTTP, metadata-service, or identity-service
dependencies.  DYEC transports identifiers supplied by an operator; it never
creates, resolves, or rewrites them.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence


MANIFEST_NAMES = (
    "specimens.tsv",
    "samples.tsv",
    "libraries.tsv",
    "sequencing_inputs.tsv",
    "analysis_units.tsv",
    "analysis_unit_inputs.tsv",
)
INPUTS_SCHEMA = "dayoa.analysis_inputs.v1"
INPUT_COLLECTIONS = ("runs", "sources", *(name.removesuffix(".tsv") for name in MANIFEST_NAMES))
INPUTS_FILENAME = "controller_analysis_units_inputs.json"
SOURCE_LOCATION_TARGET_FIELDS = {
    "runs": frozenset({
        "RUN_DIR", "SOURCE_S3_URI", "SEQUENCING_DATA_S3_URI", "SAMPLE_SHEET", "OUTPUT_ROOT",
    }),
    "sequencing_inputs": frozenset({
        "SOURCE_DATASET_URI", "ILMN_R1_PATH", "ILMN_R2_PATH", "PACBIO_R1_PATH",
        "PACBIO_R2_PATH", "ONT_R1_PATH", "ONT_R2_PATH", "UG_R1_PATH", "UG_R2_PATH",
        "ONT_BAM", "ONT_CRAM", "ROCHE_BAM", "ULTIMA_CRAM", "PB_BAM", "SR_VCF_PATH", "LR_VCF_PATH",
    }),
}
SOURCE_LOCATION_FIELDS = frozenset({
    *SOURCE_LOCATION_TARGET_FIELDS["runs"], *SOURCE_LOCATION_TARGET_FIELDS["sequencing_inputs"],
    "S3_URI", "URI", "FSX_PATH", "PATH", "WORKFLOW_PATH", "STAGED_FSX_PATH", "STAGED_S3_URI",
})
REQUIRED_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "specimens.tsv": ("SPECIMEN_ID", "SUBJECT_EUID"),
    "samples.tsv": ("SAMPLEID", "SPECIMEN_ID"),
    "libraries.tsv": ("LIBRARY_ID", "SAMPLEID"),
    "sequencing_inputs.tsv": (
        "SEQUENCING_INPUT_UID",
        "LIBRARY_ID",
        "MODALITY",
        "LAYOUT",
    ),
    "analysis_units.tsv": ("ANALYSIS_UNIT_UID", "SAMPLEID"),
    "analysis_unit_inputs.tsv": (
        "ANALYSIS_UNIT_UID",
        "SEQUENCING_INPUT_UID",
        "ROLE",
        "INPUT_ORDINAL",
    ),
}
PRIMARY_KEYS: Mapping[str, tuple[str, ...]] = {
    "specimens.tsv": ("SPECIMEN_ID",),
    "samples.tsv": ("SAMPLEID",),
    "libraries.tsv": ("LIBRARY_ID",),
    "sequencing_inputs.tsv": ("SEQUENCING_INPUT_UID",),
    "analysis_units.tsv": ("ANALYSIS_UNIT_UID",),
    "analysis_unit_inputs.tsv": ("ANALYSIS_UNIT_UID", "INPUT_ORDINAL"),
}
EUID_FIELDS: Mapping[str, tuple[str, ...]] = {
    "specimens.tsv": ("SPECIMEN_EUID",),
    "samples.tsv": ("SAMPLE_EUID",),
    "libraries.tsv": ("LIBRARY_EUID",),
    "sequencing_inputs.tsv": (
        "POOL_TUBE_EUID",
        "SEQUENCING_RUN_EUID",
        "SOURCE_ARTIFACT_EUID",
    ),
    "analysis_units.tsv": ("ANALYSIS_UNIT_EUID", "DELIVERY_EUID"),
    "analysis_unit_inputs.tsv": (),
}
TEST_EUID_PREFIX = "Z-"
BLANK_VALUES = {"", "na", "none", "null"}
PHYSICAL_LIBRARY_PROVENANCE = "physical_library"
ULTIMA_NATIVE_PROVENANCE = "ultima_native_run_sample"
DERIVED_DATASET_PROVENANCE = "derived_sample_dataset"
GIAB_REFERENCE_PREPARATION_TARGET = "prepare_giab_sku5x_inputs"
DIRECT_SAMPLE_PROVENANCE = frozenset({ULTIMA_NATIVE_PROVENANCE, DERIVED_DATASET_PROVENANCE})
SOURCE_PROVENANCE_KINDS = frozenset(
    {PHYSICAL_LIBRARY_PROVENANCE, *DIRECT_SAMPLE_PROVENANCE}
)
INPUT_BUNDLES: Mapping[str, tuple[str, tuple[str, ...]]] = {
    "ILMN_FASTQ": ("sr", ("ILMN_R1_PATH", "ILMN_R2_PATH")),
    "UG_FASTQ": ("sr", ("UG_R1_PATH", "UG_R2_PATH")),
    "ONT_FASTQ": ("lr", ("ONT_R1_PATH", "ONT_R2_PATH")),
    "PACBIO_FASTQ": ("lr", ("PACBIO_R1_PATH", "PACBIO_R2_PATH")),
    "ROCHE_BAM": ("sr", ("ROCHE_BAM",)),
    "ONT_BAM": ("lr", ("ONT_BAM",)),
    "PB_BAM": ("lr", ("PB_BAM",)),
    "ONT_CRAM": ("lr", ("ONT_CRAM",)),
    "ULTIMA_CRAM": ("sr", ("ULTIMA_CRAM",)),
    "SR_VCF": ("sr", ("SR_VCF_PATH",)),
    "LR_VCF": ("lr", ("LR_VCF_PATH",)),
}
LAYOUT_BUNDLES: Mapping[str, frozenset[str]] = {
    "paired_fastq": frozenset(
        {"ILMN_FASTQ", "UG_FASTQ", "ONT_FASTQ", "PACBIO_FASTQ"}
    ),
    "single_fastq": frozenset(
        {"ILMN_FASTQ", "UG_FASTQ", "ONT_FASTQ", "PACBIO_FASTQ"}
    ),
    "aligned_bam": frozenset({"ROCHE_BAM", "ONT_BAM", "PB_BAM"}),
    "aligned_cram": frozenset({"ONT_CRAM", "ULTIMA_CRAM"}),
    "vcf": frozenset({"SR_VCF", "LR_VCF"}),
}


class ManifestSetError(ValueError):
    """Raised when an analysis input document is incomplete or inconsistent."""


@dataclass(frozen=True)
class AnalysisInputs:
    """One validated document and its in-memory scientific record projection.

    Table-shaped row keys are internal scientific interfaces, never filenames to
    open or materialize. The document is the sole staged input and proof binding.
    """

    path: Path
    document: Mapping[str, Any]
    columns: Mapping[str, tuple[str, ...]]
    rows: Mapping[str, tuple[dict[str, str], ...]]
    records: Mapping[str, tuple[dict[str, str], ...]]
    sha256: str

    @property
    def root(self) -> Path:
        return self.path.parent

    @property
    def paths(self) -> Mapping[str, Path]:
        return {INPUTS_FILENAME: self.path}

    @property
    def hashes(self) -> Mapping[str, str]:
        return {INPUTS_FILENAME: self.sha256}

    @property
    def kind(self) -> str:
        return self.document["kind"]

    @property
    def settings(self) -> Mapping[str, Any]:
        return self.document["settings"]

    @property
    def resolved_sources(self) -> tuple[dict[str, str], ...]:
        return self.records["sources"]

    @property
    def provenance(self) -> Mapping[str, Any]:
        return self.document["provenance"]


# Scientific projection type; this name does not enable a legacy file interface.
ManifestSet = AnalysisInputs


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ManifestSetError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _record_value(value: Any, *, collection: str, field: str) -> str:
    if value is None:
        return ""
    if isinstance(value, (str, bool, int, float)):
        return str(value)
    raise ManifestSetError(f"{collection}.{field} must be a JSON scalar")


def _location_pointer_parts(pointer: str) -> tuple[str, int, str]:
    if not isinstance(pointer, str) or not pointer.startswith("#/"):
        raise ManifestSetError("source location references must be local JSON pointers")
    encoded = pointer[2:].split("/")
    if len(encoded) != 3 or any(re.search(r"~(?![01])", part) for part in encoded):
        raise ManifestSetError("source location pointer must identify one canonical record field")
    collection, index, field = [part.replace("~1", "/").replace("~0", "~") for part in encoded]
    if collection not in SOURCE_LOCATION_TARGET_FIELDS or field not in SOURCE_LOCATION_TARGET_FIELDS[collection]:
        raise ManifestSetError("source references may target only canonical run or sequencing-input locations")
    if not re.fullmatch(r"0|[1-9][0-9]*", index):
        raise ManifestSetError("source location reference requires a canonical nonnegative record index")
    return collection, int(index), field


def resolve_analysis_location_reference(document: Mapping[str, Any], pointer: str) -> str:
    """Resolve an approved local source-location reference without following chains."""

    collection, index, field = _location_pointer_parts(pointer)
    records = document.get(collection)
    if not isinstance(records, list) or index >= len(records) or not isinstance(records[index], dict):
        raise ManifestSetError(f"source location reference has no canonical record: {pointer}")
    value = records[index].get(field)
    if not isinstance(value, str):
        raise ManifestSetError(f"source location reference must target a direct scalar string: {pointer}")
    return value


def apply_analysis_location_references(
    document: Mapping[str, Any], bindings: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Apply explicit, identity/role-proven source projections conservatively.

    Callers supply bindings only after the source record's run, artifact and read
    role identify the canonical target. This function never searches by value or
    merges occurrences. Ambiguous declarations, unequal values and existing
    operator references remain unchanged. Issued receipts are copied verbatim.
    """

    result = copy.deepcopy(document)
    grouped: dict[tuple[int, str], list[str]] = defaultdict(list)
    for binding in bindings:
        index, field, pointer = (
            binding.get("source_index"), binding.get("source_field"), binding.get("target_pointer"),
        )
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise ManifestSetError("source location binding requires a nonnegative source_index")
        if not isinstance(field, str) or field not in SOURCE_LOCATION_FIELDS:
            raise ManifestSetError("source location binding cannot replace an identity or scientific value")
        _location_pointer_parts(pointer)
        grouped[(index, field)].append(pointer)
    sources = result.get("sources")
    if not isinstance(sources, list):
        raise ManifestSetError("source location consolidation requires a sources array")
    for (index, field), pointers in grouped.items():
        if index >= len(sources) or not isinstance(sources[index], dict):
            raise ManifestSetError("source location binding references a missing source occurrence")
        if len(pointers) != 1:
            continue
        value = sources[index].get(field)
        if not isinstance(value, str) or not value:
            continue
        pointer = pointers[0]
        target = resolve_analysis_location_reference(result, pointer)
        if value == target:
            sources[index][field] = {"$ref": pointer}
    return result


def declared_source_location_bindings(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Find only explicitly joined producer locations, never equal-value matches.

    A run location needs its source ID/PREFIX_SOURCE_ID or RUNID relationship.
    A read location needs SEQUENCING_INPUT_UID and the same role-bearing field.
    Ambiguous or missing relationships retain the source's original scalar value.
    """

    bindings: list[dict[str, Any]] = []
    runs = document["runs"]
    inputs = document["sequencing_inputs"]
    for source_index, source in enumerate(document["sources"]):
        input_uid = source.get("SEQUENCING_INPUT_UID")
        if isinstance(input_uid, str) and input_uid:
            matches = [(index, row) for index, row in enumerate(inputs) if row.get("SEQUENCING_INPUT_UID") == input_uid]
            if len(matches) != 1:
                continue
            index, row = matches[0]
            if any(source.get(key) not in (None, "", row.get(key)) for key in ("RUNID", "MODALITY", "SEQ_VENDOR", "SEQ_PLATFORM", "LAYOUT", "SOURCE_ARTIFACT_EUID", "SOURCE_DATASET_ID")):
                continue
            for field in SOURCE_LOCATION_TARGET_FIELDS["sequencing_inputs"]:
                if isinstance(source.get(field), str) and source[field] == row.get(field) and source[field]:
                    bindings.append({"source_index": source_index, "source_field": field, "target_pointer": f"#/sequencing_inputs/{index}/{field}"})
            continue
        source_id, run_id = source.get("SOURCE_ID"), source.get("RUNID")
        matches = []
        for index, run in enumerate(runs):
            source_join = isinstance(source_id, str) and bool(source_id) and run.get("PREFIX_SOURCE_ID") == source_id
            run_join = isinstance(run_id, str) and bool(run_id) and run.get("RUNID") == run_id
            if not (source_join or run_join):
                continue
            if run_id and run.get("RUNID") != run_id:
                continue
            if source.get("PLATFORM") and run.get("PLATFORM") != source["PLATFORM"]:
                continue
            matches.append((index, run))
        if len(matches) != 1:
            continue
        index, run = matches[0]
        for field in SOURCE_LOCATION_TARGET_FIELDS["runs"]:
            source_fields = (field, "S3_URI", "URI") if field == "SOURCE_S3_URI" else (field,)
            for source_field in source_fields:
                if isinstance(source.get(source_field), str) and source[source_field] == run.get(field) and source[source_field]:
                    bindings.append({"source_index": source_index, "source_field": source_field, "target_pointer": f"#/runs/{index}/{field}"})
    return bindings


def analysis_inputs_document(
    rows: Mapping[str, Sequence[Mapping[str, Any]]], *,
    kind: str = "analysis",
    settings: Mapping[str, Any] | None = None,
    provenance: Mapping[str, Any] | None = None,
    runs: Sequence[Mapping[str, Any]] = (),
    sources: Sequence[Mapping[str, Any]] = (),
    columns: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Construct the current document from explicitly supplied producer records."""

    return {
        "schema_version": INPUTS_SCHEMA,
        "kind": kind,
        "runs": [dict(row) for row in runs],
        "sources": [dict(row) for row in sources],
        **{
            name.removesuffix(".tsv"): [
                {**dict.fromkeys((columns or {}).get(name, ()), ""), **dict(row)}
                for row in rows[name]
            ]
            for name in MANIFEST_NAMES
        },
        "settings": dict(settings or {}),
        "provenance": dict(provenance or {}),
    }


def source_context_records(
    records: Sequence[Mapping[str, Any]], *, identity_fields: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Project declared upstream source scalars without fabricating identities.

    Callers retain the complete source record, including nested evidence, in
    provenance. This projection makes the supplied run/source context visible.
    """

    names = {"run_id": "RUNID", "uri": "S3_URI", **dict(identity_fields or {})}
    projected = []
    for row in records:
        result: dict[str, Any] = {}
        for key, value in row.items():
            if value is not None and not isinstance(value, (str, bool, int, float)):
                continue
            field = names.get(key, key.upper())
            if field in result:
                raise ManifestSetError(
                    f"source context fields collide at {field!r}; explicit column mapping is required"
                )
            result[field] = value
        projected.append(result)
    return projected


def write_analysis_inputs(
    path: str | Path,
    rows: Mapping[str, Sequence[Mapping[str, Any]]],
    **context: Any,
) -> Path:
    destination = Path(path).expanduser().resolve()
    document = analysis_inputs_document(rows, **context)
    document = apply_analysis_location_references(document, declared_source_location_bindings(document))
    atomic_json(destination, document)
    return destination


def _key(row: Mapping[str, str], fields: Sequence[str]) -> tuple[str, ...]:
    return tuple(row.get(field, "") for field in fields)


def _require_keys(name: str, rows: Sequence[Mapping[str, str]]) -> None:
    fields = PRIMARY_KEYS[name]
    values = [_key(row, fields) for row in rows]
    if any(any(not value or value != value.strip() for value in key) for key in values):
        raise ManifestSetError(f"{name} has a blank or whitespace-modified key for {fields}")
    if len(values) != len(set(values)):
        raise ManifestSetError(f"{name} has duplicate key values for {fields}")


def _require_fk(
    *, name: str, rows: Sequence[Mapping[str, str]], field: str, parents: set[str]
) -> None:
    missing = sorted({row[field] for row in rows} - parents)
    if missing:
        raise ManifestSetError(f"{name} has orphan {field} value(s): {missing}")


def _nonblank_manifest_value(value: str) -> bool:
    """Match DayOA's case-insensitive manifest blank-sentinel contract."""

    return value.lower() not in BLANK_VALUES


def _source_provenance_kind(row: Mapping[str, str]) -> str:
    """Keep physical-library linkage strict unless native provenance is explicit."""

    supplied = row.get("SOURCE_PROVENANCE_KIND", "")
    if supplied == "":
        return PHYSICAL_LIBRARY_PROVENANCE
    if supplied not in SOURCE_PROVENANCE_KINDS:
        raise ManifestSetError(
            f"sequencing input {row['SEQUENCING_INPUT_UID']!r} "
            "SOURCE_PROVENANCE_KIND must be physical_library or "
            "ultima_native_run_sample or derived_sample_dataset"
        )
    return supplied


def _input_sample_id(
    row: Mapping[str, str], libraries: Mapping[str, Mapping[str, str]]
) -> str:
    if _source_provenance_kind(row) in DIRECT_SAMPLE_PROVENANCE:
        return row["SAMPLEID"]
    return libraries[row["LIBRARY_ID"]]["SAMPLEID"]


def _validate_sequencing_input(row: Mapping[str, str], *, allow_reference_ont_fastq: bool = False) -> None:
    """Require one exact source bundle whose modality and layout are explicit."""

    uid = row["SEQUENCING_INPUT_UID"]
    modality = row["MODALITY"]
    layout = row["LAYOUT"]
    if modality not in {"sr", "lr"}:
        raise ManifestSetError(
            f"sequencing input {uid!r} MODALITY must be exactly sr or lr"
        )
    if layout not in LAYOUT_BUNDLES:
        raise ManifestSetError(
            f"sequencing input {uid!r} LAYOUT must be one of "
            + ", ".join(LAYOUT_BUNDLES)
        )

    populated: list[str] = []
    for bundle, (_, fields) in INPUT_BUNDLES.items():
        primary = row.get(fields[0], "")
        primary_populated = _nonblank_manifest_value(primary)
        if primary_populated:
            if primary != primary.strip():
                raise ManifestSetError(
                    f"sequencing input {uid!r} has whitespace-modified {fields[0]}"
                )
            populated.append(bundle)
        for secondary in fields[1:]:
            value = row.get(secondary, "")
            secondary_populated = _nonblank_manifest_value(value)
            if secondary_populated and not primary_populated:
                raise ManifestSetError(
                    f"sequencing input {uid!r} sets {secondary} without {fields[0]}"
                )
            if secondary_populated and value != value.strip():
                raise ManifestSetError(
                    f"sequencing input {uid!r} has whitespace-modified {secondary}"
                )
    if len(populated) != 1:
        raise ManifestSetError(
            f"sequencing input {uid!r} must populate exactly one source bundle; "
            f"found {populated}"
        )
    bundle = populated[0]
    dataset_fields = ("SOURCE_DATASET_ID", "SOURCE_DATASET_URI", "SOURCE_DATASET_SHA256")
    if _source_provenance_kind(row) != DERIVED_DATASET_PROVENANCE and any(row.get(field, "") for field in dataset_fields):
        raise ManifestSetError(f"sequencing input {uid!r} dataset fields require derived_sample_dataset provenance")
    expected_modality, fields = INPUT_BUNDLES[bundle]
    if modality != expected_modality:
        raise ManifestSetError(
            f"sequencing input {uid!r} MODALITY {modality!r} conflicts with {bundle}"
        )
    if bundle not in LAYOUT_BUNDLES[layout]:
        raise ManifestSetError(
            f"sequencing input {uid!r} LAYOUT {layout!r} conflicts with {bundle}"
        )
    if _source_provenance_kind(row) == DERIVED_DATASET_PROVENANCE:
        for field in ("LIBRARY_ID", "NATIVE_POOL_ID"):
            if row.get(field, "") != "":
                raise ManifestSetError(f"sequencing input {uid!r} derived provenance requires empty {field}")
        for field in ("SAMPLEID", "SOURCE_DATASET_ID"):
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", row.get(field, "")) is None:
                raise ManifestSetError(f"sequencing input {uid!r} requires exact {field}")
        if re.fullmatch(r"s3://[^/\s]+/[^\s]+", row.get("SOURCE_DATASET_URI", "")) is None:
            raise ManifestSetError(f"sequencing input {uid!r} requires an exact S3 provenance object URI")
        if re.fullmatch(r"[0-9a-f]{64}", row.get("SOURCE_DATASET_SHA256", "")) is None:
            raise ManifestSetError(f"sequencing input {uid!r} requires the provenance object's SHA256")
        expected_vendor = {"ILMN_FASTQ": "ILMN", "ONT_CRAM": "ONT", "ULTIMA_CRAM": "ULTIMA"}.get(bundle)
        if bundle == "ONT_FASTQ" and allow_reference_ont_fastq:
            if (
                layout != "single_fastq"
                or not _nonblank_manifest_value(row.get("SEQUENCING_RUN_EUID", ""))
                or row.get("SOURCE_ARTIFACT_EUID") != row["SOURCE_DATASET_ID"]
            ):
                raise ManifestSetError(
                    f"sequencing input {uid!r} requires one original ONT read file, its run and its source prefix"
                )
            expected_vendor = "ONT"
        if expected_vendor is None:
            raise ManifestSetError(f"sequencing input {uid!r} derived input must be ILMN FASTQ, ONT CRAM or Ultima CRAM")
        if row.get("SEQ_VENDOR") != expected_vendor:
            raise ManifestSetError(f"sequencing input {uid!r} {bundle} requires SEQ_VENDOR={expected_vendor}")
        if bundle == "ONT_CRAM" and row.get("ONT_CRAM_ALIGNER") != "ont":
            raise ManifestSetError(f"sequencing input {uid!r} derived ONT CRAM requires ONT_CRAM_ALIGNER=ont")
        if bundle == "ULTIMA_CRAM" and row.get("ULTIMA_CRAM_ALIGNER") != "ug":
            raise ManifestSetError(f"sequencing input {uid!r} derived Ultima CRAM requires ULTIMA_CRAM_ALIGNER=ug")
    elif _source_provenance_kind(row) == ULTIMA_NATIVE_PROVENANCE:
        if (
            row.get("SEQ_VENDOR") != "ULTIMA"
            or modality != "sr"
            or layout != "aligned_cram"
            or bundle != "ULTIMA_CRAM"
            or row.get("ULTIMA_CRAM_ALIGNER") != "ug"
        ):
            raise ManifestSetError(
                f"sequencing input {uid!r} ultima_native_run_sample requires "
                "SEQ_VENDOR=ULTIMA, MODALITY=sr, LAYOUT=aligned_cram, "
                "ULTIMA_CRAM, and ULTIMA_CRAM_ALIGNER=ug"
            )
        if row["LIBRARY_ID"] != "":
            raise ManifestSetError(
                f"sequencing input {uid!r} native LIBRARY_ID must be genuinely blank"
            )
        for field in ("SAMPLEID", "RUNID", "NATIVE_POOL_ID"):
            value = row.get(field, "")
            if not _nonblank_manifest_value(value) or value != value.strip():
                raise ManifestSetError(
                    f"sequencing input {uid!r} native provenance requires a "
                    f"nonblank, unmodified {field}"
                )
    else:
        for field in ("SAMPLEID", "NATIVE_POOL_ID"):
            if row.get(field, "") != "":
                raise ManifestSetError(
                    f"sequencing input {uid!r} physical_library provenance "
                    f"requires a genuinely blank {field}; its sample is resolved "
                    "through LIBRARY_ID"
                )
    if bundle.endswith("_FASTQ"):
        has_r2 = _nonblank_manifest_value(row.get(fields[1], ""))
        expected_layout = "paired_fastq" if has_r2 else "single_fastq"
        if layout != expected_layout:
            raise ManifestSetError(
                f"sequencing input {uid!r} LAYOUT must be {expected_layout} for {bundle}"
            )


def load_analysis_inputs(path: str | Path) -> AnalysisInputs:
    """Load the sole JSON input contract without filesystem or TSV alternatives."""

    input_path = Path(path).expanduser().resolve()
    if not input_path.is_file() or input_path.suffix.lower() != ".json":
        raise ManifestSetError(
            f"inputs must be one explicit JSON file, not a TSV or directory: {input_path}"
        )
    raw = input_path.read_bytes()
    try:
        document = json.loads(raw, object_pairs_hook=_unique_json_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestSetError(f"invalid inputs JSON {input_path}: {exc}") from exc
    required = {"schema_version", "kind", *INPUT_COLLECTIONS, "settings", "provenance"}
    if not isinstance(document, dict) or set(document) != required:
        raise ManifestSetError(
            "inputs JSON must contain exactly schema_version, kind, all record "
            "collections, settings and provenance"
        )
    if document["schema_version"] != INPUTS_SCHEMA:
        raise ManifestSetError(f"inputs schema_version must be {INPUTS_SCHEMA}")
    if document["kind"] not in {"analysis", "run_qc"}:
        raise ManifestSetError("inputs kind must be analysis or run_qc")
    for name in ("settings", "provenance"):
        if not isinstance(document[name], dict):
            raise ManifestSetError(f"inputs {name} must be an object")
    normalized: dict[str, tuple[dict[str, str], ...]] = {}
    columns: dict[str, tuple[str, ...]] = {}
    rows: dict[str, tuple[dict[str, str], ...]] = {}
    for collection in INPUT_COLLECTIONS:
        if not isinstance(document[collection], list):
            raise ManifestSetError(f"inputs {collection} must be an array of records")
        records = []
        for index, row in enumerate(document[collection]):
            if not isinstance(row, dict) or any(
                not key or key != key.upper() or key != key.strip() for key in row
            ):
                raise ManifestSetError(
                    f"{collection}[{index}] must be an object with uppercase field names"
                )
            normalized_row = {}
            for key, value in row.items():
                if collection == "sources" and isinstance(value, dict):
                    if set(value) != {"$ref"} or key not in SOURCE_LOCATION_FIELDS:
                        raise ManifestSetError("source metadata objects must be one approved location $ref")
                    value = resolve_analysis_location_reference(document, value["$ref"])
                normalized_row[key] = _record_value(value, collection=collection, field=key)
            records.append(normalized_row)
        normalized[collection] = tuple(records)
    for name in MANIFEST_NAMES:
        collection = name.removesuffix(".tsv")
        rows[name] = normalized[collection]
        columns[name] = tuple(dict.fromkeys(field for row in rows[name] for field in row))
    result = AnalysisInputs(
        path=input_path, document=document, rows=rows, columns=columns, records=normalized,
        sha256=hashlib.sha256(raw).hexdigest(),
    )
    if document["kind"] == "run_qc":
        if any(rows.values()):
            raise ManifestSetError("run_qc inputs must have empty scientific collections")
        if not normalized["runs"]:
            raise ManifestSetError("run_qc inputs requires at least one declared run")
        run_keys = []
        for run in normalized["runs"]:
            for field in ("RUNID", "PLATFORM"):
                if not run.get(field, "").strip():
                    raise ManifestSetError(f"run_qc runs requires {field}")
            if not run.get("RUN_DIR", "").strip() and not run.get("SOURCE_S3_URI", "").strip():
                raise ManifestSetError("run_qc runs requires RUN_DIR or SOURCE_S3_URI")
            run_keys.append(run["RUNID"])
        if len(run_keys) != len(set(run_keys)):
            raise ManifestSetError("run_qc runs contains duplicate RUNID")
        return result
    for name in MANIFEST_NAMES:
        manifest_rows = rows[name]
        if not manifest_rows and name != "libraries.tsv":
            raise ManifestSetError(f"{name.removesuffix('.tsv')} has no records")
        for row in manifest_rows:
            for field in REQUIRED_COLUMNS[name]:
                if (
                    name == "sequencing_inputs.tsv"
                    and field == "LIBRARY_ID"
                    and _source_provenance_kind(row) in DIRECT_SAMPLE_PROVENANCE
                ):
                    continue
                if not row.get(field, "") or row[field] != row[field].strip():
                    raise ManifestSetError(f"{name} has blank or whitespace-modified {field}")
        _require_keys(name, manifest_rows)
        if name == "specimens.tsv" and any(
            row["SUBJECT_EUID"].lower() in BLANK_VALUES for row in manifest_rows
        ):
            raise ManifestSetError("specimens requires an explicitly declared nonblank SUBJECT_EUID")

    specimens = rows["specimens.tsv"]
    samples = rows["samples.tsv"]
    libraries = rows["libraries.tsv"]
    inputs = rows["sequencing_inputs.tsv"]
    units = rows["analysis_units.tsv"]
    links = rows["analysis_unit_inputs.tsv"]
    specimen_ids = {row["SPECIMEN_ID"] for row in specimens}
    sample_ids = {row["SAMPLEID"] for row in samples}
    library_ids = {row["LIBRARY_ID"] for row in libraries}
    input_ids = {row["SEQUENCING_INPUT_UID"] for row in inputs}
    unit_ids = {row["ANALYSIS_UNIT_UID"] for row in units}
    physical_inputs = [
        row for row in inputs
        if _source_provenance_kind(row) == PHYSICAL_LIBRARY_PROVENANCE
    ]
    native_inputs = [
        row for row in inputs
        if _source_provenance_kind(row) in DIRECT_SAMPLE_PROVENANCE
    ]
    if not libraries and physical_inputs:
        raise ManifestSetError(
            "libraries.tsv may be header-only only when every sequencing input "
            "explicitly uses direct sample provenance"
        )
    provenance = result.provenance
    allow_reference_ont_fastq = (
        provenance.get("permitted_target") == GIAB_REFERENCE_PREPARATION_TARGET
        and provenance.get("purpose") == "engineering_exercise"
        and provenance.get("historical_reference_only") is True
    )
    for source in inputs:
        _validate_sequencing_input(source, allow_reference_ont_fastq=allow_reference_ont_fastq)
    _require_fk(name="samples.tsv", rows=samples, field="SPECIMEN_ID", parents=specimen_ids)
    _require_fk(name="libraries.tsv", rows=libraries, field="SAMPLEID", parents=sample_ids)
    _require_fk(
        name="sequencing_inputs.tsv", rows=physical_inputs,
        field="LIBRARY_ID", parents=library_ids
    )
    _require_fk(
        name="sequencing_inputs.tsv", rows=native_inputs,
        field="SAMPLEID", parents=sample_ids
    )
    _require_fk(name="analysis_units.tsv", rows=units, field="SAMPLEID", parents=sample_ids)
    _require_fk(
        name="analysis_unit_inputs.tsv",
        rows=links,
        field="ANALYSIS_UNIT_UID",
        parents=unit_ids,
    )
    _require_fk(
        name="analysis_unit_inputs.tsv",
        rows=links,
        field="SEQUENCING_INPUT_UID",
        parents=input_ids,
    )
    link_pairs = {
        (row["ANALYSIS_UNIT_UID"], row["SEQUENCING_INPUT_UID"]) for row in links
    }
    if len(link_pairs) != len(links):
        raise ManifestSetError("analysis_unit_inputs.tsv repeats an analysis/input pair")

    input_by_id = {row["SEQUENCING_INPUT_UID"]: row for row in inputs}
    library_by_id = {row["LIBRARY_ID"]: row for row in libraries}
    unit_by_id = {row["ANALYSIS_UNIT_UID"]: row for row in units}
    links_by_unit: dict[str, list[Mapping[str, str]]] = defaultdict(list)
    for link in links:
        if link["ROLE"] not in {"sr", "lr"}:
            raise ManifestSetError("analysis_unit_inputs.tsv ROLE must be sr or lr")
        try:
            ordinal = int(link["INPUT_ORDINAL"])
        except ValueError as exc:
            raise ManifestSetError("INPUT_ORDINAL must be a canonical positive integer") from exc
        if ordinal < 1 or str(ordinal) != link["INPUT_ORDINAL"]:
            raise ManifestSetError("INPUT_ORDINAL must be a canonical positive integer")
        source = input_by_id[link["SEQUENCING_INPUT_UID"]]
        if link["ROLE"] != source["MODALITY"]:
            raise ManifestSetError(
                "analysis_unit_inputs.tsv ROLE must equal the selected input MODALITY"
            )
        links_by_unit[link["ANALYSIS_UNIT_UID"]].append(link)
    for unit_uid in unit_ids:
        unit_links = sorted(links_by_unit[unit_uid], key=lambda row: int(row["INPUT_ORDINAL"]))
        if not unit_links:
            raise ManifestSetError(f"analysis unit {unit_uid!r} has no selected inputs")
        ordinals = [int(row["INPUT_ORDINAL"]) for row in unit_links]
        if ordinals != list(range(1, len(unit_links) + 1)):
            raise ManifestSetError(
                f"analysis unit {unit_uid!r} INPUT_ORDINAL values are not contiguous: {ordinals}"
            )
        resolved_samples = {
            _input_sample_id(input_by_id[link["SEQUENCING_INPUT_UID"]], library_by_id)
            for link in unit_links
        }
        if resolved_samples != {unit_by_id[unit_uid]["SAMPLEID"]}:
            raise ManifestSetError(
                f"analysis unit {unit_uid!r} selected inputs do not resolve to its SAMPLEID"
            )

    return result


def load_manifest_set(path: str | Path) -> AnalysisInputs:
    """Internal scientific projection entry point; accepts the current JSON only."""

    return load_analysis_inputs(path)


def selected_input_details(manifests: ManifestSet) -> dict[str, dict[str, Any]]:
    """Return deterministic plural library/input context for every analysis unit."""

    inputs = {
        row["SEQUENCING_INPUT_UID"]: row for row in manifests.rows["sequencing_inputs.tsv"]
    }
    libraries = {row["LIBRARY_ID"]: row for row in manifests.rows["libraries.tsv"]}
    by_unit: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in manifests.rows["analysis_unit_inputs.tsv"]:
        by_unit[row["ANALYSIS_UNIT_UID"]].append(row)
    result: dict[str, dict[str, Any]] = {}
    for unit in manifests.rows["analysis_units.tsv"]:
        unit_uid = unit["ANALYSIS_UNIT_UID"]
        links = sorted(by_unit[unit_uid], key=lambda row: int(row["INPUT_ORDINAL"]))
        selected = []
        library_ids: list[str] = []
        library_euids: list[str] = []
        for link in links:
            source = inputs[link["SEQUENCING_INPUT_UID"]]
            if _source_provenance_kind(source) in DIRECT_SAMPLE_PROVENANCE:
                selected.append(
                    {
                        "sequencing_input_uid": link["SEQUENCING_INPUT_UID"],
                        "role": link["ROLE"],
                        "input_ordinal": int(link["INPUT_ORDINAL"]),
                        "source_provenance_kind": _source_provenance_kind(source),
                        "sample_id": source["SAMPLEID"],
                        "run_id": source.get("RUNID", ""),
                        "native_pool_id": source.get("NATIVE_POOL_ID", ""),
                        "source_dataset_id": source.get("SOURCE_DATASET_ID", ""),
                        "source_dataset_uri": source.get("SOURCE_DATASET_URI", ""),
                        "source_dataset_sha256": source.get("SOURCE_DATASET_SHA256", ""),
                        "library_id": None,
                        "library_euid": None,
                        "library": None,
                        "physical_library_status": "unknown",
                    }
                )
                continue
            library = libraries[source["LIBRARY_ID"]]
            if library["LIBRARY_ID"] not in library_ids:
                library_ids.append(library["LIBRARY_ID"])
            euid = library.get("LIBRARY_EUID", "")
            if euid and euid.lower() not in BLANK_VALUES and euid not in library_euids:
                library_euids.append(euid)
            selected.append(
                {
                    "sequencing_input_uid": link["SEQUENCING_INPUT_UID"],
                    "role": link["ROLE"],
                    "input_ordinal": int(link["INPUT_ORDINAL"]),
                    "library_id": library["LIBRARY_ID"],
                    "library_euid": euid or None,
                }
            )
        result[unit_uid] = {
            "library_ids": library_ids,
            "library_euids": library_euids,
            "sequencing_inputs": selected,
        }
    return result


def identity_status(manifests: ManifestSet) -> dict[str, Any]:
    """Classify supplied local EUIDs without resolving or creating identities."""

    fields: dict[str, dict[str, int]] = {}
    for name, euid_fields in EUID_FIELDS.items():
        for field in euid_fields:
            counts = {"blank": 0, "test": 0, "owner_issued": 0}
            for row in manifests.rows[name]:
                value = row.get(field, "")
                if value.lower() in BLANK_VALUES:
                    counts["blank"] += 1
                elif value.startswith(TEST_EUID_PREFIX):
                    counts["test"] += 1
                else:
                    counts["owner_issued"] += 1
            fields[f"{name}:{field}"] = counts

    specimens = {row["SPECIMEN_ID"]: row for row in manifests.rows["specimens.tsv"]}
    samples = {row["SAMPLEID"]: row for row in manifests.rows["samples.tsv"]}
    libraries = {row["LIBRARY_ID"]: row for row in manifests.rows["libraries.tsv"]}
    details = selected_input_details(manifests)
    unit_results: list[dict[str, Any]] = []
    for unit in manifests.rows["analysis_units.tsv"]:
        sample = samples[unit["SAMPLEID"]]
        specimen = specimens[sample["SPECIMEN_ID"]]
        required = {
            "SPECIMEN_EUID": specimen.get("SPECIMEN_EUID", ""),
            "SAMPLE_EUID": sample.get("SAMPLE_EUID", ""),
            "ANALYSIS_UNIT_EUID": unit.get("ANALYSIS_UNIT_EUID", ""),
            "DELIVERY_EUID": unit.get("DELIVERY_EUID", ""),
        }
        for library_id in details[unit["ANALYSIS_UNIT_UID"]]["library_ids"]:
            required[f"LIBRARY_EUID[{library_id}]"] = libraries[library_id].get(
                "LIBRARY_EUID", ""
            )
        unknown_library_inputs = [
            source["sequencing_input_uid"]
            for source in details[unit["ANALYSIS_UNIT_UID"]]["sequencing_inputs"]
            if source.get("physical_library_status") == "unknown"
        ]
        for input_uid in unknown_library_inputs:
            required[f"LIBRARY_ID[{input_uid}]"] = ""
        missing = sorted(key for key, value in required.items() if value.lower() in BLANK_VALUES)
        test = sorted(key for key, value in required.items() if value.startswith(TEST_EUID_PREFIX))
        unit_result: dict[str, Any] = {
            "analysis_unit_uid": unit["ANALYSIS_UNIT_UID"],
            "customer_release_eligible": not missing and not test,
            "missing_identity_fields": missing,
            "test_identity_fields": test,
        }
        if unknown_library_inputs:
            unit_result["physical_library_status"] = "unknown"
            unit_result["unknown_physical_library_input_uids"] = unknown_library_inputs
        unit_results.append(unit_result)
    return {
        "fields": fields,
        "analysis_units": unit_results,
        "customer_release_eligible_units": sum(
            row["customer_release_eligible"] for row in unit_results
        ),
        "analysis_units_total": len(unit_results),
    }


def validation_receipt(inputs: AnalysisInputs) -> dict[str, Any]:
    """Build the existing immutable input proof for one complete document."""

    return {
        "schema_version": "dyec.analysis_inputs.validation.v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "input_contract": "analysis_inputs_json",
        "inputs_json": str(inputs.path),
        "kind": inputs.kind,
        "inputs": {
            INPUTS_FILENAME: {
                "path": str(inputs.path),
                "sha256": inputs.sha256,
            }
        },
        "record_counts": {
            name: len(inputs.document[name]) for name in INPUT_COLLECTIONS
        },
        "identity_status": identity_status(inputs),
        "invariants": {
            "provider_neutral": True,
            "network_accessed": False,
            "identifiers_created": False,
            "identifiers_rewritten": False,
            "foreign_keys_valid": True,
            "ordered_inputs_valid": True,
        },
    }


def atomic_json(path: str | Path, payload: Mapping[str, Any]) -> None:
    """Write deterministic JSON atomically without following a fallback path."""

    destination = Path(path).expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, destination)
    except Exception:
        Path(temporary).unlink(missing_ok=True)
        raise
