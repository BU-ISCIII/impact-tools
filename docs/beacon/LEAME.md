# De los gVCF de la cohorte al VCF anotado para Beacon

El flujo completo de `impact-tools beacon wgs` empieza con **un gVCF indexado por muestra** y produce **un VCF conjunto de sitios que pasan el control de calidad de PGx, anotados con SnpEff**. Los genotipos quedan disponibles en archivos por intervalo.

![Flujo WGS desde un gVCF por muestra hasta el VCF de sitios PASS anotado para Beacon](flujo-wgs.svg)

[Fuente editable del diagrama en Graphviz](flujo-wgs.dot).

Cada *chunk* es un intervalo del genoma y recibe **todas las muestras de la cohorte**. Por defecto, el flujo divide los cromosomas chr1-chr22, chrX y chrY en intervalos de 10 Mb y GLnexus genotipa cada uno con 5 kb de margen a cada lado donde lo permite el cromosoma. Después solo se guardan los registros del propio intervalo, así que los VCF de los trozos no se solapan.

## Qué preparar

| Entrada | Qué debe contener |
| --- | --- |
| gVCF de DRAGEN | Un `*.hard-filtered.gvcf.gz` por muestra, con su índice `.tbi` o `.csi`. |
| Hoja de muestras `samples.tsv` | `sample_id`, `sex` y `country_code`. |
| Referencia | FASTA compatible con los gVCF, su índice `.fai` y una base SnpEff del mismo ensamblaje. |
| Herramientas del HPC | Slurm, Singularity, imágenes de GLnexus y PGx, configuración de GLnexus, `bcftools`, SnpEff y espacio temporal en disco. |

## Dónde está cada resultado

Rutas relativas a la carpeta `ANALYSIS` del servicio.

| Para consultar | Archivo |
| --- | --- |
| Genotipos conjuntos de GLnexus | `<FECHA>_ANALYSIS01_GLNEXUS/chunks/<chunk>.vcf.gz` |
| Genotipos y anotaciones de QC de PGx | `<FECHA>_ANALYSIS02_PGX/af/chunks/<chunk>/results/<prefijo>_<chunk>.full_sample_data.vcf.gz` |
| Todos los sitios de PGx, con frecuencias agregadas | `<FECHA>_ANALYSIS02_PGX/af/chunks/<chunk>/results/<prefijo>_<chunk>.sites.all.vcf.gz` |
| Sitios que pasan QC y entran en SnpEff | `<FECHA>_ANALYSIS02_PGX/af/chunks/<chunk>/results/<prefijo>_<chunk>.sites.pass.vcf.gz` |
| Sitios PASS anotados, para Beacon | `<FECHA>_ANALYSIS03_ANNOTATION/chunks/<chunk>/<chunk>.annotated.vcf.gz` |
| Todos los sitios PASS anotados en un solo VCF (con `--concat`) | `<FECHA>_ANALYSIS03_ANNOTATION/concat/<prefijo>.annotated.vcf.gz` y su índice `.csi` |
| Resultados de PyPGx | `<FECHA>_ANALYSIS02_PGX/pypgx/results/pgx/merged_*.csv` |
| Informe de PGx | `<FECHA>_ANALYSIS02_PGX/pgx_report.html` |

Los VCF de sitios tienen ocho columnas, hasta `INFO`. El VCF final conserva los campos originales de PGx, como `AC`, `AN`, `AF` y `QC_STATUS`, y añade `INFO/ANN` con las consecuencias funcionales. Para consultar el genotipo de una muestra, abre el `full_sample_data` del intervalo correspondiente. Para confirmar que la concatenación y la validación han terminado, consulta `annotation/combined/COMPLETED` y `summary.json` en ese mismo directorio.

## Cómo entrar en el flujo

