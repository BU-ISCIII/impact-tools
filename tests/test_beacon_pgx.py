"""Tests for beacon pgx (no Slurm, Snakemake or PyPGx needed)."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from impact_tools.beacon import pgx

CONFIG_YAML = 'input_vcf: "x"\nsample_info: "x"\noutput_prefix: "x"\n'
PATCHED = 'df = pd.read_csv(input_tsv, sep="\\t", dtype=str)\n'
GENES_BED = "chr1\t100\t200\tGENE1\nchr2\t5\t50\tGENE2\n"


def _executable(path: Path, text: str) -> None:
    path.write_text("#!/bin/bash\n" + text)
    path.chmod(0o755)


class PgxTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

        self.checkout = self.root / "pgx_pilot_v0.2.2"
        (self.checkout / "resources").mkdir(parents=True)
        (self.checkout / "scripts").mkdir()
        (self.checkout / "config.yaml").write_text(CONFIG_YAML)
        (self.checkout / "Snakefile").write_text("")
        (self.checkout / "Snakefile.pypgx").write_text('PYPGX_VERSION = "0.27.0"\n')
        (self.checkout / "resources" / "ploidy_rules.txt").write_text("")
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

        # beacon glnexus output: GENE1 in chr1_001, GENE2 in chr2_001
        self.glnexus = self.root / "ANALYSIS" / "20261210_ANALYSIS01_GLNEXUS"
        (self.glnexus / "chunks").mkdir(parents=True)
        bed = [("chr1", 0, 500, "chr1_001"), ("chr1", 500, 1000, "chr1_002"), ("chr2", 0, 100, "chr2_001")]
        (self.glnexus / "chunks.bed").write_text("".join(f"{c}\t{s}\t{e}\t{n}\t{s}\t{e}\n" for c, s, e, n in bed))
        for *_, name in bed:
            for suffix in (".vcf.gz", ".vcf.gz.tbi", ".done"):
                (self.glnexus / "chunks" / f"{name}{suffix}").write_text("x")
        (self.glnexus.parent / "samples_id.txt").write_text("001\n002\n003\n")
        self.samples = self.root / "samples.tsv"
        self.samples.write_text("sample_id\tsex\tcountry_code\n001\tM\tES\n002\tF\tES\n")

    def write_scripts(self, run_af=True, run_pypgx=True):
        analysis = self.root / "ANALYSIS" / "20261211_ANALYSIS02_PGX"
        analysis.mkdir(exist_ok=True)
        settings = pgx.settings_from_values({
            "pgx_pilot_dir": self.checkout, "pgx_env": str(self.env),
            "pypgx_bundle": self.bundle, "af": {"max_parallel": 15},
        })
        return pgx.write_scripts(
            analysis_dir=analysis, input_path=self.glnexus, samples_tsv=self.samples,
            ref_fasta=self.ref, prefix="wgs100", run_af=run_af, run_pypgx=run_pypgx,
            settings=settings,
        )

    def test_inputs(self):
        self.samples.write_text("007\tF\tES\n")
        self.assertEqual([s.sample_id for s in pgx.parse_samples_tsv(self.samples)], ["007"])
        self.samples.write_text("001\tX\tES\n")
        with self.assertRaises(pgx.PgxError):
            pgx.parse_samples_tsv(self.samples)
        # GLnexus may still be running when the wrapper writes the pgx scripts
        (self.glnexus / "chunks" / "chr1_002.done").unlink()
        with self.assertLogs(pgx.log, "WARNING"):
            self.assertEqual(len(pgx.find_input_vcfs(self.glnexus)[0]), 3)
        for name in ("chunks", "chunks.bed"):
            subprocess.run(["rm", "-r", str(self.glnexus / name)], check=True)
        (self.glnexus / "lablog").write_text("")
        with self.assertRaisesRegex(pgx.PgxError, "run bash lablog there first"):
            pgx.find_input_vcfs(self.glnexus)

    def test_unpatched_scripts_are_rejected(self):
        (self.checkout / "scripts" / "generate_sex_map.py").write_text(
            PATCHED + 'df = pd.read_csv(input_tsv, sep="\\t", header=None)\n'
        )
        with self.assertRaisesRegex(pgx.PgxError, "generate_sex_map.py:2"):
            pgx.check_checkout(self.checkout, True, True)

    def test_write_scripts(self):
        analysis = self.write_scripts()
        self.assertEqual((analysis / "samples_id.txt").read_text(), "001\n002\n")
        self.assertEqual(len((analysis / "af" / "chunks.tsv").read_text().splitlines()), 3)
        self.assertIn("SUBSET=yes", (analysis / "pgx_af.sbatch").read_text())
        self.assertEqual(
            [line.split("\t")[0] for line in (analysis / "pypgx" / "input" / "vcfs_with_genes.tsv").read_text().splitlines()],
            ["chr1_001", "chr2_001"],
        )
        for name in ("pgx_af.sbatch", "pypgx.sbatch", "_01_pgx.sh", "_02_status_pgx.sh", "_03_report_pgx.sh"):
            self.assertNotIn("{{", (analysis / name).read_text(), name)
            subprocess.run(["bash", "-n", str(analysis / name)], check=True)
        with self.assertRaisesRegex(pgx.PgxError, "already has"):
            self.write_scripts()
        with self.assertRaisesRegex(pgx.PgxError, "nothing to run"):
            self.write_scripts(run_af=False, run_pypgx=False)

    def test_setup_service_lablog(self):
        service = self.root / "SERVICE"
        template = pgx.setup_service(
            service_dir=service, input_path=None, samples_tsv=self.samples, ref_fasta=self.ref,
            prefix="wgs100", run_af=True, run_pypgx=True,
        )
        self.assertEqual([p.name for p in template.iterdir()], ["lablog"])
        self.assertIn("glnexus=(../*_ANALYSIS01_GLNEXUS)", (template / "lablog").read_text())
        self.assertIn('mv ANALYSIS02_PGX "$(date', (service / "ANALYSIS" / "lablog_pgx").read_text())
        subprocess.run(["bash", "-n", str(service / "RESULTS" / pgx.RESULTS_LABLOG)], check=True)
        result = subprocess.run(["bash", "lablog"], cwd=template, capture_output=True, text=True)
        self.assertIn("expected one ../*_ANALYSIS01_GLNEXUS folder", result.stderr)


if __name__ == "__main__":
    unittest.main()
