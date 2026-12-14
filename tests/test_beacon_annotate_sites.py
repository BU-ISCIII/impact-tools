"""Tests for beacon annotate-sites: scripts, the ANN merge and one full task.

The task test runs the generated annotate.sbatch with small stand-ins for snpEff
and the bcftools Singularity image, so the bash flow (expected count, merge,
compression, summary, COMPLETED) is exercised without SnpEff, bcftools or Slurm.
"""

import gzip
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from impact_tools.beacon import annotate_sites as annotation

HEADER = (
    "##fileformat=VCFv4.2\n"
    '##INFO=<ID=QC_STATUS,Number=1,Type=String,Description="PGx QC">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
)
MERGE = Path(annotation.__file__).parent / "resources" / "templates" / "annotate_merge.py"


def record(pos: int, info: str = "QC_STATUS=PASS") -> str:
    return f"chr1\t{pos}\t.\tA\tG\t99\t.\t{info}\n"


def annotated(text: str, skip: set[int] = frozenset()) -> str:
    """What SnpEff returns: ANN header + ANN on every record not in skip."""
    lines = []
    for line in text.splitlines(keepends=True):
        if line.startswith("#CHROM"):
            lines.append('##INFO=<ID=ANN,Number=.,Type=String,Description="Annotation">\n')
        if not line.startswith("#"):
            fields = line.rstrip("\n").split("\t")
            if int(fields[1]) not in skip:
                fields[7] += ";ANN=G|upstream_gene_variant"
            line = "\t".join(fields) + "\n"
        lines.append(line)
    return "".join(lines)


def _executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


class MergeScriptTests(unittest.TestCase):
    def test_merge(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)

        def merge(original, snpeff, expected):
            (folder / "in.vcf").write_text(original)
            (folder / "ann.vcf").write_text(snpeff)
            return subprocess.run(
                [sys.executable, str(MERGE), str(folder / "in.vcf"), str(folder / "ann.vcf"),
                 str(expected), str(folder / "out.vcf")],
                capture_output=True, text=True,
            )

        original = HEADER + record(10) + record(20, ".")
        result = merge(original, annotated(original), 2)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "2 2"))
        out = (folder / "out.vcf").read_text()
        self.assertIn("QC_STATUS=PASS;ANN=G|upstream_gene_variant", out)
        self.assertIn("\t.\tANN=G|upstream_gene_variant\n", out)  # INFO "." replaced, not ".;ANN"
        # records without ANN are a warning, a changed record is an error
        result = merge(original, annotated(original, skip={20}), 2)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "2 1"))
        self.assertIn("WARNING: 1 of 2 records without ANN", result.stderr)
        changed = annotated(original).replace("\tA\tG\t", "\tA\tT\t")
        self.assertIn("identity changed", merge(original, changed, 2).stderr)


class AnnotateFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

        self.env = self.root / "snpeff_v5.4"
        (self.env / "bin").mkdir(parents=True)
        (self.env / "share" / "snpeff-5.4.0a-0").mkdir(parents=True)
        (self.env / "share" / "snpeff-5.4.0a-0" / "snpEff.config").write_text("data.dir = ./data/\n")
        # snpEff stand-in: ANN on every record except POS 20
        _executable(self.env / "bin" / "snpEff", f"""#!/bin/bash
vcf="${{@: -1}}"
exec {sys.executable} -c 'import sys; sys.path.insert(0, "{Path(__file__).parent}")
from test_beacon_annotate_sites import annotated
sys.stdout.write(annotated(open(sys.argv[1]).read(), skip={{20}}))' "$vcf"
""")
        self.data = self.root / "snpeff-5.4"
        (self.data / "GRCh38.p14").mkdir(parents=True)
        (self.data / "GRCh38.p14" / "snpEffectPredictor.bin").write_text("x")
        self.image = self.root / "bcftools-1.20.img"
        self.image.write_text("x")

        # beacon pgx output: two AF/QC chunks, chr1_001 with 2 PASS records
        self.pgx = self.root / "20261211_ANALYSIS02_PGX"
        for name, records in (("chr1_001", record(10) + record(20)), ("chr1_002", "")):
            results = self.pgx / "af" / "chunks" / name / "results"
            results.mkdir(parents=True)
            with gzip.open(results / f"glnexus_833_{name}.sites.pass.vcf.gz", "wt") as handle:
                handle.write(HEADER + records)
            (results / f"glnexus_833_{name}.sites.pass.vcf.gz.tbi").write_text("x")
            n = records.count("\n")
            (self.pgx / "af" / "chunks" / name / "done").write_text(f"{name}\t5\t{n + 1}\t{n}\n")
        (self.pgx / "pgx_metrics.json").write_text(json.dumps({
            "config": {"prefix": "glnexus_833", "run_af": True},
            "chunks": ["chr1_001", "chr1_002"],
        }))
        self.analysis_root = self.root / "ANALYSIS"
        self.analysis_root.mkdir()

    def settings(self, **changes):
        values = {
            "snpeff_env": self.env, "snpeff_data": self.data, "genome": "GRCh38.p14",
            "bcftools_image": self.image, "module_load": None, **changes,
        }
        return annotation.settings_from_values(values)

    def prepare(self, input_path=None, kind="sites.pass", concat=False, settings=None):
        """The lablog of the dated folder: beacon annotate-sites scripts."""
        analysis = self.analysis_root / "20261211_ANALYSIS03_ANNOTATION"
        analysis.mkdir(exist_ok=True)
        return annotation.write_scripts(
            analysis_dir=analysis, input_path=input_path or self.pgx, kind=kind, concat=concat,
            settings=settings or self.settings(),
        )


