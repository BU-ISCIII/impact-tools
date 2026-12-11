"""Tests for the beacon pgx planning command (no Slurm, Snakemake or PyPGx needed)."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from impact_tools.beacon import pgx

CONFIG_YAML = """input_vcf: "data/raw_cohort.vcf.gz"
sample_info: "data/samples.tsv" # Format: sample_id, sex (M/F), country_code (ISO 3166)
resources:
  ref_fasta_url: "https://example.org/hg38.fa.gz"
target_genes: "resources/target_genes.txt" # List of gene symbols, one per line
output_prefix: "pgx_pilot" # Prefix for final VCF files
qc_thresholds:
  qual: None
  max_missing: 0.1
"""
PATCHED = 'df = pd.read_csv(input_tsv, sep="\\t", dtype=str)\n'
GENES_BED = "chr1\t100\t200\tGENE1\nchr2\t5\t50\tGENE2\n"


def _executable(path: Path, text: str) -> None:
    path.write_text("#!/bin/bash\n" + text)
    path.chmod(0o755)


class PgxFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

        self.checkout = self.root / "pgx_pilot_v0.2.2"
        (self.checkout / "resources").mkdir(parents=True)
        (self.checkout / "scripts").mkdir()
        (self.checkout / "config.yaml").write_text(CONFIG_YAML)
        (self.checkout / "Snakefile").write_text("rule all:\n")
        (self.checkout / "Snakefile.pypgx").write_text('PYPGX_VERSION = "0.27.0"\n')
        (self.checkout / "resources" / "ploidy_rules.txt").write_text("X 1 1 M 1\n")
        (self.checkout / "resources" / "target_genes.txt").write_text("GENE1\nGENE2\n")
        for script in pgx.PATCHED_SCRIPTS:
            (self.checkout / "scripts" / script).write_text(PATCHED)

        self.env = self.root / "env"
        (self.env / "bin").mkdir(parents=True)
        _executable(self.env / "bin" / "bcftools", 'printf "001\\n002\\n003\\n"\n')
        _executable(self.env / "bin" / "snakemake", "exit 0\n")
        _executable(self.env / "bin" / "pypgx", f"printf '{GENES_BED}'\n")

        self.bundle = self.root / "pypgx-bundle-0.27.0"
        (self.bundle / "1kgp").mkdir(parents=True)
        self.ref = self.root / "hg38.fa"
        self.ref.write_text(">chr1\nN\n")
        Path(f"{self.ref}.fai").write_text("chr1\t1000\t6\t1\t2\n")

        # beacon glnexus output: chr1_001 holds GENE1, chr1_002 and chr2_001 do not / chr2_001 holds GENE2
        self.glnexus = self.root / "20261210_ANALYSIS01_GLNEXUS"
        (self.glnexus / "chunks").mkdir(parents=True)
        bed = [("chr1", 0, 500, "chr1_001"), ("chr1", 500, 1000, "chr1_002"), ("chr2", 0, 100, "chr2_001")]
        (self.glnexus / "chunks.bed").write_text(
            "".join(f"{c}\t{s}\t{e}\t{n}\t{s}\t{e}\n" for c, s, e, n in bed)
        )
        for _, _, _, name in bed:
            for suffix in (".vcf.gz", ".vcf.gz.tbi", ".done"):
                (self.glnexus / "chunks" / f"{name}{suffix}").write_text("x")

        self.samples = self.root / "samples.tsv"
        self.samples.write_text("sample_id\tsex\tcountry_code\n001\tM\tES\n002\tF\tES\n")
        self.analysis_root = self.root / "ANALYSIS"
        self.analysis_root.mkdir()

    def settings(self, **changes):
        values = {
            "pgx_pilot_dir": self.checkout,
            "pgx_env": str(self.env),
            "pypgx_bundle": self.bundle,
            "af": {"max_parallel": 15},
            **changes,
        }
        return pgx.settings_from_values(values)

    def prepare(self, run_af=True, run_pypgx=True, settings=None, input_path=None):
        return pgx.prepare_analysis(
            input_path=input_path or self.glnexus,
            samples_tsv=self.samples,
            ref_fasta=self.ref,
            prefix="glnexus_833",
            run_af=run_af,
            run_pypgx=run_pypgx,
            output_dir=self.analysis_root,
            settings=settings or self.settings(),
            today=pgx.dt.date(2026, 12, 11),
        )


class SampleSheetTests(PgxFixture):
    def test_header_is_optional_and_leading_zeros_are_kept(self):
        self.samples.write_text("007\tF\tES\n010\tM\tPT\n")
        self.assertEqual(
            [s.sample_id for s in pgx.parse_samples_tsv(self.samples)], ["007", "010"]
        )

    def test_rejects_bad_rows(self):
        for text in ("001\tX\tES\n", "001\tM\n", "001\tM\tES\n001\tF\tES\n"):
            self.samples.write_text(text)
            with self.assertRaises(pgx.PgxError, msg=text):
                pgx.parse_samples_tsv(self.samples)


class InputTests(PgxFixture):
    def test_glnexus_folder_follows_the_bed_and_needs_finished_chunks(self):
        vcfs, bed = pgx.find_input_vcfs(self.glnexus)
        self.assertEqual([v.name for v in vcfs], ["chr1_001", "chr1_002", "chr2_001"])
        self.assertEqual(bed, self.glnexus / "chunks.bed")
        (self.glnexus / "chunks" / "chr1_002.done").unlink()
        with self.assertRaisesRegex(pgx.PgxError, "not finished.*chr1_002"):
            pgx.find_input_vcfs(self.glnexus)

    def test_plain_folder_uses_natural_order_and_single_vcf(self):
        folder = self.root / "vcfs"
        folder.mkdir()
        for name in ("chr10", "chr2", "chr1"):
            (folder / f"{name}.vcf.gz").write_text("x")
            (folder / f"{name}.vcf.gz.csi").write_text("x")
        vcfs, bed = pgx.find_input_vcfs(folder)
        self.assertEqual(([v.name for v in vcfs], bed), (["chr1", "chr2", "chr10"], None))
        self.assertEqual([v.name for v in pgx.find_input_vcfs(folder / "chr2.vcf.gz")[0]], ["chr2"])
        (folder / "chr2.vcf.gz.csi").unlink()
        with self.assertRaisesRegex(pgx.PgxError, "index missing for chr2"):
            pgx.find_input_vcfs(folder)


class CheckoutTests(PgxFixture):
    def test_unpatched_scripts_are_rejected(self):
        (self.checkout / "scripts" / "generate_sex_map.py").write_text(
            PATCHED + 'df = pd.read_csv(input_tsv, sep="\\t", header=None)\n'
        )
        with self.assertRaisesRegex(pgx.PgxError, "generate_sex_map.py:2"):
            pgx.check_checkout(self.checkout, True, True)

    def test_config_text_replaces_top_level_keys_only(self):
        text = pgx.pgx_config_text(
            CONFIG_YAML, {"input_vcf": "/a.vcf.gz", "output_prefix": "p_chr1"}, "read_thread: 2\n"
        )
        self.assertIn('input_vcf: "/a.vcf.gz"\n', text)
        self.assertIn('output_prefix: "p_chr1"\n', text)
        self.assertIn('  ref_fasta_url: "https://example.org/hg38.fa.gz"', text)
        self.assertTrue(text.endswith("read_thread: 2\n"))


class PrepareTests(PgxFixture):
    def test_writes_both_workflows(self):
        analysis = self.prepare()
        self.assertEqual(analysis.name, "20261211_ANALYSIS02_PGX")
        self.assertEqual((analysis / "samples_id.txt").read_text(), "001\n002\n")
        self.assertEqual(len((analysis / "af" / "chunks.tsv").read_text().splitlines()), 3)

        chunk = analysis / "af" / "chunks" / "chr1_001"
        config = (chunk / "config.yaml").read_text()
        # 2 of the 3 VCF samples: the task builds input.vcf.gz with the subset
        self.assertIn(f'input_vcf: "{chunk}/input.vcf.gz"', config)
        self.assertIn('output_prefix: "glnexus_833_chr1_001"', config)
        self.assertIn(f'ref_fasta: "{self.ref.resolve()}"', config)
        self.assertEqual((chunk / "resources" / "hg38.fa").resolve(), self.ref.resolve())
        self.assertIn("SUBSET=yes", (analysis / "pgx_af.sbatch").read_text())

        pypgx_dir = analysis / "pypgx"
        self.assertEqual((pypgx_dir / "input" / "genes.bed").read_text(), GENES_BED)
        self.assertEqual(
            [line.split("\t")[0] for line in (pypgx_dir / "input" / "vcfs_with_genes.tsv").read_text().splitlines()],
            ["chr1_001", "chr2_001"],
        )
        self.assertIn('input_vcf: "', (pypgx_dir / "config.yaml").read_text())
        self.assertEqual((pypgx_dir / "resources" / "pypgx-bundle").resolve(), self.bundle.resolve())

        for name in ("pgx_af.sbatch", "pypgx.sbatch", "_00_test_pgx.sh", "_01_pgx.sh",
                     "_02_status_pgx.sh", "_03_report_pgx.sh"):
            self.assertNotIn("{{", (analysis / name).read_text(), name)
            subprocess.run(["bash", "-n", str(analysis / name)], check=True)
        self.assertIn('--array="${pending}%15"', (analysis / "_01_pgx.sh").read_text())

        metrics = json.loads((analysis / "pgx_metrics.json").read_text())
        self.assertEqual(metrics["status"], "planned")
        self.assertTrue((analysis / "pgx_report.html").is_file())
        with self.assertRaisesRegex(pgx.PgxError, "already exists"):
            self.prepare()

    def test_no_pypgx_and_no_af(self):
        analysis = self.prepare(run_pypgx=False)
        self.assertFalse((analysis / "pypgx.sbatch").exists() or (analysis / "pypgx").exists())
        self.assertIn("RUN_PYPGX=no", (analysis / "_01_pgx.sh").read_text())
        with self.assertRaisesRegex(pgx.PgxError, "nothing to run"):
            self.prepare(run_af=False, run_pypgx=False)

    def test_missing_bundle_shows_the_download_command(self):
        settings = self.settings(pypgx_bundle=self.root / "absent")
        with self.assertRaisesRegex(pgx.PgxError, "curl -L --retry 3 .*0.27.0.tar.gz"):
            self.prepare(settings=settings)

    def test_samples_absent_from_the_vcf(self):
        self.samples.write_text("001\tM\tES\n999\tF\tES\n")
        with self.assertRaisesRegex(pgx.PgxError, "999"):
            self.prepare()


class ResultTests(PgxFixture):
    def test_status_and_report_follow_the_done_markers(self):
        analysis = self.prepare()
        (analysis / "af" / "chunks" / "chr1_001" / "done").write_text("chr1_001\t60\t100\t80\n")
        metrics = pgx.collect_results(analysis)
        self.assertEqual(metrics["status"], "partial")
        self.assertEqual((metrics["af"]["sites_all"], metrics["af"]["sites_pass"]), (100, 80))
        self.assertEqual(metrics["af"]["missing"], ["chr1_002", "chr2_001"])

        for name in ("chr1_002", "chr2_001"):
            (analysis / "af" / "chunks" / name / "done").write_text(f"{name}\t30\t10\t5\n")
        (analysis / "pypgx" / "done").write_text("pypgx\t120\t42\n")
        report = pgx.write_report(analysis)
        metrics = json.loads((analysis / "pgx_metrics.json").read_text())
        self.assertEqual(metrics["status"], "completed")
        self.assertIn("Sites PASS per chromosome", report.read_text())


if __name__ == "__main__":
    unittest.main()
