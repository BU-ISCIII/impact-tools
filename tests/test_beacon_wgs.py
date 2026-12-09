"""Regression tests for the WGS orchestration and its resume path."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from impact_tools.beacon import wgs


class WgsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = self.root / "work"
        self.ref = self.root / "original.fa"
        self.ref.write_text(">chr1\n" + "a" * 25 + "\n")
        Path(f"{self.ref}.fai").write_text("chr1\t25\t6\t25\t26\n")
        self.vcf = self.root / "one.g.vcf.gz"
        self.vcf.write_bytes(b"fixture")
        Path(f"{self.vcf}.tbi").write_text("index")
        (self.root / "gvcfs.tsv").write_text(f"S1\t{self.vcf}\n")
        (self.root / "samples.tsv").write_text(
            "sample_id\tsex\tcountry_code\nS1\tF\tES\n"
        )
        for path in ("pgx.sif", "glnexus.sif", "snpeff.config"):
            (self.root / path).touch()
        (self.root / "demo").mkdir()
        (self.root / "demo" / "snpEffectPredictor.bin").touch()

    def prepare(self):
        result = CliRunner().invoke(
            wgs.cli,
            [
                "prepare",
                "--samples-tsv",
                str(self.root / "samples.tsv"),
                "--gvcf-list",
                str(self.root / "gvcfs.tsv"),
                "--ref-fasta",
                str(self.ref),
                "--glnexus-image",
                str(self.root / "glnexus.sif"),
                "--glnexus-config",
                "gatk",
                "--pgx-image",
                str(self.root / "pgx.sif"),
                "--snpeff-config",
                str(self.root / "snpeff.config"),
                "--snpeff-data",
                str(self.root),
                "--genome",
                "demo",
                "--prefix",
                "cohort",
                "--scratch-dir",
                str(self.root),
                "--output-dir",
                str(self.workspace),
                "--chromosome",
                "chr1",
                "--chunk-size",
                "10",
                "--padding",
                "3",
            ],
        )
        if result.exception:
            raise result.exception
        for path in self.workspace.glob("*.sbatch"):
            subprocess.run(["bash", "-n", str(path)], check=True)
        return wgs._plan(self.workspace)

    def publish_reference(self):
        result = wgs._reference(self.workspace)
        result.parent.mkdir()
        result.write_text(self.ref.read_text().upper().replace("CHR1", "chr1"))
        Path(f"{result}.fai").write_text(Path(f"{self.ref}.fai").read_text())
        (result.parent / "COMPLETED").touch()

    def test_prepare_tiles_reference_without_losing_last_base(self):
        plan = self.prepare()
        self.assertEqual(
            (self.workspace / "chunks.bed").read_text().splitlines(),
            [
                "chr1\t0\t10\tchr1_001\t0\t13",
                "chr1\t10\t20\tchr1_002\t7\t23",
                "chr1\t20\t25\tchr1_003\t17\t25",
            ],
        )
        self.assertEqual([sample["sample_id"] for sample in plan["samples"]], ["S1"])

    def test_submit_schedules_reference_through_concat_from_login(self):
        self.prepare()
        with patch.object(
            wgs.subprocess,
            "check_output",
            side_effect=[f"{job}\n" for job in range(101, 106)],
        ) as mock:
            result = CliRunner().invoke(
                wgs.cli, ["submit", str(self.workspace), "--partition", "middle_idx"]
            )
        self.assertEqual(result.exit_code, 0, result.output)
        args = [call.args[0] for call in mock.call_args_list]
        self.assertEqual(
            [Path(cmd[-1]).stem for cmd in args],
            [
                "reference",
                "preprocess",
                "prepare_annotation",
                "annotate",
                "concat",
            ],
        )
        self.assertIn("--array=1,2,3%8", args[1])
        self.assertIn("--array=1-3%8", args[3])
        for job, cmd in zip(range(101, 105), args[1:]):
            self.assertIn(f"--dependency=afterok:{job}", cmd)
            self.assertIn("--kill-on-invalid-dep=yes", cmd)

    def test_resume_reuses_joint_vcf_if_pgx_fails(self):
        self.prepare()
        self.publish_reference()

        def index(path):
            path.write_text("test data")
            Path(f"{path}.tbi").write_text("test index")

        def genotype(plan, interval, batch):
            index(batch.joint_vcf_path)

        def core(batch, bcf):
            index(batch.workspace / "data" / f"{batch.release_id}.core.vcf.gz")

        def pgx_run(args, **kwargs):
            directory = kwargs["cwd"]
            self.assertEqual(
                (directory / "resources" / "core.bed").read_text(), "chr1\t0\t10\n"
            )
            self.assertIn("prepared_ref:", (directory / "config.yaml").read_text())
            for kind in ("sites.all", "sites.pass", "full_sample_data"):
                index(directory / "results" / f"cohort_chr1_001.{kind}.vcf.gz")

        with (
            patch.object(wgs, "_genotype", side_effect=genotype) as genotyper,
            patch.object(wgs, "_core_vcf", side_effect=core),
            patch.object(
                wgs.subprocess,
                "run",
                side_effect=subprocess.CalledProcessError(1, ["snakemake"]),
            ),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            wgs.preprocess_chunk(self.workspace, 1)
        genotyper.assert_called_once()

        with (
            patch.object(wgs, "_genotype") as genotyper,
            patch.object(wgs, "_core_vcf", side_effect=core),
            patch.object(wgs.subprocess, "run", side_effect=pgx_run),
            patch.object(
                wgs.subprocess,
                "check_output",
                side_effect=["S1\n", "2\n", "1\n", "2\n"],
            ),
        ):
            wgs.preprocess_chunk(self.workspace, 1)
        genotyper.assert_not_called()
        directory = self.workspace / "pgx-chunks" / "chr1_001"
        self.assertEqual((directory / "done").read_text().split()[2:], ["2", "1"])
        self.assertFalse((directory / "data" / "cohort_chr1_001.joint.vcf.gz").exists())
        self.assertTrue((directory / "data" / "cohort_chr1_001.core.vcf.gz").is_file())
        with self.assertRaises(FileNotFoundError):
            wgs.prepare_annotation(self.workspace)

    def test_prepare_annotation_handoff_uses_pass_counts(self):
        plan = self.prepare()
        for row in plan["intervals"]:
            name = row["name"]
            path = self.workspace / "pgx-chunks" / name
            (path / "results").mkdir(parents=True)
            vcf = path / "results" / f"cohort_{name}.sites.pass.vcf.gz"
            vcf.write_text("fixture")
            Path(f"{vcf}.tbi").write_text("index")
            (path / "done").write_text(f"{name}\t10\t3\t2\n")
        wgs.prepare_annotation(self.workspace)
        payload = json.loads((self.workspace / "annotation" / "plan.json").read_text())
        self.assertEqual([row["records"] for row in payload["chunks"]], [2, 2, 2])
        self.assertTrue(
            all(row["vcf"].endswith(".sites.pass.vcf.gz") for row in payload["chunks"])
        )

    def test_rejects_unknown_chromosome(self):
        with self.assertRaisesRegex(ValueError, "chromosome"):
            wgs.make_intervals(Path(f"{self.ref}.fai"), ("chr2",), 10, 3)


if __name__ == "__main__":
    unittest.main()