class ScriptTests(AnnotateFixture):
    def test_write_scripts(self):
        with self.assertRaisesRegex(annotation.AnnotateError, "SnpEff database not found"):
            self.prepare(settings=self.settings(genome="GRCh37"))
        analysis = self.prepare(concat=True)
        rows = [line.split("\t") for line in (analysis / "chunks.tsv").read_text().splitlines()]
        self.assertEqual([row[0] for row in rows], ["chr1_001", "chr1_002"])
        self.assertTrue(rows[0][2].endswith("af/chunks/chr1_001/done"))
        for name in ("annotate.sbatch", "annotate_concat.sbatch", "_01_annotation.sh", "_02_status_annotation.sh"):
            self.assertNotIn("{{", (analysis / name).read_text(), name)
            subprocess.run(["bash", "-n", str(analysis / name)], check=True)
        with self.assertRaisesRegex(annotation.AnnotateError, "already has its scripts"):
            self.prepare()

    def test_setup_service_lablog(self):
        service = self.root / "SERVICE"
        template = annotation.setup_service(service_dir=service, input_path=None, kind="sites.pass", concat=True)
        self.assertEqual([p.name for p in template.iterdir()], ["lablog"])
        self.assertIn("pgx=(../*_ANALYSIS02_PGX)", (template / "lablog").read_text())
        self.assertIn('mv ANALYSIS03_ANNOTATION "$(date', (service / "ANALYSIS" / "lablog_annotation").read_text())
        subprocess.run(["bash", "-n", str(service / "RESULTS" / annotation.RESULTS_LABLOG)], check=True)
        unwritten = template.parent / "20261211_ANALYSIS02_PGX"
        unwritten.mkdir()
        (unwritten / "lablog").write_text("")
        with self.assertRaisesRegex(annotation.AnnotateError, "run bash lablog there first"):
            annotation.find_inputs(unwritten, "sites.pass")


class TaskTests(AnnotateFixture):
    def stubs(self) -> Path:
        stubs = self.root / "stubs"
        stubs.mkdir()
        # singularity exec [--cleanenv] [--bind X]... IMAGE bcftools ARGS
        _executable(stubs / "singularity", """#!/bin/bash
while [ "$1" != bcftools ]; do shift; done; shift
case "$1" in
  view) out=""; while [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; last=$1; shift; done
        gzip -c "$last" > "$out"; echo x > "$out.tbi" ;;
  index) gzip -dc "${@: -1}" | grep -vc '^#' || true ;;
esac
""")
        _executable(stubs / "sbatch", '#!/bin/bash\necho "sbatch $*" >&2\necho 4242\n')
        _executable(stubs / "squeue", "#!/bin/bash\n")
        return stubs

    def test_annotate_task_end_to_end(self):
        analysis = self.prepare()
        env = {**os.environ, "PATH": f"{self.stubs()}:{os.environ['PATH']}",
               "SLURM_ARRAY_TASK_ID": "1", "SLURM_JOB_ID": "77", "SLURM_TMPDIR": str(self.root)}
        result = subprocess.run(["bash", str(analysis / "annotate.sbatch")], env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = analysis / "chunks" / "chr1_001"
        self.assertTrue((out / "COMPLETED").is_file())
        summary = (out / "summary.tsv").read_text().splitlines()[1].split("\t")
        self.assertEqual(summary[:3], ["chr1_001", "2", "1"])  # 2 records, 1 with ANN
        self.assertIn("WARNING: 1 of 2 records without ANN", result.stderr)
        with gzip.open(out / "chr1_001.annotated.vcf.gz", "rt") as handle:
            body = [line for line in handle if not line.startswith("#")]
        self.assertEqual(body, [record(10, "QC_STATUS=PASS;ANN=G|upstream_gene_variant"), record(20)])

        # empty chunk: SnpEff is skipped, header kept
        env["SLURM_ARRAY_TASK_ID"] = "2"
        result = subprocess.run(["bash", str(analysis / "annotate.sbatch")], env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((analysis / "chunks" / "chr1_002" / "summary.tsv").read_text().splitlines()[1].split("\t")[1], "0")


if __name__ == "__main__":
    unittest.main()
