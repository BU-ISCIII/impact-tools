"""Copy SnpEff's ANN into the original sites-only VCF records.

Usage: python3 annotate_merge.py ORIGINAL.vcf ANNOTATED.vcf EXPECTED OUTPUT.vcf

Every original record is written unchanged except for the added ;ANN=...
SnpEff must return the same records in the same order (CHROM POS ID REF ALT).
Records without ANN are kept and counted (warning); the chunk fails only if
it has records and none of them got ANN, or if the record count differs from
EXPECTED. Prints "<records> <with_ANN>".
"""

import sys
from itertools import zip_longest

ANN_PREFIX = "##INFO=<ID=ANN,"


def read_header(handle):
    header = []
    for line in handle:
        if line.startswith("#CHROM\t"):
            if len(line.rstrip("\n").split("\t")) != 8:
                sys.exit("Expected an 8-column sites-only VCF")
            return header, line
        if not line.startswith("##"):
            break
        header.append(line)
    sys.exit("Missing #CHROM header line")


def main(original_path, annotated_path, expected, output_path):
    expected = int(expected)
    total = with_ann = 0
    with open(original_path) as original, open(annotated_path) as annotated, \
            open(output_path, "w") as output:
        original_header, columns = read_header(original)
        annotated_header, _ = read_header(annotated)
        ann_header = [line for line in annotated_header if line.startswith(ANN_PREFIX)]
        if any(line.startswith(ANN_PREFIX) for line in original_header):
            sys.exit("The input VCF already declares ANN")
        if expected and len(ann_header) != 1:
            sys.exit("Expected one ANN definition in the SnpEff output")
        output.writelines(original_header)
        output.writelines(ann_header)
        output.write(columns)

        for left, right in zip_longest(original, annotated):
            if left is None or right is None:
                sys.exit("SnpEff changed the number of records")
            old, new = (line.rstrip("\n").split("\t") for line in (left, right))
            if len(old) != 8 or len(new) != 8 or old[:5] != new[:5]:
                sys.exit("Record identity changed at {}:{}".format(*old[:2]))
            if any(tag.partition("=")[0] == "ANN" for tag in old[7].split(";")):
                sys.exit("Input record already has ANN at {}:{}".format(*old[:2]))
            ann = [tag for tag in new[7].split(";") if tag.startswith("ANN=")]
            if len(ann) > 1:
                sys.exit("ANN repeated at {}:{}".format(*old[:2]))
            if ann and ann[0] not in ("ANN=.", "ANN="):
                old[7] = ann[0] if old[7] == "." else old[7] + ";" + ann[0]
                with_ann += 1
            output.write("\t".join(old) + "\n")
            total += 1

    if total != expected:
        sys.exit(f"Record count {total} differs from the expected {expected}")
    if total and not with_ann:
        sys.exit("The chunk has records but none of them got ANN")
    if with_ann < total:
        print(f"WARNING: {total - with_ann} of {total} records without ANN", file=sys.stderr)
    print(total, with_ann)


if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit(__doc__)
    main(*sys.argv[1:])
