"""Tests for beacon glnexus (no Slurm or containers needed)."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from impact_tools.beacon import glnexus

HG38 = {
    "chr1": 248956422, "chr2": 242193529, "chr3": 198295559, "chr4": 190214555,
    "chr5": 181538259, "chr6": 170805979, "chr7": 159345973, "chr8": 145138636,
    "chr9": 138394717, "chr10": 133797422, "chr11": 135086622, "chr12": 133275309,
    "chr13": 114364328, "chr14": 107043718, "chr15": 101991189, "chr16": 90338345,
    "chr17": 83257441, "chr18": 80373285, "chr19": 58617616, "chr20": 64444167,
    "chr21": 46709983, "chr22": 50818468, "chrX": 156040895, "chrY": 57227415,
}


class GlnexusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = Path(tmp.name) / "SERVICE"
        for folder in ("RAW", "REFERENCES", "TMP"):
            (self.service / folder).mkdir(parents=True)
        for sample in ("001", "002"):
            gvcf = self.service / "RAW" / f"{sample}.hard-filtered.gvcf.gz"
            gvcf.write_bytes(b"x")
            Path(f"{gvcf}.tbi").write_bytes(b"x")
        self.ref = self.service / "REFERENCES" / "hg38.fa"
        self.ref.write_text(">chr21\nN\n")
        Path(f"{self.ref}.fai").write_text("chr21\t46709983\t7\t60\t61\nchr22\t50818468\t1\t60\t61\n")
        for image in ("glnexus.sif", "bcftools.img"):
            (self.service / image).touch()

    def settings(self, **changes):
        return glnexus.settings_from_values({
            "glnexus_image": self.service / "glnexus.sif",
            "bcftools_image": self.service / "bcftools.img",
            "glnexus_config": None, "tmp_dir": self.service / "TMP",
            "partition": "short_idx", "time": "12:00:00", "cpus": 10, "mem_gb": 120,
            "glnexus_mem_gb": 110, "max_parallel": 30, "gb_per_mb_per_sample": 0.003,
            "module_load": "singularity/3.7.1", **changes,
        })

    def write_scripts(self, settings=None, sinfo="16 384000\n"):
        analysis = self.service / "ANALYSIS" / "20261210_ANALYSIS01_GLNEXUS"
        analysis.mkdir(parents=True, exist_ok=True)
        samples = analysis.parent / "samples_id.txt"
        samples.write_text("001\n002\n")
        result = subprocess.CompletedProcess([], 0, stdout=sinfo)
        with patch.object(glnexus.shutil, "which", return_value="/usr/bin/sinfo"), \
                patch.object(glnexus.subprocess, "run", return_value=result):
            return glnexus.write_scripts(
                analysis_dir=analysis, input_path=self.service / "RAW", samples_file=samples,
                ref_fasta=self.ref, chromosomes="chr21-chr22", chunk_mb=10, padding=5000,
                settings=settings or self.settings(),
            )

    def test_chromosomes_and_chunks(self):
        self.assertEqual(glnexus.parse_chromosomes("chr20-chr22,chrX"), ("chr20", "chr21", "chr22", "chrX"))
        for spec in ("chrM", "chr1,chr1", "chr22-chr20", "1-22"):
            with self.assertRaises(glnexus.GlnexusError, msg=spec):
                glnexus.parse_chromosomes(spec)
        # layout of the validated 833 run, and 309 with chrX/chrY
        self.assertEqual(len(glnexus.make_chunks(HG38, glnexus.parse_chromosomes("chr1-chr22"), 10, 5000)), 287)
        self.assertEqual(len(glnexus.make_chunks(HG38, glnexus.parse_chromosomes(glnexus.DEFAULT_CHROMOSOMES), 10, 5000)), 309)
        chunks = glnexus.make_chunks({"chr1": 24_000_000}, ("chr1",), 10, 5000)
        self.assertEqual(
            [(c.start, c.end, c.pad_start, c.pad_end) for c in chunks],
            [(0, 10_000_000, 0, 10_005_000), (10_000_000, 24_000_000, 9_995_000, 24_000_000)],
        )

    def test_find_gvcfs(self):
        raw = self.service / "RAW"
        self.assertEqual(glnexus.find_gvcfs(raw)[2], ["001", "002"])
        samples = self.service / "samples.txt"
        samples.write_text("002\n999\n")
        with self.assertRaisesRegex(glnexus.GlnexusError, "999"):
            glnexus.find_gvcfs(raw, samples)
        # chrX/chrY need the sex of every genotyped sample
        sheet = self.service / "samples.tsv"
        sheet.write_text("sample_id\tsex\tcountry_code\n001\tM\tES\n")
        self.assertIsNone(glnexus.check_sexes(("chr21",), None, ["001", "002"]))
        with self.assertRaisesRegex(glnexus.GlnexusError, "--samples-tsv"):
            glnexus.check_sexes(("chrX",), None, ["001"])
        with self.assertRaisesRegex(glnexus.GlnexusError, "without sex in .*: 002"):
            glnexus.check_sexes(("chrX",), sheet, ["001", "002"])
        Path(f"{raw / '002.hard-filtered.gvcf.gz'}.tbi").unlink()
        with self.assertRaisesRegex(glnexus.GlnexusError, ".tbi missing for 002"):
            glnexus.find_gvcfs(raw)

    def test_setup_service_and_scripts(self):
        template = glnexus.setup_service(
            service_dir=self.service, input_path=self.service / "RAW", samples_file=None,
            ref_fasta=self.ref, chromosomes="chr21-chr22", chunk_mb=10, padding=5000,
        )
        self.assertEqual([p.name for p in template.iterdir()], ["lablog"])
        self.assertIn("beacon glnexus scripts", (template / "lablog").read_text())
        self.assertIn('mv ANALYSIS01_GLNEXUS "$(date', (template.parent / "lablog_glnexus").read_text())
        subprocess.run(["bash", "-n", str(self.service / "RESULTS" / glnexus.RESULTS_LABLOG)], check=True)

        analysis = self.write_scripts()
        self.assertEqual(len((analysis / "chunks.bed").read_text().splitlines()), 10)
        self.assertFalse((analysis / "samples_id.txt").exists())  # the sbatch reads ../samples_id.txt
        # chrX/chrY config: the full one without the fields that depend on ploidy
        full, xy = (analysis / "glnexus_config.yml").read_text(), (analysis / glnexus.XY_CONFIG).read_text()
        for field in glnexus.PLOIDY_FIELDS:
            self.assertIn(f"orig_names: [{field}]", full)
            self.assertNotIn(f"orig_names: [{field}]", xy)
        self.assertEqual(full.count("orig_names:") - xy.count("orig_names:"), len(glnexus.PLOIDY_FIELDS))
        self.assertIn(f"SAMPLES={analysis.parent / 'samples_id.txt'}", (analysis / "glnexus.sbatch").read_text())
        for name in ("glnexus.sbatch", "_01_glnexus.sh", "_02_status_glnexus.sh"):
            self.assertNotIn("{{", (analysis / name).read_text())
            subprocess.run(["bash", "-n", str(analysis / name)], check=True)
        with self.assertRaisesRegex(glnexus.GlnexusError, "already has its scripts"):
            self.write_scripts()

    def test_resource_checks(self):
        with self.assertRaisesRegex(glnexus.GlnexusError, "must be lower"):
            self.write_scripts(self.settings(glnexus_mem_gb=120))
        with self.assertRaisesRegex(glnexus.GlnexusError, "a short_idx node has"):
            self.write_scripts(sinfo="8 384000\n")
        with self.assertRaisesRegex(glnexus.GlnexusError, "of TMP needed"):
            self.write_scripts(self.settings(gb_per_mb_per_sample=1e9))


if __name__ == "__main__":
    unittest.main()