- **Desde los gVCF individuales.** `impact-tools beacon wgs prepare` prepara el servicio y `_01_wgs.sh` lanza los tres pasos encadenados. Referencia completa en inglés: [Guía del flujo completo](wgs.md).
- **Paso a paso, o solo una parte.** Por ejemplo, anotar una carpeta de PGx ya terminada con `impact-tools beacon annotate-sites -i ANALYSIS/<FECHA>_ANALYSIS02_PGX`. Referencia en inglés: [Guía de anotación y concatenación](annotated-sites.md).

En la ejecución previa de 833 muestras, PGx produjo 287 intervalos con 57 961 624 registros en `sites.all`. Los 46 008 740 registros de `sites.pass` recibieron `ANN`.

# Manual paso a paso de impact-tools: preprocesado de gVCF de DRAGEN para Beacon

Paso a paso previo a ingesta de variantes en AF Beacon.

El preprocesado tiene 3 pasos, que se ejecutan en Slurm (HPC):

| Paso | Comando | Qué hace |
| --- | --- | --- |
| 1. Genotipado | `impact-tools beacon glnexus` | Genotipado conjunto de los gVCF con GLnexus, en chunks de 10 Mb. |
| 2. Agregación | `impact-tools beacon pgx` | Frecuencias alélicas y control de calidad (pgx_pilot) y PyPGx (farmacogenética). |
| 3. Anotación | `impact-tools beacon annotate-sites` | Añade la anotación de SnpEff (`INFO/ANN`) a los sitios que pasan el control de calidad. **Es el que se ingesta en Beacon**|

Hay dos formas de ejecutarlo:

