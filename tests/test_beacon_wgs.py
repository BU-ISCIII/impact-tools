"""Tests for beacon wgs prepare: the three folders, rollback and the submit chain."""

import datetime as dt
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from impact_tools.beacon import annotate_sites, glnexus, pgx, wgs

PATCHED = 'df = pd.read_csv(input_tsv, sep="\\t", dtype=str)\n'


def _executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


class WgsFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = self.root = Path(tmp.name)
        self.service = root / "SERVICE"
        for folder in ("RAW", "ANALYSIS", "TMP", "REFERENCES"):
            (self.service / folder).mkdir(parents=True)
        for sample in ("001", "002", "003"):
            gvcf = self.service / "RAW" / f"{sample}.hard-filtered.gvcf.gz"
            gvcf.write_text("x")
            Path(f"{gvcf}.tbi").write_text("x")
        self.samples = root / "samples.tsv"
        self.samples.write_text("sample_id\tsex\tcountry_code\n001\tM\tES\n002\tF\tES\n")
        self.ref = self.service / "REFERENCES" / "hg38.fa"
        self.ref.write_text(">chr21\nN\n")
        Path(f"{self.ref}.fai").write_text("chr21\t46709983\t7\t60\t61\nchrX\t15000000\t1\t60\t61\n")
        for image in ("glnexus.sif", "bcftools.img"):
            (root / image).write_text("x")

        checkout = self.checkout = root / "pgx_pilot_v0.2.2"
        (checkout / "resources").mkdir(parents=True)
        (checkout / "scripts").mkdir()
        (checkout / "config.yaml").write_text('input_vcf: "x"\nsample_info: "x"\noutput_prefix: "x"\n')
        (checkout / "Snakefile").write_text("")
        (checkout / "Snakefile.pypgx").write_text('PYPGX_VERSION = "0.27.0"\n')
        (checkout / "resources" / "ploidy_rules.txt").write_text("")
        (checkout / "resources" / "target_genes.txt").write_text("GENE1\n")
        for script in pgx.PATCHED_SCRIPTS:
            (checkout / "scripts" / script).write_text(PATCHED)
        pgx_env = self.pgx_env = root / "pgx_env"
        (pgx_env / "bin").mkdir(parents=True)
        for tool in ("bcftools", "snakemake"):
            _executable(pgx_env / "bin" / tool, "#!/bin/bash\n")
        _executable(pgx_env / "bin" / "pypgx", "#!/bin/bash\nprintf 'chrX\\t12000000\\t12100000\\tGENE1\\n'\n")
        self.bundle = root / "pypgx-bundle"
        (self.bundle / "1kgp").mkdir(parents=True)

        snpeff = self.snpeff_env = root / "snpeff_v5.4"
        (snpeff / "bin").mkdir(parents=True)
        (snpeff / "share" / "snpeff-5.4.0a-0").mkdir(parents=True)
        (snpeff / "share" / "snpeff-5.4.0a-0" / "snpEff.config").write_text("")
        _executable(snpeff / "bin" / "snpEff", "#!/bin/bash\n")
        self.snpeff_data = root / "snpeff-5.4"
        (self.snpeff_data / "GRCh38.p14").mkdir(parents=True)
        (self.snpeff_data / "GRCh38.p14" / "snpEffectPredictor.bin").write_text("x")

    def prepare(self, **changes):
        arguments = dict(
            gvcf_dir=self.service / "RAW",
            samples_tsv=self.samples,
            ref_fasta=self.ref,
            chromosomes="chr21,chrX",
            chunk_mb=10,
            padding=5000,
            prefix="wgs100",
            run_pypgx=True,
            concat=False,
            output_dir=self.service / "ANALYSIS",
            glnexus_settings=glnexus.settings_from_values({
                "glnexus_image": self.root / "glnexus.sif",
                "bcftools_image": self.root / "bcftools.img",
                "tmp_dir": self.service / "TMP",
                "partition": "short_idx", "time": "12:00:00", "cpus": 10, "mem_gb": 120,
                "glnexus_mem_gb": 110, "max_parallel": 30, "gb_per_mb_per_sample": 0.003,
            }),
            pgx_settings=pgx.settings_from_values({
                "pgx_pilot_dir": self.checkout, "pgx_env": str(self.pgx_env),
                "pypgx_bundle": self.bundle,
            }),
            annotate_settings=annotate_sites.settings_from_values({
                "snpeff_env": self.snpeff_env, "snpeff_data": self.snpeff_data,
                "genome": "GRCh38.p14", "bcftools_image": self.root / "bcftools.img",
            }),
            today=dt.date(2026, 12, 11),
        )
        arguments.update(changes)
        return wgs.prepare(**arguments)


