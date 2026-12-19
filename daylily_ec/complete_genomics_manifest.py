"""Prepare explicit Complete Genomics inputs using the single JSON contract.

The declared source mapping and native materialization receipt are embedded in
provenance. Source paths and supplied identities are never discovered or inferred.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.parse import urlparse

from daylily_ec.manifest_set import apply_analysis_location_references, atomic_json, load_analysis_inputs

CONTRACT_VERSION = "complete-genomics-solo-inputs-json-v1"
SLIM_MOUNTED_REFERENCE_CONTRACT_VERSION = "complete-genomics-slim-mounted-reference-v1"


class CompleteGenomicsManifestError(ValueError):
    """Raised when a declared Complete Genomics input contract is inconsistent."""


def _normalize_s3_uri(value: str, *, field: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme != "s3" or not parsed.netloc or parsed.params or parsed.query or parsed.fragment:
        raise CompleteGenomicsManifestError(f"{field} must be an unadorned s3:// URI")
    key = parsed.path.lstrip("/").rstrip("/")
    return f"s3://{parsed.netloc}" + (f"/{key}" if key else "")


def _mounted_reference_target(
    *, source_s3_uri: str, reference_s3_uri: str, reference_fsx_root: str
) -> str:
    source = _normalize_s3_uri(source_s3_uri, field="CG source read")
    root = _normalize_s3_uri(reference_s3_uri, field="reference_s3_uri")
    if reference_fsx_root.rstrip("/") != "/fsx/references":
        raise CompleteGenomicsManifestError("reference_fsx_root must be exactly /fsx/references")
    prefix = root + "/"
    if not source.startswith(prefix):
        raise CompleteGenomicsManifestError("CG source read is outside explicit reference_s3_uri")
    relative = source[len(prefix):]
    if not relative or any(part in {"", ".", ".."} for part in relative.split("/")):
        raise CompleteGenomicsManifestError("CG source has an unsafe relative S3 key")
    return reference_fsx_root.rstrip("/") + "/" + relative


def _load_source(source: Path) -> tuple[dict, dict]:
    inputs = load_analysis_inputs(source)
    if inputs.kind != "analysis" or len(inputs.rows["sequencing_inputs.tsv"]) != 1:
        raise CompleteGenomicsManifestError("Complete Genomics preparation requires one declared sequencing input")
    row = inputs.rows["sequencing_inputs.tsv"][0]
    if row.get("SEQ_VENDOR") != "CG" or row.get("SEQ_PLATFORM") != "CG":
        raise CompleteGenomicsManifestError("Complete Genomics source must declare SEQ_VENDOR=CG and SEQ_PLATFORM=CG")
    for collection, field in (
        ("specimens.tsv", "SPECIMEN_EUID"),
        ("samples.tsv", "SAMPLE_EUID"),
        ("libraries.tsv", "LIBRARY_EUID"),
    ):
        records = inputs.rows[collection]
        if len(records) != 1 or not records[0].get(field, "").startswith("Z-"):
            raise CompleteGenomicsManifestError(
                f"CG slim preparation requires one explicit reserved test-only {field}"
            )
    document = copy.deepcopy(inputs.document)
    receipt = document["provenance"].get("staging_receipt")
    if not isinstance(receipt, dict) or receipt.get("state") != "materialization_required":
        raise CompleteGenomicsManifestError("inputs provenance.staging_receipt must declare materialization_required")
    mappings = receipt.get("mappings")
    if not isinstance(mappings, list) or len(mappings) != 2 or any(not isinstance(item, dict) for item in mappings):
        raise CompleteGenomicsManifestError("CG preparation requires exactly two explicit source mappings")
    return document, receipt


def _write_prepared(output_dir: Path, document: Mapping) -> Path:
    if output_dir.exists():
        raise CompleteGenomicsManifestError(f"refusing to overwrite existing CG input directory: {output_dir}")
    output_dir.mkdir(parents=True)
    inputs_json = output_dir / "controller_analysis_units_inputs.json"
    # This owner has established the one input's ordered R1/R2 mapping above.
    # Reference only a source occurrence whose S3 and FSx identity both agree.
    row = document["sequencing_inputs"][0]
    preparation = document["provenance"]["staging_receipt"]
    mappings = preparation["mappings"]
    path_field = "workflow_path" if preparation.get("access_mode") == "mounted_reference_dra" else "staged_fsx_path"
    bindings = []
    for source_index, source in enumerate(document["sources"]):
        if any(source.get(key) not in (None, "", row.get(key)) for key in (
            "RUNID", "SEQUENCING_INPUT_UID", "SOURCE_ARTIFACT_EUID", "SEQ_VENDOR", "MODALITY",
        )):
            continue
        source_uri = source.get("S3_URI")
        source_path = source.get("FSX_PATH")
        if not isinstance(source_uri, str) or not isinstance(source_path, str):
            continue
        matches = []
        for index, field in enumerate(("ILMN_R1_PATH", "ILMN_R2_PATH")):
            mapping = mappings[index]
            mapped_path = mapping.get(path_field)
            if source_uri == mapping.get("source_s3_uri") and source_path == mapped_path == row.get(field):
                expected_role = "R1" if index == 0 else "R2"
                if source.get("READ_ROLE") not in (None, "", expected_role):
                    continue
                if source.get("FIELD") not in (None, "", field):
                    continue
                matches.append(field)
        if len(matches) == 1:
            bindings.append({
                "source_index": source_index, "source_field": "FSX_PATH",
                "target_pointer": f"#/sequencing_inputs/0/{matches[0]}",
            })
    prepared = apply_analysis_location_references(document, bindings)
    atomic_json(inputs_json, prepared)
    return inputs_json


def generate_complete_genomics_inputs(
    *, source: Path, output_dir: Path, stage_s3_uri: str
) -> Path:
    document, receipt = _load_source(source)
    stage_root = _normalize_s3_uri(stage_s3_uri, field="stage_s3_uri") + "/"
    if receipt.get("access_mode") == "mounted_reference_dra":
        raise CompleteGenomicsManifestError("mounted-reference inputs require the mounted-reference preparation operation")
    paths = []
    for item in receipt["mappings"]:
        uri = _normalize_s3_uri(str(item.get("staged_s3_uri", "")), field="staged_s3_uri")
        path = str(item.get("staged_fsx_path", ""))
        if not uri.startswith(stage_root) or not path.startswith("/fsx/"):
            raise CompleteGenomicsManifestError("CG staging mapping is outside the explicit stage roots")
        paths.append(path)
    row = document["sequencing_inputs"][0]
    if [row.get("ILMN_R1_PATH"), row.get("ILMN_R2_PATH")] != paths:
        raise CompleteGenomicsManifestError("CG staging mapping differs from declared input paths")
    receipt["source_inputs_json"] = str(source)
    return _write_prepared(output_dir, document)


def generate_complete_genomics_slim_mounted_reference_inputs(
    *, source: Path, output_dir: Path, reference_s3_uri: str, reference_fsx_root: str
) -> Path:
    document, receipt = _load_source(source)
    if receipt.get("contract_version") != SLIM_MOUNTED_REFERENCE_CONTRACT_VERSION:
        raise CompleteGenomicsManifestError("inputs do not declare the mounted slim CG contract")
    expected_paths = [
        _mounted_reference_target(
            source_s3_uri=str(item.get("source_s3_uri", "")),
            reference_s3_uri=reference_s3_uri,
            reference_fsx_root=reference_fsx_root,
        )
        for item in receipt["mappings"]
    ]
    row = document["sequencing_inputs"][0]
    if [row.get("ILMN_R1_PATH"), row.get("ILMN_R2_PATH")] != expected_paths:
        raise CompleteGenomicsManifestError("CG inputs do not match the explicit mounted-reference projection")
    if [item.get("workflow_path") for item in receipt["mappings"]] != expected_paths:
        raise CompleteGenomicsManifestError("CG receipt does not match the declared input paths")
    receipt["source_inputs_json"] = str(source)
    return _write_prepared(output_dir, document)


def finalize_complete_genomics_slim_mounted_reference_materialization(
    *, inputs_json: Path, files_verified: Sequence[Mapping[str, object]],
    verified_at: str, headnode: Mapping[str, str],
) -> dict[str, object]:
    """Record the existing native materialization result in the input document."""

    document, receipt = _load_source(inputs_json)
    if receipt.get("contract_version") != SLIM_MOUNTED_REFERENCE_CONTRACT_VERSION:
        raise CompleteGenomicsManifestError("receipt is not a mounted slim CG receipt")
    row = document["sequencing_inputs"][0]
    expected_paths = [row["ILMN_R1_PATH"], row["ILMN_R2_PATH"]]
    if [item.get("workflow_path") for item in receipt["mappings"]] != expected_paths:
        raise CompleteGenomicsManifestError("receipt paths differ from the input document")

    verified_by_path: dict[str, dict[str, object]] = {}
    for item in files_verified:
        path = str(item.get("workflow_path") or "")
        size = item.get("size_bytes")
        gzip_magic = str(item.get("gzip_magic") or "")
        if path not in expected_paths:
            raise CompleteGenomicsManifestError(
                f"verification returned an unexpected workflow path: {path!r}"
            )
        if path in verified_by_path:
            raise CompleteGenomicsManifestError(f"verification returned duplicate path: {path}")
        if not isinstance(size, int) or size <= 0:
            raise CompleteGenomicsManifestError(f"verification has invalid size for {path}")
        if gzip_magic != "1f8b":
            raise CompleteGenomicsManifestError(f"verification lacks gzip magic for {path}")
        verified_by_path[path] = {
            "workflow_path": path,
            "size_bytes": size,
            "gzip_magic": gzip_magic,
        }
    if set(verified_by_path) != set(expected_paths):
        raise CompleteGenomicsManifestError("verification did not attest both CG workflow paths")

    clean_headnode = {key: str(value) for key, value in headnode.items() if str(value)}
    if not {"cluster", "instance_id", "ssm_command_id"}.issubset(clean_headnode):
        raise CompleteGenomicsManifestError(
            "mounted slim CG materialization requires cluster, instance_id, and ssm_command_id"
        )
    receipt["state"] = "materialized"
    receipt["materialization"] = {
        "copy_performed": False,
        "files_verified": [verified_by_path[path] for path in expected_paths],
        "headnode": clean_headnode,
        "kind": "mounted_reference_dra",
        "verified_at": verified_at,
        "verification_scope": "regular_file_readable_and_gzip_magic",
    }
    atomic_json(inputs_json, document)
    return receipt
