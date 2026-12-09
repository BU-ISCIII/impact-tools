# De los gVCF de la cohorte al VCF anotado para Beacon

El flujo completo de `impact-tools beacon wgs` empieza con **un gVCF indexado por muestra** y produce **un VCF conjunto de sitios que pasan el control de calidad de PGx, anotados con SnpEff**. Los genotipos quedan disponibles en archivos por intervalo.

![Flujo WGS desde un gVCF por muestra hasta el VCF de sitios PASS anotado para Beacon](flujo-wgs.svg)

[Fuente editable del diagrama en Graphviz](flujo-wgs.dot).

Cada *chunk* es un intervalo del genoma y recibe **todas las muestras de la cohorte**. Por defecto, el flujo divide los autosomas en intervalos de 10 Mb y añade 10 kb de margen a cada lado donde lo permite el cromosoma. PGx normaliza con ese margen y asigna cada variante a su intervalo definitivo según la posición normalizada, antes de calcular frecuencias y aplicar QC.

## Qué preparar

| Entrada | Qué debe contener |
| --- | --- |
| gVCF de DRAGEN | Un `*.hard-filtered.gvcf.gz` por muestra, con su índice `.tbi` o `.csi`. Puedes indicar el directorio con `--gvcf-dir` o dar un TSV sin cabecera con ID y ruta absoluta mediante `--gvcf-list`. |
| `samples.tsv` | `sample_id`, `sex` y `country_code`. Admite `batch_id` y `ancestry_group` opcionales. |
| Referencia | FASTA compatible con los gVCF, su índice `.fai` y una base SnpEff del mismo ensamblaje. |
| Herramientas del HPC | Slurm, Singularity, imágenes de GLnexus y PGx, configuración de GLnexus, `bcftools`, SnpEff y espacio temporal en disco. |

## Dónde está cada resultado

Rutas relativas al directorio indicado en `--output-dir` del flujo WGS.

| Para consultar | Archivo |
| --- | --- |
| Genotipos conjuntos de GLnexus | `pgx-chunks/<chunk>/data/<release>_<chunk>.core.vcf.gz` |
| Genotipos y anotaciones de QC de PGx | `pgx-chunks/<chunk>/results/<release>_<chunk>.full_sample_data.vcf.gz` |
| Todos los sitios de PGx, con frecuencias agregadas | `pgx-chunks/<chunk>/results/<release>_<chunk>.sites.all.vcf.gz` |
| Sitios que pasan QC y entran en SnpEff | `pgx-chunks/<chunk>/results/<release>_<chunk>.sites.pass.vcf.gz` |
| Sitios PASS anotados de toda la cohorte | `annotation/combined/sites.pass.annotated.vcf.gz` y su índice `.csi` |

Los VCF de sitios tienen ocho columnas, hasta `INFO`. El VCF final conserva los campos originales de PGx, como `AC`, `AN`, `AF` y `QC_STATUS`, y añade `INFO/ANN` con las consecuencias funcionales. Para consultar el genotipo de una muestra, abre el `full_sample_data` del intervalo correspondiente. Para confirmar que la concatenación y la validación han terminado, consulta `annotation/combined/COMPLETED` y `summary.json` en ese mismo directorio.

## Cómo entrar en el flujo

- **Desde los gVCF individuales.** Usa `impact-tools beacon wgs prepare`, `submit` y `status`. [Guía del flujo completo](wgs.md).
- **Desde resultados PGx ya preparados.** Usa `impact-tools beacon annotate-sites` con el BED, los `sites.pass` indexados y el `done` de cada intervalo. [Guía de anotación y concatenación](annotated-sites.md).

En la ejecución previa de 833 muestras, PGx produjo 287 intervalos con 57 961 624 registros en `sites.all`. Los 46 008 740 registros de `sites.pass` recibieron `ANN`.