- **[Opción A: `wgs`](#opción-a-wrapper-wgs-recomendado) (recomendada).** Un solo comando prepara los tres pasos y los lanza encadenados: cada paso espera a que termine el anterior.
- **[Opción B: paso a paso](#opción-b-paso-a-paso).** Preparas y lanzas cada paso por separado. Útil para ejecutar solo uno (por ejemplo, solo genotipar) o para revisar cada resultado antes de seguir.

## Antes de empezar

**Activa el entorno.** En el HPC (y en la WS), activa el entorno de impact-tools:

```bash
micromamba activate impact-tools
```

Las rutas de las herramientas del HPC (referencia, imágenes, pgx_pilot, SnpEff) vienen ya configuradas por defecto.

**Entradas.** Necesitas:

- El input (`-i`): la carpeta con los **gVCF**: `<muestra>.hard-filtered.gvcf.gz` + su índice `.tbi`
- La **hoja de muestras `samples.tsv`** (`--samples-tsv`): incluye datos de sexo y país de nacimiento (`sample_id`, `sex` M/F, `country_code`). 

La hoja de muestras (`samples.tsv`) debe tener la siguiente estructura: <sample_id>TAB<sex>TAB<country_code>

```text
sample_id       sex     country_code
01010038        M       ES
01010039        M       ES
01010058        F       ES
```
Los identificadores deben coincidir con el nombre de los gVCF (`01010038.hard-filtered.gvcf.gz`). 
El código de país va en formato ISO 3166-1 alfa-2 (dos letras: `ES`, `PT`, `FR`…), que es el que piden pgx_pilot y la propuesta de GoE. 

Si los datos vienen en un Excel, ver [Generar la hoja de muestras](#generar-la-hoja-de-muestras).

**Carpeta del servicio.** Crea una carpeta para el servicio y entra en ella. Todos los comandos se ejecutan desde ahí:

```bash
# p. ej. en /data/ucct/bi/research/20261116_GOIMPACT_AB-MM-SM_C/ANALYSIS
mkdir wgs
cd wgs
```

## Opción A: wrapper `wgs` (recomendado)

### A.1. Preparar el servicio (HPC)

```bash
impact-tools beacon wgs prepare -i <ruta-a-los-gvcf> --samples-tsv samples.tsv
```

- `-i`: carpeta con los gVCF.
- `--samples-tsv`: hoja de muestras.
- `--prefix` (opcional): prefijo de los ficheros de PGx (`<prefix>_<chunk>.sites.pass.vcf.gz`). Por defecto, `pgx`.
- Otros opcionales: `--chromosomes` (por defecto `chr1-chr22,chrX,chrY`), `--no-pypgx` (no ejecuta PyPGx), `--concat` (además, une los VCF anotados en uno solo).

`prepare` no lanza nada a Slurm. Crea esta estructura de carpetas:

```text
wgs/
├── ANALYSIS/
│   ├── samples.tsv  samples_id.txt
│   ├── lablog_wgs  lablog_glnexus  lablog_pgx  lablog_annotation
│   ├── ANALYSIS01_GLNEXUS/lablog
│   ├── ANALYSIS02_PGX/lablog
│   └── ANALYSIS03_ANNOTATION/lablog
├── DOC/impact_tools_beacon.json     rutas y recursos de Slurm (editable)
├── RAW/                             enlaces a los gVCF
├── REFERENCES/                      enlaces a la referencia
├── RESULTS/lablog_beacon_results
└── TMP/
```

### A.2. Lanzar el análisis (HPC)

```bash
cd ANALYSIS
bash lablog_wgs
```

Pone la fecha a las tres carpetas (`ANALYSIS01_GLNEXUS` → `20261215_ANALYSIS01_GLNEXUS`…) y crea `_01_wgs.sh` y `_02_status_wgs.sh`.

```bash
bash _01_wgs.sh
```

Este comando ejecuta el `lablog` de cada carpeta y lanza a Slurm los tres pasos encadenados: cada uno espera a que termine el anterior.

Para seguir el progreso:

```bash
bash _02_status_wgs.sh
```

Si algo falla, corrige la causa y vuelve a lanzar `bash _01_wgs.sh`: solo lanza los chunks que no han terminado.

### A.3. Preparar la entrega y cerrar (HPC)

Cuando `_02_status_wgs.sh` muestre todo terminado en los tres pasos (309/309 con todos los cromosomas; con solo autosomas, 287/287):

```bash
cd ../RESULTS
bash lablog_beacon_results
```

Crea `<FECHA>_entrega01/` con enlaces a:

- `annotated_sites/`: VCF anotados por chunk, para el Beacon;
- `pypgx/`: resultados de PyPGx;
- `reports/`: informe de PGx, métricas y tiempos de GLnexus.

Siguiente paso: ejecuta el `finish` apuntando a la carpeta `ANALYSIS` que contiene todos los análisis individuales. 
Desde la carpeta raiz `wgs`:

```bash
cd ..
impact-tools beacon wgs finish ANALYSIS
```

Comprueba que todo ha terminado, actualiza los informes y borra los temporales (pide confirmación; nunca borra resultados).

Siguiente: [traer la entrega a la WS](#traer-la-entrega-a-la-ws).

## Opción B: paso a paso

Los tres pasos se preparan en la **misma carpeta de servicio**, uno detrás de otro. Cada paso toma como entrada la carpeta con fecha del paso anterior, así que hay que preparar el siguiente cuando el anterior ya tiene su carpeta con fecha.

Cada paso sigue siempre la misma secuencia:

```bash
impact-tools beacon <paso> prepare ...       # desde la carpeta del servicio
cd ANALYSIS
bash lablog_<paso>                           # pone la fecha a la carpeta del paso
cd <FECHA>_ANALYSIS0N_<PASO>
bash lablog                                  # escribe los scripts
bash _01_<paso>.sh                           # lanza a Slurm
bash _02_status_<paso>.sh                    # progreso
```

### B.1. Genotipado (HPC)

```bash
impact-tools beacon glnexus prepare -i <ruta-a-los-gvcf> --samples-tsv samples.tsv
cd ANALYSIS
bash lablog_glnexus
cd <FECHA>_ANALYSIS01_GLNEXUS
bash lablog
bash _01_glnexus.sh
bash _02_status_glnexus.sh
```

`--samples-tsv` es obligatorio si se incluyen chrX o chrY (por defecto, sí). Resultado: `chunks/<chunk>.vcf.gz`, el VCF conjunto de cada chunk.

### B.2. Agregación (HPC)

Desde la carpeta del servicio, con la carpeta de GLnexus como entrada. Puedes prepararlo y lanzarlo sin esperar a que termine GLnexus: cada tarea comprueba su chunk cuando empieza.

```bash
impact-tools beacon pgx prepare -i ANALYSIS/<FECHA>_ANALYSIS01_GLNEXUS --samples-tsv samples.tsv
cd ANALYSIS
bash lablog_pgx
cd <FECHA>_ANALYSIS02_PGX
bash lablog
bash _01_pgx.sh
bash _02_status_pgx.sh
```

Resultado por chunk, en `af/chunks/<chunk>/results/`: `sites.pass` (sitios que pasan el control de calidad), `sites.all` y `full_sample_data`. Y en `pypgx/results/pgx/`, los resultados de PyPGx. Para ver el informe: `bash _03_report_pgx.sh`.

### B.3. Anotación (HPC)

Desde la carpeta del servicio, con la carpeta de PGx como entrada:

```bash
impact-tools beacon annotate-sites prepare -i ANALYSIS/<FECHA>_ANALYSIS02_PGX
cd ANALYSIS
bash lablog_annotation
cd <FECHA>_ANALYSIS03_ANNOTATION
bash lablog
bash _01_annotation.sh
bash _02_status_annotation.sh
```

Resultado: `chunks/<chunk>/<chunk>.annotated.vcf.gz`.

### B.4. Preparar la entrega (HPC)

Cada `prepare` deja en `RESULTS` el lablog de entrega de su paso. Ejecuta los que necesites:

```bash
cd RESULTS
bash lablog_annotation_results     # annotated_sites/: VCF anotados, para el Beacon
bash lablog_pgx_results            # af_sites/, pypgx/, reports/
bash lablog_glnexus_results        # joint_genotypes/ (VCF conjuntos), reports/
```

Todos escriben en la misma `<FECHA>_entrega01/`. `impact-tools beacon wgs finish` es solo para la opción A: en la opción B, los temporales de Snakemake de PGx (`af/chunks/*/results/temp`, `.snakemake`) se quedan, aunque apenas ocupan.

## Traer la entrega a la WS

Desde la WS, por SSH (el HPC no puede conectarse a la WS):

Crea una carpeta de resultados en tu WS y a continuación, ejecuta:

```bash
rsync -aL --partial --info=progress2 -e "ssh -p 32122" <user>@portutatis03:/data/ucct/bi/research/<servicio>/wgs/RESULTS/<FECHA>_entrega01/ /home/<user>/<destino>/<FECHA>_entrega01/
```

- `-L` copia los ficheros reales, no los enlaces.
- `--partial` permite repetir el comando si se corta: continúa donde lo dejó.

Comprobación (con todos los cromosomas deben salir 618: 309 VCF + 309 índices):

```bash
ls /home/<user>/<destino>/<FECHA>_entrega01/annotated_sites | wc -l
```

## Ingestar en Beacon

```bash
impact-tools beacon ingest variants --dataset-id <dataset> --vcf-dir /home/<user>/<destino>/<FECHA>_entrega01/annotated_sites --dry-run
```

`--dataset-id` le indica el dataset en el que quieres ingestar las variantes. Este debe existir previamente (`impact-tools beacon ingest dataset`).
`--dry-run` valida la ingesta sin aplicarla. Si va bien, repite el comando sin `--dry-run`.

---

## Generar la hoja de muestras (`samples.tsv`)

1. Activa el entorno de impact-tools (lleva `pandas`) e instala `pycountry`, que trae la norma ISO 3166-1 completa con los nombres en inglés y en español (solo la primera vez):

   ```bash
   micromamba activate impact-tools
   pip install pycountry
   ```

2. Pasa el Excel a TSV, cambiando `muestras.xlsx` por tu fichero (`sheet_name=0` es la primera hoja). `dtype=str` conserva los ceros a la izquierda de los identificadores:

   ```bash
   python -c "import pandas as pd; pd.read_excel('muestras.xlsx', sheet_name=0, dtype=str).to_csv('muestras_raw.tsv', sep='\t', index=False)"
   ```

3. Mira en qué columna está cada dato:

   ```bash
   head -1 muestras_raw.tsv | tr '\t' '\n' | cat -n
   ```

   y apunta los números de las columnas de identificador, sexo y país:

   ```bash
   ID=1; SEX=2; COUNTRY=3
   ```

4. Genera la tabla de equivalencias `paises.tsv` a partir de los valores de la columna de país. Reconoce los nombres en inglés y en español, con o sin tildes y en mayúsculas o minúsculas (`España`, `ESPAÑA`, `Spain`), y los códigos que ya vengan como `ES` o `ESP`:

   ```bash
   COUNTRY=$COUNTRY python - <<'EOF'
   import csv, gettext, os, sys, unicodedata
   import pycountry

   def norm(text):
       text = unicodedata.normalize("NFKD", text.casefold().strip())
       return "".join(c for c in text if not unicodedata.combining(c))

   spanish = gettext.translation("iso3166-1", pycountry.LOCALES_DIR, languages=["es"])
   codes = {}
   for c in pycountry.countries:
       for name in (c.name, getattr(c, "official_name", ""), getattr(c, "common_name", ""),
                    spanish.gettext(c.name), c.alpha_2, c.alpha_3):
           if name:
               codes[norm(name)] = c.alpha_2

   col = int(os.environ["COUNTRY"]) - 1
   with open("muestras_raw.tsv", newline="") as f:
       rows = list(csv.reader(f, delimiter="\t"))[1:]
   values = sorted({r[col].strip() for r in rows if len(r) > col and r[col].strip()})
   with open("paises.tsv", "w") as out:
       for value in values:
           code = codes.get(norm(value))
           if code:
               out.write(f"{value}\t{code}\n")
           else:
               print(f"NO ENCONTRADO: {value}", file=sys.stderr)
   EOF
   ```

   Revisa la tabla con `cat paises.tsv`. Lo que no reconoce aparece como `NO ENCONTRADO`: son nombres que no son los oficiales de la norma, como `Holanda` (en la norma, `Países Bajos`), `Inglaterra` o `EEUU`. Añádelos a mano al final de la tabla, por ejemplo:

   ```bash
   printf 'Holanda\tNL\n' >> paises.tsv
   ```

5. Genera `samples.tsv`. Traduce el país con `paises.tsv` y el sexo a `M`/`F` (acepta `M`, `Male`, `Hombre`, `Varon`, `1`, `XY`, `F`, `Female`, `Mujer`, `2`, `XX`, sin distinguir mayúsculas):

   ```bash
   awk -F'\t' -v OFS='\t' -v id=$ID -v sx=$SEX -v co=$COUNTRY 'NR==FNR {map[$1]=$2; next} FNR==1 {print "sample_id","sex","country_code"; next} {s=toupper($sx); sex=(s~/^(M|MALE|HOMBRE|VARON|1|XY)$/)?"M":(s~/^(F|FEMALE|MUJER|2|XX)$/)?"F":""; c=($co in map)?map[$co]:""; if (sex==""||c=="") {print "SKIP: " $id " sex=" $sx " country=" $co > "/dev/stderr"; next} print $id, sex, c}' paises.tsv muestras_raw.tsv > samples.tsv
   ```

   Las muestras sin sexo reconocible o con un país que no está en `paises.tsv` no se incluyen y aparecen en pantalla como `SKIP`. Como la hoja define qué muestras se genotipan, corrígelas (en el Excel o en `paises.tsv`) y repite este paso.

6. Comprueba el resultado: la cabecera y las primeras muestras, el número de líneas (muestras + 1) y que todas las líneas tienen 3 columnas:

   ```bash
   head -3 samples.tsv
   wc -l < samples.tsv
   awk -F'\t' '{print NF}' samples.tsv | sort -u
   ```

7. Cópiala al HPC, a la carpeta del servicio:

   ```bash
   scp -P 32122 samples.tsv <user>@portutatis03:/data/ucct/bi/research/<servicio>/
   ```

