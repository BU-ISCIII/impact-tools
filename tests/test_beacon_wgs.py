"""Tests for beacon wgs: prepare, lablog_wgs, the submit chain and finish."""

import gzip
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from click.testing import CliRunner

from impact_tools.__main__ import cli
from impact_tools.beacon import pgx, wgs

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
        # gVCFs and reference outside the service: prepare links them into RAW and REFERENCES
        self.gvcfs = root / "gvcfs"
        for folder in (self.gvcfs, root / "refs"):
            folder.mkdir()
        for sample in ("001", "002", "003"):
            gvcf = self.gvcfs / f"{sample}.hard-filtered.gvcf.gz"
            gvcf.write_text("x")
            Path(f"{gvcf}.tbi").write_text("x")
        self.samples = root / "samples.tsv"
        self.samples.write_text("sample_id\tsex\tcountry_code\n001\tM\tES\n002\tF\tES\n")
        self.ref = root / "refs" / "hg38.fa"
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
        """beacon wgs prepare: service layout + lablogs (+ the DOC settings the CLI writes)."""
        arguments = dict(
            service_dir=self.service,
            gvcf_dir=self.gvcfs,
            samples_tsv=self.samples,
            ref_fasta=self.ref,
            chromosomes="chr21,chrX",
            chunk_mb=10,
            padding=5000,
            prefix="wgs100",
            run_pypgx=True,
            concat=False,
        )
        arguments.update(changes)
        analysis = wgs.prepare(**arguments)
        (self.service / "DOC" / "impact_tools_beacon.json").write_text(json.dumps({"beacon": {
            "glnexus": {
                "glnexus_image": str(self.root / "glnexus.sif"),
                "bcftools_image": str(self.root / "bcftools.img"),
            },
            "pgx": {"pgx_pilot_dir": str(self.checkout), "pgx_env": str(self.pgx_env),
                    "pypgx_bundle": str(self.bundle), "ref_fasta": str(self.ref)},
            "annotate": {"snpeff_env": str(self.snpeff_env), "snpeff_data": str(self.snpeff_data),
                         "bcftools_image": str(self.root / "bcftools.img")},
        }}))
        return analysis

    def env(self, sbatch_ids=True):
        """PATH with impact-tools (this checkout) and stand-ins for sbatch/squeue."""
        stubs = self.root / "stubs"
        if not stubs.exists():
            stubs.mkdir()
            repo = Path(__file__).resolve().parents[1]
            _executable(stubs / "impact-tools",
                        f'#!/bin/bash\nPYTHONPATH={repo} exec {sys.executable} -m impact_tools "$@"\n')
            counter = self.root / "counter"
            counter.write_text("100")
            _executable(stubs / "sbatch", f"""#!/bin/bash
n=$(( $(cat {counter}) + 1 )); echo $n > {counter}
echo "$n $*" >> {self.root / "sbatch.log"}
echo $n
""")
            _executable(stubs / "squeue", "#!/bin/bash\n")
            home = self.root / "home"
            (home / ".impact_tools").mkdir(parents=True)
            (home / ".impact_tools" / "extra_config.json").write_text(json.dumps(
                {"logs": {"default_outpath": str(self.root / "logs"), "modules_outpath": {}}}
            ))
        return {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "HOME": str(self.root / "home")}

    def run_bash(self, script, cwd):
        result = subprocess.run(["bash", script], cwd=cwd, env=self.env(), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def written_run(self):
        """prepare + bash lablog_wgs + bash lablog in each dated folder (nothing submitted)."""
        analysis = self.prepare()
        self.run_bash("lablog_wgs", analysis)
        folders = [wgs.read_steps(analysis)[key] for key in ("GLNEXUS", "PGX", "ANNOTATION")]
        for folder in folders:
            self.run_bash("lablog", folder)
        return folders


class PrepareTests(WgsFixture):
    def test_prepare_and_lablog_wgs(self):
        analysis = self.prepare()
        self.assertEqual(sorted(p.name for p in analysis.iterdir()), [
            "ANALYSIS01_GLNEXUS", "ANALYSIS02_PGX", "ANALYSIS03_ANNOTATION", "lablog_annotation",
            "lablog_glnexus", "lablog_pgx", "lablog_wgs", "samples.tsv", "samples_id.txt",
        ])
        # DOC only holds the configuration; nothing of the samples in the service root
        self.assertEqual([p.name for p in (self.service / "DOC").iterdir()], ["impact_tools_beacon.json"])
        self.assertFalse((self.service / "samples_id.txt").exists())
        # RAW: links to the gVCFs of the sample sheet only; REFERENCES: the reference
        self.assertEqual(sorted(p.name for p in (self.service / "RAW").iterdir()), [
            "001.hard-filtered.gvcf.gz", "001.hard-filtered.gvcf.gz.tbi",
            "002.hard-filtered.gvcf.gz", "002.hard-filtered.gvcf.gz.tbi",
        ])
        self.assertEqual((self.service / "REFERENCES" / "hg38.fa").resolve(), self.ref.resolve())
        self.assertTrue((self.service / "REFERENCES" / "hg38.fa.fai").is_symlink())
        lablog = (analysis / "ANALYSIS01_GLNEXUS" / "lablog").read_text()
        self.assertIn("--input ../../RAW", lablog)
        self.assertIn("--ref-fasta ../../REFERENCES/hg38.fa", lablog)
        for name in ("ANALYSIS01_GLNEXUS", "ANALYSIS02_PGX", "ANALYSIS03_ANNOTATION"):
            self.assertEqual([p.name for p in (analysis / name).iterdir()], ["lablog"])
        self.assertEqual((analysis / "samples_id.txt").read_text(), "001\n002\n")
        self.assertEqual([p.name for p in (self.service / "RESULTS").iterdir()], [wgs.RESULTS_LABLOG])

        self.run_bash("lablog_wgs", analysis)
        date = wgs.read_steps(analysis)["GLNEXUS"].name[:8]
        self.assertTrue(re.fullmatch(r"\d{8}", date))
        names = {p.name for p in analysis.iterdir()}
        self.assertLessEqual({f"{date}_ANALYSIS02_PGX", wgs.SUBMIT_SCRIPT, wgs.STATUS_SCRIPT}, names)
        self.assertNotIn("ANALYSIS02_PGX", names)


class SubmitChainTests(WgsFixture):
    def test_whole_chain_runs_each_lablog_and_waits_for_the_previous_step(self):
        analysis = self.prepare()
        self.run_bash("lablog_wgs", analysis)
        self.run_bash(wgs.SUBMIT_SCRIPT, analysis)
        steps = wgs.read_steps(analysis)
        sheet = (analysis / "samples.tsv").read_text()
        for step in ("GLNEXUS", "PGX"):
            link = steps[step] / "samples.tsv"
            self.assertEqual((link.is_symlink(), str(link.readlink())), (True, "../samples.tsv"))
        self.assertEqual((analysis / "samples.tsv").read_text(), sheet)  # not written through the links
        names = [l.split("\t")[3] for l in (steps["GLNEXUS"] / "chunks.bed").read_text().splitlines()]
        self.assertEqual([l.split("\t")[0] for l in (steps["ANNOTATION"] / "chunks.tsv").read_text().splitlines()], names)
        calls = {line.split()[-1]: line for line in (self.root / "sbatch.log").read_text().splitlines()}
        self.assertTrue(calls["glnexus.sbatch"].startswith("101 ") and "--dependency" not in calls["glnexus.sbatch"])
        self.assertIn("--dependency=afterok:101", calls["pgx_af.sbatch"])
        self.assertIn("--dependency=afterok:101", calls["pypgx.sbatch"])
        self.assertIn("--dependency=afterok:102", calls["annotate.sbatch"])
        self.assertIn("Annotation chunks done: 0 / ", self.run_bash(wgs.STATUS_SCRIPT, analysis).stdout)

        # resume: finished steps are not submitted again
        for name in names:
            (steps["GLNEXUS"] / "chunks" / f"{name}.done").write_text(f"{name}\t1\t1\n")
        (self.root / "sbatch.log").unlink()
        self.assertIn("All chunks are done.", self.run_bash(wgs.SUBMIT_SCRIPT, analysis).stdout)
        first = (self.root / "sbatch.log").read_text().splitlines()[0]
        self.assertTrue(first.endswith("pgx_af.sbatch") and "--dependency" not in first)


class FinishTests(WgsFixture):
    def finished_run(self):
        """A prepared run with every step finished and some leftovers."""
        gl, px, an = self.written_run()
        names = [line.split("\t")[3] for line in (gl / "chunks.bed").read_text().splitlines()]
        (gl / "jobs.txt").write_text("501\n502\n")
        for name in names:
            (gl / "chunks" / f"{name}.vcf.gz").write_text("joint genotypes")
            (gl / "chunks" / f"{name}.done").write_text(f"{name}\t60\t10\n")
            (gl / "chunks" / f"{name}.timing.tsv").write_text(f"{name}\t2\ttotal\t60\t10\n")
            chunk = px / "af" / "chunks" / name
            (chunk / "results" / "temp").mkdir(parents=True)
            (chunk / "results" / "temp" / "chr_map.txt").write_text("x" * 100)
            (chunk / ".snakemake").mkdir()
            (chunk / "results" / f"wgs100_{name}.full_sample_data.vcf.gz").write_text("keep")
            (chunk / "done").write_text(f"{name}\t30\t10\t8\n")
            out = an / "chunks" / name
            out.mkdir(parents=True)
            with gzip.open(out / f"{name}.annotated.vcf.gz", "wt") as handle:
                handle.write("##fileformat=VCFv4.2\n")
            (out / f"{name}.annotated.vcf.gz.tbi").write_text("x")
            (out / "COMPLETED").touch()
        (px / "pypgx" / "results" / "pgx").mkdir(parents=True)
        for name in pgx.PYPGX_OUTPUTS:
            (px / "pypgx" / "results" / "pgx" / f"{name}.csv").write_text("x")
        (px / "pypgx" / "input" / "pieces").mkdir()
        (px / "pypgx" / "done").write_text("pypgx\t100\t5\n")
        tmp = self.service / "TMP"
        (tmp / f"glnexus_{names[0]}_502" / "db").mkdir(parents=True)        # killed job of this run
        (tmp / f"glnexus_{names[0]}_999" / "db").mkdir(parents=True)        # another analysis
        return gl, px, an, names

    def invoke(self, *args):
        config = self.root / "config.json"
        config.write_text(json.dumps({"logs": {"default_outpath": str(self.root / "logs"),
                                               "modules_outpath": {}}}))
        return CliRunner().invoke(cli, ["--config-file", str(config), "beacon", "wgs", "finish",
                                        str(self.service / "ANALYSIS"), *args])

    def test_refuses_an_unfinished_run(self):
        gl, px, an, names = self.finished_run()
        (an / "chunks" / names[1] / "COMPLETED").unlink()
        (px / "pypgx" / "done").unlink()
        result = self.invoke("--yes")
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("Annotation: 1 chunk(s) without COMPLETED", result.output)
        self.assertIn("PyPGx: not finished", result.output)
        self.assertTrue((self.service / "TMP" / f"glnexus_{names[0]}_502").exists())

    def test_deletes_only_temporaries_and_delivers(self):
        gl, px, an, names = self.finished_run()
        result = self.invoke("--yes")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertFalse((self.service / "TMP" / f"glnexus_{names[0]}_502").exists())
        self.assertTrue((self.service / "TMP" / f"glnexus_{names[0]}_999").exists())
        chunk = px / "af" / "chunks" / names[0]
        self.assertFalse((chunk / "results" / "temp").exists() or (chunk / ".snakemake").exists())
        # results are never deleted
        self.assertTrue((gl / "chunks" / f"{names[0]}.vcf.gz").exists())
        self.assertTrue((chunk / "results" / f"wgs100_{names[0]}.full_sample_data.vcf.gz").exists())

        results = self.service / "RESULTS"
        subprocess.run(["bash", wgs.RESULTS_LABLOG], cwd=results, check=True, capture_output=True)
        delivery = next(results.glob("*_entrega01"))
        self.assertEqual(len(list((delivery / "annotated_sites").iterdir())), 2 * len(names))
        self.assertEqual(sorted(p.name for p in (delivery / "reports").iterdir()),
                         ["pgx_metrics.json", "pgx_report.html", "timing_glnexus.tsv"])
        self.assertEqual(
            wgs.rsync_command(delivery, "user@ws:/data/beacon/"),
            ["rsync", "-aL", "--partial", "--info=progress2", f"{delivery}/",
             f"user@ws:/data/beacon/{delivery.name}/"],
        )

if __name__ == "__main__":
    unittest.main()
