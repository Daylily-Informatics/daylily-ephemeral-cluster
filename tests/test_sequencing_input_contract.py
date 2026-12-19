"""Small offline contract checks; no AWS, workflow, hydration, or full-root scans."""
import json
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, MagicMock

import yaml

from daylily_ec import run_mount_cache as cache
from daylily_ec.config.models import Triplet
from daylily_ec.results_binding import results_substitutions
from daylily_ec.render.storage import configure_managed_fsx
from daylily_ec.sequencing_data import (
    resolve_sequencing_source, sequencing_path, wait_sequencing_association,
)
from daylily_ec.workflow.create_cluster import validate_startup_dra_contract


DEFAULT = "s3://example-sequencing/basecalls/"


class SequencingInputContract(unittest.TestCase):
    def test_readonly_private_mount_identity(self):
        script = Path(__file__).resolve().parents[1] / "config/day_cluster/sequencing_inputs.py"
        spec = importlib.util.spec_from_file_location("sequencing_bootstrap", script)
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        rows = [dict(path=path, root=root, device="0:99", kind="lustre",
                     source="fsx@tcp:/mountname", options=[mode])
                for path, root, mode in ((Path("/fsx"), "/", "rw"),
                                         (helper.PUBLIC, "/sequencing_run_data", "ro"),
                                         (helper.PRIVATE, "/sequencing_run_data", "rw"))]
        parent = MagicMock()
        parent.resolve.return_value = parent
        parent.lstat.return_value = SimpleNamespace(st_uid=0, st_mode=0o40700)
        with patch.object(helper, "mounts", return_value=rows), patch.object(helper, "PRIVATE_PARENT", parent):
            self.assertTrue(helper.verify(require_receipt=False)["read_only_enforced"])
            rows[1]["options"] = ["rw"]
            with self.assertRaises(RuntimeError):
                helper.verify(require_receipt=False)
            rows[1]["options"] = ["ro"]
            rows[2]["device"] = "0:100"
            with self.assertRaises(RuntimeError):
                helper.verify(require_receipt=False)

    def test_default_prompt_and_explicit_override(self):
        cfg = SimpleNamespace(ephemeral_cluster=SimpleNamespace(config={}))
        with self.assertRaisesRegex(ValueError, "sequencing-data-s3-uri"):
            resolve_sequencing_source(cfg, non_interactive=True)
        cfg.ephemeral_cluster.config.clear()
        with patch("typer.prompt", return_value="s3://custom/reads/") as prompt:
            self.assertEqual(resolve_sequencing_source(cfg, non_interactive=False), "s3://custom/reads/")
            self.assertNotIn("default", prompt.call_args.kwargs)
        self.assertEqual(resolve_sequencing_source(cfg, non_interactive=True), "s3://custom/reads/")
        self.assertEqual(resolve_sequencing_source(cfg, override="s3://explicit/prefix", non_interactive=True), "s3://explicit/prefix/")
        with self.assertRaises(ValueError):
            resolve_sequencing_source(cfg, override="", non_interactive=True)

    def test_custom_prefix_and_complete_key(self):
        relative = "daylily/test-site/ONT/2026/run/file.pod5"
        for source in (DEFAULT, "s3://custom/nested/input/"):
            self.assertEqual(sequencing_path(source + relative, source_s3_uri=source),
                             "/fsx/sequencing_run_data/" + relative)
        for uri in ("s3://custom/nested/input-other/file.bam", "s3://other/nested/input/file.bam",
                    "s3://custom/nested/input/../file.bam"):
            with self.assertRaises(ValueError):
                sequencing_path(uri, source_s3_uri="s3://custom/nested/input/")

    def test_supported_templates_and_stock_schema(self):
        from pcluster.schemas.cluster_schema import FsxLustreSettingsSchema
        root = Path(__file__).resolve().parents[1]
        checked = 0
        families = set()
        for template in (root / "config/day_cluster").rglob("*.yaml"):
            if "archive_do_not_use" in template.parts:
                continue
            text = template.read_text()
            if "- Name: reference-data" not in text:
                continue
            section = re.search(r"(?ms)^SharedStorage:[^\n]*\n.*?(?=^[A-Za-z]|\Z)", text)[0]
            for key, value in results_substitutions("fixture", "bidirectional").items():
                section = section.replace("${" + key + "}", value)
            section += "\nTags:\n- Key: aws-parallelcluster-clustername\n  Value: fixture\n"
            section += "- Key: dyec:analysis-results-storage\n  Value: mirror-v1\n"
            section = section.replace("${REGSUB_S3_REFERENCE_URI}", "s3://reference")
            section = section.replace("${REGSUB_S3_SEQUENCING_URI}", DEFAULT.rstrip("/"))
            payload = root / "daylily_ec/resources/payload" / template.relative_to(root)
            if payload.exists():
                self.assertEqual(template.read_bytes(), payload.read_bytes())
            with tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "cluster.yaml"
                for deployment, throughput in (("SCRATCH_2", None), ("PERSISTENT_2", 1000)):
                    path.write_text(section)
                    configure_managed_fsx(path, deployment_type=deployment, capacity_gib=4800,
                                          throughput_mbps_per_tib=throughput)
                    validate_startup_dra_contract(path)
                    doc = yaml.safe_load(path.read_text())
                    settings = next(s["FsxLustreSettings"] for s in doc["SharedStorage"]
                                    if s["StorageType"] == "FsxLustre")
                    FsxLustreSettingsSchema().load(settings)
                    self.assertNotIn("FileSystemId", settings)
                    self.assertNotIn("MetadataConfiguration", settings)
            checked += 1
            families.add(template.relative_to(root / "config/day_cluster").parts[0])
        self.assertEqual(checked, 36)
        self.assertTrue({"intel", "rhel", "dragen", "sentieon-single"} <= families)

    def test_all_formats_whole_root_links_and_partial_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            fsx = Path(temporary).resolve() / "fsx"
            root = fsx / "sequencing_run_data"
            root.mkdir(parents=True)
            names = ["a.bcl", "b.cbcl", "c.bam", "d.pod5", "e.fastq", "f.fq.gz",
                     "g.cram", "h.bai", "i.crai", "j.json", ".hidden"]
            for name in names:
                (root / name).write_bytes(b"cached")
            outside = fsx / "result.bam"
            outside.touch()
            (root / "symlink").symlink_to(outside)
            os.link(outside, root / "hardlink")
            os.mkfifo(root / "pipe")
            calls = []

            def runner(argv, **kwargs):
                if "release" in argv:
                    calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, "{}", "")

            with patch.object(cache, "SEQUENCING_ROOT", str(root)), \
                 patch.object(cache, "_mount_points", return_value=[(fsx, "lustre"), (root, "lustre")]), \
                 patch.object(cache.shutil, "which", side_effect=lambda name: "/usr/bin/" + name), \
                 patch.object(cache.subprocess, "run", side_effect=runner):
                receipt = cache.release_run_cache(str(root))
                self.assertTrue(receipt["ok"])
                self.assertEqual(receipt["files_accepted"], len(names))
                self.assertEqual(receipt["skipped_links"], 2)
                self.assertEqual(receipt["skipped_special_files"], 1)
                self.assertEqual(cache.release_run_cache(str(root / "a.bcl"))["files_accepted"], 1)
                self.assertEqual(cache.release_run_cache(str(root), patterns=["*.pod5"])["files_accepted"], 1)
                with self.assertRaises(cache.RunMountError):
                    cache.release_run_cache(str(root / ".." / "result.bam"))

                def failure(argv, **kwargs):
                    if "release" in argv:
                        calls.append(argv)
                        return subprocess.CompletedProcess(argv, 1 if len(calls) > 1 else 0, "", "busy")
                    return subprocess.CompletedProcess(argv, 0, "{}", "")

                calls.clear()
                with patch.object(cache, "MAX_BATCH_FILES", 2), patch.object(cache.subprocess, "run", side_effect=failure):
                    receipt = cache.release_run_cache(str(root))
                self.assertFalse(receipt["ok"])
                self.assertEqual(receipt["files_accepted"], 1)
                self.assertEqual(receipt["unconfirmed_batch_files"], 1)
                self.assertTrue(all((root / name).exists() for name in names))

    def test_pending_import_retains_receipt(self):
        row = {"AssociationId": "dra-test", "FileSystemId": "fs-test", "BatchImportMetaDataOnCreate": True, "Lifecycle": "CREATING", "FileSystemPath": "/sequencing_run_data/",
               "DataRepositoryPath": DEFAULT, "S3": {"AutoImportPolicy": {"Events": ["NEW", "CHANGED"]}}}
        client = SimpleNamespace(describe_data_repository_associations=lambda **kwargs: {"Associations": [row]})
        with tempfile.TemporaryDirectory() as temporary:
            receipt = Path(temporary) / "pending.json"
            with self.assertRaises(TimeoutError):
                wait_sequencing_association(client, file_system_id="fs-test", source_s3_uri=DEFAULT,
                                           receipt_path=receipt, timeout_seconds=0)
            self.assertEqual(json.loads(receipt.read_text())["association"]["Lifecycle"], "CREATING")
            row["Lifecycle"] = "AVAILABLE"
            task = {"TaskId": "task-test", "Type": "IMPORT_METADATA_FROM_REPOSITORY",
                    "FileSystemId": "fs-test", "Lifecycle": "EXECUTING", "Status": {"FailedCount": 0}}
            client.describe_data_repository_tasks = lambda **kwargs: {"DataRepositoryTasks": [task]}
            with self.assertRaises(TimeoutError):
                wait_sequencing_association(client, file_system_id="fs-test", source_s3_uri=DEFAULT,
                                           receipt_path=receipt, timeout_seconds=0)
            self.assertEqual(json.loads(receipt.read_text())["initial_import_status"], "EXECUTING")
            task["Lifecycle"] = "SUCCEEDED"
            self.assertEqual(wait_sequencing_association(client, file_system_id="fs-test", source_s3_uri=DEFAULT,
                                                        receipt_path=receipt), row)
            task["Status"]["FailedCount"] = 1
            with self.assertRaises(RuntimeError):
                wait_sequencing_association(client, file_system_id="fs-test", source_s3_uri=DEFAULT,
                                           receipt_path=receipt)


if __name__ == "__main__":
    unittest.main()
