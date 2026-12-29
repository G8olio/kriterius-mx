# Migración controlada al IUS Electoral actual

## Fuente y alcance

- Portal oficial: https://sicje.te.gob.mx/IUSE/
- El antiguo endpoint en elecciones2021.te.gob.mx falla; no sustituirlo
  por una URL interna deducida ni reintentar un rechazo.
- El portal actual permite seleccionar fichas y descargar Word. El Tribunal
  documenta esa función en su [informe 2025–2026, p. 170](https://www.te.gob.mx/editorial_service/media/pdf/08122026184708691.pdf#page=170).
- La integración es **asistida y de comparación**, no una descarga
  automática ni una sustitución de la base. Se conserva el snapshot y su
  fecha original hasta disponer de un extracto completo comprobado, con
  revisión de todo cambio de identidad, vigencia, rubro, texto y detalles.
- La tarea semanal obsoleta pasa, en este cambio propuesto, a ejecución
  manual sobre una exportación oficial. Los errores de la API antigua
  no deben generar corridas recurrentes. No se deshabilita la consulta
  de Kriterius; el acervo permanente se sigue sirviendo localmente.

## Captura y comparación

1. Abrir IUS Electoral, fijar filtros y esperar a que el conteo final se
   estabilice. Si se pretende cotejar un año íntegro, seleccionar todas sus
   fichas y comprobar también los conteos separados Vigentes/No vigentes.
   Una selección parcial no constituye un corte de catálogo completo.
2. Descargar Word con la opción oficial y conservar el original sin editar.
   Registrar fecha, filtros y número de fichas seleccionadas. Para Todas,
   registrar el número comprobado de vigentes de esa misma selección.
3. Para notas de no vigencia, abrir el aviso de la ficha y anotar únicamente
   lo observado. El Word no incluye esos enlaces, los artículos relacionados
   ni los temas; no se interpretan campos ausentes como vacíos.

Ejemplo (exportación completa de 2026):

```bash
python comparar_ius_electoral.py captura-2026.docx \
  --fecha-observada 2026-12-29 --vigencia todas \
  --esperados 26 --vigentes-esperados 26 --anio 2026 \
  --informe informe-2026.json
```

Si la selección requiere varios lotes de Word del mismo corte, pasar todos
los archivos como argumentos posicionales y el total de fichas de la selección
en --esperados. Se rechazan duplicados también entre lotes; las huellas de
cada documento quedan enumeradas en el informe. En la Action manual, las
rutas se proporcionan separadas por coma.

Añadir `--observaciones observaciones.json` si se dispone de notas/enlaces
constatados en las fichas. Es una lista de objetos con tipo, clave, fuente
oficial y nota_vigencia y/o url_vigencia; no completar ligas que el portal no
muestre. Un informe se escribe sólo a un archivo nuevo y ajeno al acervo.

El informe identifica diferencias campo por campo, las diferencias de formato
de precedentes, identidades nuevas, no capturadas y campos no observados.
No altera JSONL ni metadatos. Los expedientes de precedentes no se confunden
con la resolución que deja sin vigencia un criterio. Ante documentos
truncados, claves duplicadas, conteos discrepantes o estructuras no
reconocidas, se rechaza el lote en vez de inferir datos.

## Validación experimental del 29 de diciembre de 2026

Cotejo directo del portal: 2,078 criterios en Todas, 1,502 en Vigentes.
Todas + año 2026 dio 26 fichas; Vigentes dio 26 y No vigentes, cero.
Exportación completa de esas 26 fichas (10 jurisprudencias, 16 tesis),
SHA-256:

`4ad197a88d38640c726586c25272af696dd7e0b10692111e5e012ad92cf1e9d0`

Comparadas contra las 26 fichas de ese año del snapshot de main:
coinciden identidad, tipo, vigencia, rubro, texto, sala, época, aprobación,
publicación y notas presentes. Los 19 cambios de precedentes detectados
son espacios antes de signos de puntuación (no se los suprime del
informe). No se acreditó cobertura de los campos no incluidos en Word.

Control de no vigentes del año 2016: 47/2016, 36/2016, 35/2016, exportación
SHA-256:

`25474f75f9fbb3467360e4b8e3aec95e2184fda4eb6bd42bfaf902c0d44b8f88`

Las tres coinciden por rubro, texto, vigencia, sala, época, aprobación,
publicación y motivo; sólo espacios antes de signos en precedentes.
Notas visibles en el portal: 47/2016, SUP-REC-1715/2018 y acumulado;
35/2016 y 36/2016, SUP-JRC-158/2018. La liga a la resolución de 47/2016
no estaba en el portal; la [resolución oficial, p. 29](https://www.te.gob.mx/portal/media/SentenciasN/pdf/Superior/SUP-REC-1715-2018.pdf#page=29)
corrobora esa asociación. No usar la liga de 35/2016 ni 36/2016 para
47/2016. El cotejo de los otros 2,049 criterios permanece pendiente.

## Criterios antes de promover un nuevo corte

- Captura completa con identidad y conteos reconciliados, no sólo los
  mismos totales; duplicados y ausencias deben resolverse explícitamente.
- Cotejar motivo, nota, resolución/liga, texto, publicación, precedentes,
  sala, época y campos de enriquecimiento. Las ausencias no son bajas.
- Conservar datos históricos y etiquetar con su fecha cualquier detalle
  que no haya podido verificarse. No elevar la fecha de corte por una
  revisión parcial. Revisar las diferencias y proponer un PR separado;
  no desplegar ni integrar automáticamente.

`python -m unittest test_comparar_ius_electoral` ejecuta pruebas sin red.
