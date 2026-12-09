"""Regression tests for the PGx PASS-site Slurm workflow."""

import gzip
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from impact_tools.beacon import annotate_sites as annotation

HEADER = (
    "##fileformat=VCFv4.2\n"
    '##INFO=<ID=QC_STATUS,Number=1,Type=String,Description="PGx QC">\n'
    '##INFO=<ID=AF,Number=A,Type=Float,Description="Cohort allele frequency">\n'
    + annotation.COLUMNS
)
RECORD = "chr1\t{}\t.\tA\tG\t99\t.\tAF=0.25;QC_STATUS=PASS\n"

# Local deterministic substitutes exercise the real subprocess pipes and publish
# logic without requiring a SnpEff database, BGZF executables or a Slurm cluster.
TOOLS = r"""
import gzip
import os
import sys
from pathlib import Path

args = sys.argv[1:]
if Path(sys.argv[0]).name == "snpEff":
    for line in sys.stdin:
        if line.startswith("#CHROM"):
            print('##INFO=<ID=ANN,Number=.,Type=String,Description="Annotation">')
        if not line.startswith("#"):
            fields = line.rstrip("\n").split("\t")
            fields[5] = "99.0"
            fields[7] = "QC_STATUS=PASS;AF=0.25;LOF=(dummy)"
            if os.environ.get("TEST_NO_ANN") != "1":
                fields[7] += ";ANN=G|upstream_gene_variant"
            line = "\t".join(fields) + "\n"
        sys.stdout.write(line)
else:
    command = args[0]
    if command == "index":
        index = Path(args[-1] + ".csi")
        if "-n" in args:
            print(index.read_text())
        else:
            with gzip.open(args[-1], "rt") as source:
                index.write_text(str(sum(not line.startswith("#") for line in source)))
        sys.exit(0)
    if command == "view":
        lines = list(sys.stdin)
    else:
        paths = Path(args[args.index("-f") + 1]).read_text().splitlines()
        lines = []
        for i, path in enumerate(paths):
            with gzip.open(path, "rt") as source:
                lines += [line for line in source if i == 0 or not line.startswith("#")]
    output = args[args.index("-o") + 1]
    with gzip.open(output, "wt") as handle:
        handle.writelines(lines)
    if command == "view":
        Path(output + ".csi").write_text(str(sum(not line.startswith("#") for line in lines)))
"""


class AnnotationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.work = self.root / "work"
        self.pgx = self.root / "pgx"
        self.pgx.mkdir()
        self.bed = self.root / "chunks.bed"
        self.bed.write_text("chr1\t0\t10\ta\nchr1\t10\t20\tb\nchr1\t20\t30\tc\n")
        for name, pos in (("a", 9), ("b", None), ("c", 21)):
            self.write_chunk(name, pos)

        tool = self.root / "fake-tool"
        tool.write_text(f"#!{sys.executable}\n" + TOOLS)
        tool.chmod(0o755)
        for name in ("snpEff", "bcftools"):
            (self.root / name).symlink_to(tool)
        (self.root / "snpEff.config").touch()
        (self.root / "demo").mkdir()
        (self.root / "demo" / "snpEffectPredictor.bin").write_bytes(b"fixture")
        self.prepare_args = [
            "prepare",
            "--bed",
            str(self.bed),
            "--pgx-chunks",
            str(self.pgx),
            "--output-dir",
            str(self.work),
            "--prefix",
            "cohort",
            "--genome",
            "demo",
            "--scratch-dir",
            str(self.root),
            "--snpeff-data",
            str(self.root),
            "--snpeff-config",
            str(self.root / "snpEff.config"),
            "--snpeff",
            str(self.root / "snpEff"),
            "--bcftools",
            str(self.root / "bcftools"),
        ]

    def write_chunk(self, name, pos):
        directory = self.pgx / name
        results = directory / "results"
        results.mkdir(parents=True, exist_ok=True)
        vcf = results / f"cohort_{name}.sites.pass.vcf.gz"
        with gzip.open(vcf, "wt") as handle:
            handle.write(HEADER)
            if pos is not None:
                handle.write(RECORD.format(pos))
        Path(f"{vcf}.tbi").write_text("test-index")
        (directory / "done").write_text(f"{name}\t10\t1\t{int(pos is not None)}\n")

    def prepare(self):
        result = CliRunner().invoke(annotation.cli, self.prepare_args)
        if result.exception:
            raise result.exception
        self.assertIn("3 chunks, 2 PASS records", result.output)
        for script in ("annotate.sbatch", "concat.sbatch"):
            subprocess.run(["bash", "-n", str(self.work / script)], check=True)

    def test_pipes_publish_empty_chunk_and_gather_in_bed_order(self):
        self.prepare()
        for task in (3, 2, 1, 1):
            annotation.annotate_chunk(self.work, task)
        annotation.gather(self.work)
        annotation.gather(self.work)

        empty = self.work / "chunks" / "b"
        self.assertEqual(json.loads((empty / "summary.json").read_text())["records"], 0)
        final = self.work / "combined"
        self.assertTrue((final / "COMPLETED").is_file())
        self.assertEqual((final / "sites.pass.annotated.vcf.gz.csi").read_text(), "2")
        with gzip.open(final / "sites.pass.annotated.vcf.gz", "rt") as handle:
            records = [line for line in handle if not line.startswith("#")]
        expected = [
            RECORD.format(pos).strip() + ";ANN=G|upstream_gene_variant\n"
            for pos in (9, 21)
        ]
        self.assertEqual(records, expected)

    def test_retry_after_failed_annotation_publishes_only_on_success(self):
        self.prepare()
        with (
            patch.dict(os.environ, {"TEST_NO_ANN": "1"}),
            self.assertRaisesRegex(ValueError, "did not return ANN"),
        ):
            annotation.annotate_chunk(self.work, 1)
        self.assertFalse((self.work / "chunks" / "a").exists())
        annotation.annotate_chunk(self.work, 1)
        self.assertTrue((self.work / "chunks" / "a" / "COMPLETED").is_file())

    def test_resume_submits_only_pending_chunks_and_gather_dependency(self):
        self.prepare()
        annotation.annotate_chunk(self.work, 1)
        with patch.object(
            annotation.subprocess, "check_output", side_effect=["101\n", "102\n"]
        ) as mock:
            result = CliRunner().invoke(
                annotation.cli, ["submit", str(self.work), "--partition", "short_idx"]
            )
        self.assertEqual(result.exit_code, 0, result.output)
        annotate_args, gather_args = [call.args[0] for call in mock.call_args_list]
        self.assertIn("--array=2,3%8", annotate_args)
        self.assertIn("--dependency=afterok:101", gather_args)
        self.assertEqual(
            (self.work / "jobs.tsv").read_text(), "annotate\t101\nconcat\t102\n"
        )

    def test_active_slurm_array_prevents_a_duplicate_submission(self):
        self.prepare()
        (self.work / "jobs.tsv").write_text("annotate\t101\n")
        with patch.object(
            annotation.subprocess, "check_output", return_value="101_2\n"
        ) as mock:
            result = CliRunner().invoke(annotation.cli, ["submit", str(self.work)])
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("already has active Slurm jobs", result.output)
        mock.assert_called_once()

    def test_gather_rejects_a_missing_chunk(self):
        self.prepare()
        annotation.annotate_chunk(self.work, 1)
        with self.assertRaisesRegex(ValueError, "Missing completed chunk: b"):
            annotation.gather(self.work)
        self.assertFalse((self.work / "combined").exists())

    def test_gather_rejects_duplicate_at_normalized_boundary(self):
        self.write_chunk("c", 9)
        self.prepare()
        for task in (1, 2, 3):
            annotation.annotate_chunk(self.work, task)
        with self.assertRaisesRegex(ValueError, "duplicate allele across boundary"):
            annotation.gather(self.work)
        self.assertFalse((self.work / "combined").exists())

    def test_pgx_manifest_rejects_overlapping_bed(self):
        self.bed.write_text("chr1\t0\t10\ta\nchr1\t9\t20\tb\n")
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            annotation.read_pgx_chunks(self.bed, self.pgx, "cohort")

    def test_merge_rejects_snp_eff_allele_change_and_non_pass_input(self):
        before = HEADER + RECORD.format(9)
        after = (
            HEADER.replace(
                annotation.COLUMNS,
                annotation.ANN_HEADER + "test>\n" + annotation.COLUMNS,
            )
            + RECORD.format(9).replace("A\tG", "A\tT").strip()
            + ";ANN=T|missense_variant\n"
        )
        chunk = {"chrom": "chr1", "start": 0, "end": 10, "name": "a", "records": 1}
        with self.assertRaisesRegex(ValueError, "changed record identity"):
            annotation.merge_annotations(
                io.StringIO(before), io.StringIO(after), io.StringIO(), chunk
            )
        with self.assertRaisesRegex(ValueError, "QC_STATUS=PASS"):
            annotation.merge_annotations(
                io.StringIO(before.replace("QC_STATUS=PASS", "QC_STATUS=FAIL_AC")),
                io.StringIO(after.replace("A\tT", "A\tG")),
                io.StringIO(),
                chunk,
            )


if __name__ == "__main__":
    unittest.main()
