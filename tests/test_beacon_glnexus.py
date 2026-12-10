"""Tests for the GLnexus planning command (no Slurm or containers needed)."""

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
    "chrM": 16569,
}


class ChromosomeTests(unittest.TestCase):
    def test_ranges_and_single_names(self):
        self.assertEqual(
            glnexus.parse_chromosomes("chr20-chr22,chrX"),
            ("chr20", "chr21", "chr22", "chrX"),
        )
        self.assertEqual(len(glnexus.parse_chromosomes(glnexus.DEFAULT_CHROMOSOMES)), 24)

    def test_rejects_chrM_duplicates_and_bad_ranges(self):
        for spec in ("chrM", "chr1,chr1", "chr22-chr20", "chr1-chrX", "1-22", ""):
            with self.assertRaises(glnexus.GlnexusError, msg=spec):
                glnexus.parse_chromosomes(spec)


class ChunkTests(unittest.TestCase):
    def test_validated_833_layout_has_287_autosomal_chunks(self):
        chunks = glnexus.make_chunks(
            HG38, glnexus.parse_chromosomes("chr1-chr22"), 10, 5000
        )
        self.assertEqual(len(chunks), 287)
        self.assertEqual(
            len(glnexus.make_chunks(HG38, glnexus.parse_chromosomes(glnexus.DEFAULT_CHROMOSOMES), 10, 5000)),
            309,
        )

    def test_short_last_piece_is_merged_and_padding_clipped(self):
        chunks = glnexus.make_chunks({"chr1": 24_000_000}, ("chr1",), 10, 5000)
        self.assertEqual(
            [(c.name, c.start, c.end, c.pad_start, c.pad_end) for c in chunks],
            [
                ("chr1_001", 0, 10_000_000, 0, 10_005_000),
                ("chr1_002", 10_000_000, 24_000_000, 9_995_000, 24_000_000),
            ],
        )

    def test_long_last_piece_is_kept(self):
        chunks = glnexus.make_chunks({"chr1": 26_000_000}, ("chr1",), 10, 0)
        self.assertEqual([c.end for c in chunks], [10_000_000, 20_000_000, 26_000_000])

    def test_reference_order_and_missing_contig(self):
        chunks = glnexus.make_chunks({"chr2": 5, "chr1": 5}, ("chr1", "chr2"), 10, 0)
        self.assertEqual([c.chrom for c in chunks], ["chr2", "chr1"])
        with self.assertRaises(glnexus.GlnexusError):
            glnexus.make_chunks({"chr1": 5}, ("chrX",), 10, 0)


class InputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "RAW"
        self.raw.mkdir()
        for sample in ("001", "002", "003"):
            gvcf = self.raw / f"{sample}.hard-filtered.gvcf.gz"
            gvcf.write_bytes(b"x")
            Path(f"{gvcf}.tbi").write_bytes(b"x")
        self.list_file = Path(tmp.name) / "samples.txt"

    def test_folder_keeps_leading_zeros(self):
        folder, suffix, ids = glnexus.find_gvcfs(self.raw)
        self.assertEqual((folder, suffix, ids), (self.raw.resolve(), ".hard-filtered.gvcf.gz", ["001", "002", "003"]))

    def test_samples_subset_and_unknown_sample(self):
        self.list_file.write_text("003\n001\n")
        self.assertEqual(glnexus.find_gvcfs(self.raw, self.list_file)[2], ["003", "001"])
        self.list_file.write_text("001\n999\n")
        with self.assertRaisesRegex(glnexus.GlnexusError, "999"):
            glnexus.find_gvcfs(self.raw, self.list_file)

    def test_single_gvcf_and_missing_index(self):
        single = self.raw / "002.hard-filtered.gvcf.gz"
        self.assertEqual(glnexus.find_gvcfs(single)[2], ["002"])
        Path(f"{single}.tbi").unlink()
        with self.assertRaisesRegex(glnexus.GlnexusError, ".tbi missing for 002"):
            glnexus.find_gvcfs(self.raw)


class PrepareTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = Path(tmp.name) / "SERVICE"
        for folder in ("RAW", "ANALYSIS", "TMP", "REFERENCES"):
            (self.service / folder).mkdir(parents=True)
        for sample in ("S1", "S2"):
            gvcf = self.service / "RAW" / f"{sample}.hard-filtered.gvcf.gz"
            gvcf.write_bytes(b"x")
            Path(f"{gvcf}.tbi").write_bytes(b"x")
        self.ref = self.service / "REFERENCES" / "hg38.fa"
        self.ref.write_text(">chr21\nN\n")
        Path(f"{self.ref}.fai").write_text("chr21\t46709983\t7\t60\t61\nchr22\t50818468\t1\t60\t61\n")
        for image in ("glnexus.sif", "bcftools.img"):
            (self.service / image).touch()

    def settings(self, **changes):
        values = {
            "glnexus_image": self.service / "glnexus.sif",
            "bcftools_image": self.service / "bcftools.img",
            "glnexus_config": None,
            "tmp_dir": self.service / "TMP",
            "partition": "short_idx",
            "time": "12:00:00",
            "cpus": 10,
            "mem_gb": 120,
            "glnexus_mem_gb": 110,
            "max_parallel": 30,
            "gb_per_mb_per_sample": 0.003,
            "module_load": "singularity/3.7.1",
            **changes,
        }
        return glnexus.settings_from_values(values)

    def prepare(self, settings=None, sinfo="16 384000\n"):
        result = subprocess.CompletedProcess([], 0, stdout=sinfo)
        with patch.object(glnexus.shutil, "which", return_value="/usr/bin/sinfo"), \
                patch.object(glnexus.subprocess, "run", return_value=result):
            return glnexus.prepare_analysis(
                input_path=self.service / "RAW",
                samples_file=None,
                ref_fasta=self.ref,
                chromosomes="chr21-chr22",
                chunk_mb=10,
                padding=5000,
                output_dir=self.service / "ANALYSIS",
                settings=settings or self.settings(),
                today=glnexus.dt.date(2026, 12, 10),
            )

    def test_writes_analysis_folder(self):
        analysis = self.prepare()
        self.assertEqual(analysis.name, "20261210_ANALYSIS01_GLNEXUS")
        self.assertEqual((analysis / "samples_id.txt").read_text(), "S1\nS2\n")
        bed = (analysis / "chunks.bed").read_text().splitlines()
        self.assertEqual(len(bed), 10)  # chr21: 5 chunks (46.7 Mb), chr22: 5 (50.8 Mb, 0.8 merged)
        self.assertEqual(bed[-1].split("\t")[:4], ["chr22", "40000000", "50818468", "chr22_005"])
        self.assertIn("output_format: BCF", (analysis / "glnexus_config.yml").read_text())
        sbatch = (analysis / "glnexus.sbatch").read_text()
        self.assertNotIn("{{", sbatch)
        self.assertIn("module load singularity/3.7.1", sbatch)
        self.assertIn(f"GLNEXUS_CONFIG={analysis}/glnexus_config.yml", sbatch)
        self.assertIn("--array=\"${pending}%30\"", (analysis / "_01_glnexus.sh").read_text())
        self.assertTrue((analysis / "logs").is_dir() and (analysis / "chunks").is_dir())
        with self.assertRaisesRegex(glnexus.GlnexusError, "already exists"):
            self.prepare()

    def test_bash_scripts_are_valid(self):
        analysis = self.prepare()
        for name in ("glnexus.sbatch", "_01_glnexus.sh", "_02_status_glnexus.sh"):
            subprocess.run(["bash", "-n", str(analysis / name)], check=True)

    def test_symlinked_gvcfs_bind_their_target_folder(self):
        seq = self.service.parent / "SEQ"
        seq.mkdir()
        for sample in ("S1", "S2"):
            for suffix in ("", ".tbi"):
                link = self.service / "RAW" / f"{sample}.hard-filtered.gvcf.gz{suffix}"
                target = seq / link.name
                target.write_bytes(b"x")
                link.unlink()
                link.symlink_to(target)
        sbatch = (self.prepare() / "glnexus.sbatch").read_text()
        self.assertIn(f"--bind {seq.resolve()}", sbatch)

    def test_resource_checks(self):
        with self.assertRaisesRegex(glnexus.GlnexusError, "must be lower"):
            self.prepare(self.settings(glnexus_mem_gb=120))
        with self.assertRaisesRegex(glnexus.GlnexusError, "a short_idx node has"):
            self.prepare(sinfo="8 384000\n")
        with self.assertRaisesRegex(glnexus.GlnexusError, "of TMP needed"):
            self.prepare(self.settings(gb_per_mb_per_sample=1e9))
        with self.assertRaisesRegex(glnexus.GlnexusError, "Missing settings"):
            glnexus.settings_from_values({"glnexus_image": "x"})


if __name__ == "__main__":
    unittest.main()