class PrepareTests(WgsFixture):
    def test_prepares_the_three_steps_before_anything_runs(self):
        folders = self.prepare()
        self.assertEqual(
            [folder.name for folder in folders],
            ["20261211_ANALYSIS01_GLNEXUS", "20261211_ANALYSIS02_PGX", "20261211_ANALYSIS03_ANNOTATION"],
        )
        gl, px, an = folders
        # GLnexus genotypes exactly the samples of the sheet, so PGx needs no subset
        self.assertEqual((gl / "samples_id.txt").read_text(), "001\n002\n")
        self.assertIn("SUBSET=no", (px / "pgx_af.sbatch").read_text())
        names = [line.split("\t")[3] for line in (gl / "chunks.bed").read_text().splitlines()]
        self.assertEqual([l.split("\t")[0] for l in (px / "af" / "chunks.tsv").read_text().splitlines()], names)
        self.assertEqual([l.split("\t")[0] for l in (an / "chunks.tsv").read_text().splitlines()], names)
        self.assertEqual(  # PyPGx only reads the chunk holding GENE1 (chrX 12 Mb)
            (px / "pypgx" / "input" / "vcfs_with_genes.tsv").read_text().split("\t")[0], "chrX_002"
        )
        self.assertTrue(json.loads((px / "pgx_metrics.json").read_text())["config"]["pending_input"])
        for script in (wgs.SUBMIT_SCRIPT, wgs.STATUS_SCRIPT):
            subprocess.run(["bash", "-n", str(self.service / "ANALYSIS" / script)], check=True)
        with self.assertRaisesRegex(wgs.WgsError, "already has a wgs run"):
            self.prepare()

    def test_a_failing_step_removes_the_folders_created(self):
        bad = pgx.settings_from_values({
            "pgx_pilot_dir": self.checkout, "pgx_env": str(self.pgx_env),
            "pypgx_bundle": self.root / "absent",
        })
        with self.assertRaisesRegex(pgx.PgxError, "PyPGx bundle"):
            self.prepare(pgx_settings=bad)
        self.assertEqual(sorted(p.name for p in (self.service / "ANALYSIS").iterdir()), [])

    def test_unknown_sample_fails_before_any_folder(self):
        self.samples.write_text("001\tM\tES\n999\tF\tES\n")
        with self.assertRaisesRegex(glnexus.GlnexusError, "999"):
            self.prepare()
        self.assertEqual(list((self.service / "ANALYSIS").iterdir()), [])


class SubmitChainTests(WgsFixture):
    def test_each_step_waits_for_the_previous_one(self):
        self.prepare()
        stubs = self.root / "stubs"
        stubs.mkdir()
        counter = self.root / "counter"
        counter.write_text("100")
        _executable(stubs / "sbatch", f"""#!/bin/bash
n=$(( $(cat {counter}) + 1 )); echo $n > {counter}
echo "$n $*" >> {self.root / "sbatch.log"}
echo $n
""")
        _executable(stubs / "squeue", "#!/bin/bash\n")
        env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"}
        result = subprocess.run(["bash", str(self.service / "ANALYSIS" / wgs.SUBMIT_SCRIPT)],
                                env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = {
            line.split()[-1]: line
            for line in (self.root / "sbatch.log").read_text().splitlines()
        }
        self.assertNotIn("--dependency", calls["glnexus.sbatch"])
        self.assertTrue(calls["glnexus.sbatch"].startswith("101 "))
        self.assertIn("--dependency=afterok:101", calls["pgx_af.sbatch"])
        self.assertIn("--dependency=afterok:101", calls["pypgx.sbatch"])
        self.assertIn("--dependency=afterok:102", calls["annotate.sbatch"])  # waits for AF/QC only
        self.assertNotIn("JOB ", result.stdout)
        self.assertIn("== Annotation", result.stdout)

    def test_finished_steps_submit_without_dependency(self):
        gl, px, _ = self.prepare()
        for name in (line.split("\t")[3] for line in (gl / "chunks.bed").read_text().splitlines()):
            (gl / "chunks" / f"{name}.done").write_text(f"{name}\t1\t1\n")
        stubs = self.root / "stubs"
        stubs.mkdir()
        _executable(stubs / "sbatch", f'#!/bin/bash\necho "$*" >> {self.root / "sbatch.log"}\necho 7\n')
        _executable(stubs / "squeue", "#!/bin/bash\n")
        env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"}
        result = subprocess.run(["bash", str(self.service / "ANALYSIS" / wgs.SUBMIT_SCRIPT)],
                                env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.root / "sbatch.log").read_text()
        self.assertIn("All chunks are done.", result.stdout)
        self.assertRegex(log.splitlines()[0], r"^--parsable --array=\S+ pgx_af.sbatch$")
        self.assertTrue(re.search(r"--dependency=afterok:7 .*annotate.sbatch", log))

    def test_status_script_runs(self):
        self.prepare()
        stubs = self.root / "stubs"
        stubs.mkdir()
        _executable(stubs / "squeue", "#!/bin/bash\n")
        env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"}
        result = subprocess.run(["bash", str(self.service / "ANALYSIS" / wgs.STATUS_SCRIPT)],
                                env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for line in ("chunks done: 0 / ", "AF/QC chunks done: 0 / ", "Annotation chunks done: 0 / "):
            self.assertIn(line, result.stdout)


if __name__ == "__main__":
    unittest.main()
