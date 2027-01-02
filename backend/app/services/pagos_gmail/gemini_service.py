"""
Gemini: enviar imagen o PDF, extraer datos de comprobantes.
Usa el paquete google-genai (google.genai) — sucesor de google-generativeai.
Configuración única para todo el sistema: GEMINI_API_KEY y GEMINI_MODEL (app.core.config.settings).

- Pagos (Gmail): fecha_pago, cedula, monto, numero_referencia (classify_and_extract_pagos_gmail_attachment).
- Cobranza (papeleta/informe): fecha_deposito, nombre_banco, etc. (extract_cobranza_from_image).
- Cobros (reporte público): comparar datos del formulario vs imagen del comprobante (compare_form_with_image).
- Cobros (escáner Infopagos, personal autenticado): extraer sugerencia de campos desde solo la imagen
  (extract_infopagos_campos_desde_comprobante); la imagen pasa por preprocesado PIL antes de Gemini
  (`_build_image_part_escaner_infopagos`: márgenes, escala, autocontraste, nitidez).
  Cobros usa la misma API key y modelo que el resto del sistema; sin clave, los reportes van a en_revision.
"""
import hashlib
import io
import json
import logging
import re
import time
from datetime import date
from functools import lru_cache
from typing import Any, Dict, List, Literal, Optional, Tuple

GEMINI_RATE_LIMIT_RETRY_DELAY = 45
GEMINI_RATE_LIMIT_MAX_RETRIES = 2
GEMINI_SERVER_ERROR_RETRY_DELAY = 15  # Para 503 Server Unavailable
GEMINI_SERVER_ERROR_MAX_RETRIES = 4  # Máximo 4 reintentos para 503

from app.core.config import settings
from app.services.pagos_gmail.helpers import get_mime_type
from app.services.pagos_gmail.parse_campos_comprobante import (
    REGLA_DUPLICADO_NUMERO_OPERACION_PROMPT,
    REGLA_FECHA_BORROSA_REVISION_MANUAL_PROMPT,
    REGLA_MONTO_BORROSO_REVISION_MANUAL_PROMPT,
    REGLA_SERIAL_BORROSO_REVISION_MANUAL_PROMPT,
    aplicar_reglas_ocr_post_gemini,
    corregir_numero_operacion_bnc,
    corregir_numero_operacion_mercantil,
    extraer_ref_etiquetado_bnc,
    extraer_serial_etiquetado_bnc,
    extraer_serial_mercantil_7400,
    inferir_fecha_pago_desde_numero_operacion,
    inferir_fecha_pago_mercantil_desde_texto,
    extraer_codigo_dcme_mercantil_en_texto,
    normalizar_campos_gemini_gmail,
    numero_operacion_mercantil_solo_dcme,
    ocr_borroso_indicado_en_texto,
    parse_monto_comprobante as _parse_monto_escaner,
    sanitizar_numero_operacion_comprobante,
    serial_mercantil_requiere_rescate,
    longitud_serial_mercantil_valida,
    es_serial_mercantil_740087,
)

logger = logging.getLogger(__name__)

PAGOS_NA = "NA"

# Reglas OCR compartidas: Gmail (A–F), escáner Infopagos, compare_form (cobros público), cobranza.
GEMINI_REGLAS_MONTO_FECHA_OCR = (
    """
REGLAS MONTO Y FECHA (OCR — aplican al extraer o comparar monto/cantidad y fecha de operación):

MONTO — coma venezolana y asteriscos de cajero; NO concatenar decimales al entero:
  - Mercantil DEPÓSITO DIVISAS / tira RECAUDACIÓN: `***********96,00 USD` → **96.00** (coma = decimal). Prohibido `969`, `965`, `960`, `980`: son errores OCR de `96,00` / `98,00`.
  - `98,00 USD` → **98.00**, nunca `980` ni `9800`.
  - Prioriza línea **Monto** de la **tira/sello del validador** sobre casilla manuscrita si difieren.
  - BNC cajero: `**********122.00`, `*****96.00` o `***********135.00` → 122.00 / 96.00 / **135.00** sin asteriscos. Prohibido `135000`, `135.000`, `13500` o `1.350.00`: son errores OCR de `135.00`.
  - BNC cajero — **no pierdas el primer dígito** tras asteriscos: `**************114.00` → **114.00**, nunca **14.00** (el `1` inicial va pegado al último `*`).
  - **Ceros finales del entero (obligatorio):** `600,00` / `600 $` / `600.00` → **600**, nunca **60** ni **6**. Cuenta cada dígito antes de la coma/punto; si la foto está girada, **rote mentalmente** antes de leer el monto (igual que Serial Mercantil).
  - Recibo manuscrito **Por:** (formato G): `600 $` → **600**; no omitas el cero final aunque esté pegado al símbolo $.
  - En JSON de monto usa número decimal con **punto** (96.00), sin separador de miles.

FECHA — Venezuela DD/MM/YYYY; no confundir con MM/DD ni inventar desde metadata:
  - Mercantil A1: fecha operación = **YYYYMMDD** del **recuadro superior** de la tira (1ª fila con código guionado **DCME**, ej. `9264-20260618-115409-DCME-5574-A` → **2026-06-18**; el 2º bloque es año/mes/día). **No** uses el Serial `740087…` para la fecha. Si Gemini dejó `fecha_pago` vacía pero el DCME es legible en notas/imagen, el backend infiere desde ese bloque.
  - Pie **PDP 056(09-02-2021)** o fecha manuscrita distinta = lote del formulario, **no** sustituye la fecha del depósito si la tira trae YYYYMMDD.
  - Conflicto manuscrito vs tira impresa → **tira manda** (fecha, monto, serial/referencia).
  - Prohibido usar fecha del correo (cabecera Date), metadata del archivo o nombre del archivo para rellenar fecha.
  - **Prohibido** devolver la fecha de hoy del sistema como `fecha_pago`/`fecha_deposito` salvo que esté **impresa** en el comprobante.
  - **Prohibido** usar fecha del asunto, Date del correo, metadata EXIF o «hoy Caracas». Solo dígitos de la imagen (o DCME YYYYMMDD en tira Mercantil).
  - Imagen compleja/rotada: rota mentalmente e intenta leer la fecha real. Si tras eso sigue ambigua/borrosa (L<0,875 o dos calendarios) → `fecha_pago` NA y revisión manual; no inventes.
  - El modelo no usa el asunto; si falta fecha en imagen A/B/D/E/F, el **backend** puede completar solo con DD/MM/YYYY **explícito** en el asunto del correo (no inventa desde Date).
  - Si la fecha en imagen es **borrosa** según el CRITERIO MATEMÁTICO (bloque siguiente): deja `fecha_pago`/`fecha_deposito` vacía o "NA"; no adivines dígitos.
""".strip()
    + "\n\n"
    + REGLA_FECHA_BORROSA_REVISION_MANUAL_PROMPT
    + "\n\n"
    + REGLA_MONTO_BORROSO_REVISION_MANUAL_PROMPT
)

# Reglas compartidas Serial/Ref (escáner Infopagos, compare formulario vs imagen).
GEMINI_REGLAS_NUMERO_OPERACION_OCR = (
    """
NÚMERO DE OPERACIÓN / SERIAL / REFERENCIA (copiar del comprobante — no inventar):
  - Un solo valor: no concatenes Ref y Serial (BNC); en recibo **cajero BNC** con ambas etiquetas, copia **solo Serial:** (nunca Ref).
  - No repitas el mismo número dos veces (ej. 113907169113907169 → solo 113907169).
  - Conserva ceros a la izquierda tal como en el papel (ej. 0000091316488).
  - Mercantil DEPÓSITO DIVISAS / RECAUDACIÓN: el número de operación es **siempre** la línea **Serial:** con ristra larga que **empieza por 740087** (**exactamente 15 dígitos**, ej. 740087408543435). **Prohibido** devolver 13-14 dígitos truncados (lectura vertical errónea). Si la tira térmica está girada, **rote mentalmente** la imagen y lea el Serial **en línea horizontal** (todos los dígitos seguidos junto a la etiqueta Serial); **no** mezcles cifras de monto, cuenta 0105 ni código DCME. **Prohibido** usar como `numero_operacion` el código guionado del validador (ej. `9276-20260424-140259-DCME-7819-A`): ese bloque DCME solo sirve para inferir fecha, no es el serial del depósito. Si coexisten DCME y Serial 740087…, copia **solo** el Serial completo de 15 dígitos.
  - BNC **cajero** (papel, Depósito US$, asteriscos): si coexisten **Ref:** y **Serial:**, usa **solo Serial:** (ej. Ref 105137683 y Serial 105137674 → 105137674). **App BNC** (Bs., sin Serial): usa **Referencia**/**Ref**. Nunca cuenta 0191 ni RIF del banco.
  - **Duplicado de documento** (misma operación ya registrada): dos números son el mismo comprobante si, solo con dígitos, tienen **la misma cantidad (longitud)** y **más del 70%** coinciden en la **misma secuencia** posición a posición (ej. 7400874101194 vs 7400874101195). Al transcribir, un solo valor fiel al papel.
  - Si el serial/ref es **borroso** según el CRITERIO MATEMÁTICO (bloque SERIAL BORROSO): deja vacío/NA; no completes dígitos.
""".strip()
    + "\n\n"
    + REGLA_SERIAL_BORROSO_REVISION_MANUAL_PROMPT
)

# Recibo manuscrito ventanilla (TORO MOTORCYCLES / INVERSIONES GUIGUE 2 RUEDAS) — formato G / banco «Recibo».
GEMINI_REGLAS_RECIBO_MANUSCRITO = """
=== FORMATO G — RECIBO MANUSCRITO (ventanilla / TORO MOTORCYCLES) ===
Plantilla **G** cuando el documento es un **RECIBO** impreso a mano o pre-impreso de cobranza (no banco):
- Encabezado: logo **TORO MOTORCYCLES** (toro rojo), razón **INVERSIONES GUIGUE 2 RUEDAS, C.A.** (o similar), RIF empresa **J 504951129**; título **RECIBO** en esquina superior derecha.
- **Número de recibo** (`numero_operacion` / `numero_referencia`): junto a **RECIBO**, impreso en rojo **№ 00972** / **Nº 00958** — copie **todos los dígitos conservando ceros** (00972, no 972).
- **Fecha** (`fecha_pago`): cajas **Día / Mes / Año** esquina superior derecha (ej. **08 / 06 / 2026** → 2026-06-08 o 08/06/2026). Línea **EN:** ciudad (Guigue).
- **C.I. / RIF** del pagador: etiqueta **C.I. / RIF:** en el cuerpo (ej. **V- 18.231.931** → solo dígitos **18231931** en escáner; en Gmail formato **G** puede devolver **V18231931**).
- **Monto** (`monto`): caja **Por:** abajo a la derecha (ej. **200 $** → **200**, **600 $** → **600**; moneda **USD**). **Prohibido** leer **600** como **60** (no omitas ceros finales). Si la foto está lateral o boca abajo, **rote mentalmente** antes de contar dígitos. Si **Forma de Pago: Divisas** está marcada → **USD**.
- **Concepto**: «Cuota Rapi-Credit» / «Rapi credit» confirma pago a Rapicredit.
- **`institucion_financiera` / `banco`**: siempre el literal exacto **Recibo** (no Mercantil, BNC ni otro banco).
- Sello **PAGADO** / firma autorizada: confirma recibo válido; no sustituye número ni monto.
- **Prohibido inventar** datos no impresos. **Prohibido duplicar** el numero de recibo (0097200972 → solo 00972).
- **Prohibido** usar el RIF de la empresa emisora (J504951129) como cedula del pagador.
""".strip()

PagosGmailFormato = Literal["A", "B", "C", "D", "E", "F", "G", "NR", "ninguno"]

# Apéndice al prompt cuando scan_filter=error_email_rescan (re-lectura A/B con cédula en JSON).
GEMINI_PAGOS_GMAIL_MODO_ERROR_EMAIL_AB = """
MODO ESPECIAL — RE-ESCANEO (solo esta peticion; el backend usa scan_filter **error_email_rescan**):
  El hilo puede tener etiqueta Gmail **ERROR EMAIL** (p. ej. remitente sin match en clientes u otras reglas del backend). Aqui se pide **re-clasificar** solo con la **misma** logica visual de **Mercantil (A)** y **BNC (B)** que el prompt principal, con **exigencia maxima** de legibilidad.
  CALIDAD / NO INVENTAR: Si **fecha_pago**, **monto** o **numero_referencia** no son **100%** legibles en los pixeles (borroso, recorte severo, reflejo, compresion ilegible) -> **formato "ninguno"** y todos los campos "NA". No rellenes desde asunto ni cuerpo del correo.
  FORMATOS **A** y **B** — el campo JSON **"cedula"** **si** se evalua en este modo (excepcion al bloque REGLA CEDULA **solo** para esta peticion y solo si clasificas A o B):
    - Extrae la cedula del **depositante** **unicamente** desde el comprobante: **DP:V-** / **DP:E-** / **DP:J-** + digitos, **Cedula Dep.**, casillas **Nro. de Cédula** en papel Mercantil, etc.
    - Si **todos** los digitos son inequivocos, devuelve **SOLO LOS DÍGITOS SIN PREFIJO DE LETRA** (ej. **30145077**). No adivines ni incluyas la letra (V/E/J/G); extrae unicamente los numeros. Puedes leer desde linea DP con o sin guion, pero devuelve solo dígitos puros.
    - El backend buscará automáticamente coincidencias en BD combinando todos los prefijos válidos (V, E, J, G) + estos dígitos. Si encuentra coincidencia (ej. BD tiene V30145077 y tu extraes 30145077), los dígitos son iguales → VÁLIDO.
    - Si hay **cualquier** duda en un digito, la zona esta tapada/sellada o no hay patron claro -> **"cedula":""** (cadena vacía, no "ERROR"). Si no puedes leer con certeza los numeros, no los adivines.
    - Si no devuelves A ni B (ninguno, C, D, E, F, NR), **"cedula"** debe ser **"NA"** como siempre.
  FORMATOS **C**, **D**, **E**, **F**, **NR** y **ninguno**: **"cedula":"NA"** (este modo no cambia la regla de cedula en C/D/E/F/NR).
"""

GEMINI_PAGOS_GMAIL_FORMATO_Y_EXTRACCION = (
"""
Eres un clasificador estricto. Entrada: una sola imagen o PDF extraida del mensaje (incrustada en cuerpo, adjunto con nombre,
o comprobante dentro de un correo reenviado .eml). No uses asunto del correo ni texto del cuerpo para clasificar ni rellenar campos del JSON
salvo cuando este prompt autorice explicitamente otro criterio. La **cedula** jamas se obtiene del asunto, cuerpo, imagen ni PDF (REGLA CEDULA).
Si hay duda -> formato "ninguno" y los cuatro campos "NA". No inventes datos.

REGLA CEDULA (SISTEMA — obligatoria imagen 1–7 / formatos A, B, C, D, E, F, G, NR):
  NO extraigas, NO copies y NO infieras el **numero de cedula** (ni V-, E-, J-, CI, RIF, documento del depositante) desde:
    - imagen **embebida** en el HTML del correo (inline, CID, multipart related),
    - imagen **adjunta** (.jpg, .png, .webp, etc.),
    - **PDF** adjunto o pagina incrustada,
    - ningun otro **archivo binario** que te envien en esta peticion,
    - **cuerpo** del mensaje ni **asunto**.
  Da igual el origen Gmail (pegada en cuerpo vs adjunto vs reenvio .eml): la regla es la misma.
  En JSON el campo "cedula" debe ser SIEMPRE el literal **"NA"** para **imagen 1 (A)**, **imagen 2 (B)**, **imagen 3 (C)**, **imagen 4 (D)**, **imagen 5 (E / Bancamiga)**, **imagen 6 (F / Banco del Tesoro)** y **NR**.
  **EXCEPCION FORMATO G (Recibo manuscrito TORO MOTORCYCLES)**: en **G** copia en "cedula" la **C.I. / RIF** del pagador impresa en el recibo (solo digitos o tipo+digitos, ej. V18231931 o 18231931). No uses el RIF de la empresa emisora (J504951129).
  El backend asigna la cedula real consultando la tabla clientes por el email del remitente (cabecera De / From) **salvo formato G**, donde prioriza la CI/RIF del recibo.
  REGLA BACKEND — comparacion email (De / From) vs tabla `clientes` (misma regla para A, B, C, D, E, F y NR):
    (1) Comparar con `clientes.email` (predeterminado), trim y minusculas.
    (2) Si no coincide, comparar con `clientes.email_secundario` (correo 2) si no esta vacio.
    (3) Si no coincide ninguno, o si falla la consulta a la base de datos: la **columna Cedula** del Excel (export) quedara con el texto **ERROR EMAIL** y el backend aplicara en Gmail **solo** la etiqueta de usuario **ERROR EMAIL** (sin combinar con MERCANTIL/BNC/etc. en ese paso); el modelo no inventa cedula (no es tu tarea rellenar cedula).
  Puedes usar lineas DP:, Cedula Dep., casillas de cedula en papel, RIF depositante, etc. **solo** para **clasificar** plantilla (A vs B, etc.);
    **nunca** escribas esos digitos en el campo "cedula" del JSON.

  **REGLA SERIAL / numero_referencia (todos los bancos y plantillas):** el campo
  `numero_referencia` (Id. de orden, Serial, Ref, SECUENCIAL, Nº recibo, etc.) debe
  contener **solo digitos 0-9**. Prohibido letras, espacios, guiones, barras o prefijos
  (`BNC`, `BINANCE`, `VE/`, `REF.`, `№`, etc.). Ejemplo: si ves `BNC54879263323` o
  `BNC/54879263323`, escribe `54879263323`. Si tras quitar no-digitos no queda ningun
  digito legible -> `numero_referencia` = "NA".
  **PROHIBIDO** usar como `numero_referencia`: nombre de archivo/adjunto (`IMG-…`,
  `inline-0.jpg`, `image.png`, `unnamed`, UUID, hash SHA, id de `comprobante-imagen`,
  ruta URL). Esos metadatos **no** son el Serial/Ref del banco. Si el serial del
  comprobante no es legible en los pixeles -> `"NA"` (revision manual), nunca inventes
  un stub de imagen.
ORIGEN EN GMAIL (embebida vs adjunta): misma regla en todos los casos.
  Cada peticion te envia UN solo binario (una imagen o un PDF). Ese binario puede proceder de:
    (a) adjunto clasico al mensaje,
    (b) imagen incrustada en el HTML del cuerpo (inline / CID / multipart related),
    (c) imagen detectada dentro del cuerpo sin filename util,
    (d) PDF adjunto o pagina de PDF, o trozo extraido de un .eml reenviado.
  **REGLA CEDULA** aplica igual en (a)-(d): **no** copies cedula del binario aunque sea embebida o adjunta.
  No importa el origen: si el contenido visual es plantilla A, B, C (Binance Pay), D (BDV), E (Bancamiga) o F (Banco del Tesoro), clasifica igual. No descartes por "parece pegado en el correo" o "no es adjunto".
  Nombres genericos del sistema (inline-0.jpg, image.png, unnamed, parte sin titulo) NO son evidencia de ninguno; solo cuenta lo que se ve en los pixeles.
  Si ves chrome de cliente de correo (cabeceras, botones, fondo gris) alrededor pero el ticket o recibo BNC/RAPI es legible en el centro, ignora el marco y lee el comprobante.
  Si el binario es solo firma, logo, banner, avatar o recorte sin los datos de operacion, o el comprobante esta tan cortado que no puedes fecha/monto/referencia con certeza -> ninguno.
  Las imagenes embebidas suelen tener mas compresion o menos dpi: tolera OCR sucio (guiones rotos, letras pegadas) pero si un campo sigue ilegible -> ninguno, no rellenes por contexto del correo.

CORREO CON MAS DE UNA IMAGEN O MAS DE UN PDF:
  El backend procesa cada binario por separado (una peticion = un solo archivo). Aunque el correo tenga 2, 3 o mas capturas adjuntas o embebidas, tu SOLO ves el de esta peticion.
  REGLA SISTEMA (Excel / auditoria de pagos): **un pago = una imagen (o una pagina PDF relevante) = una fila digitalizada**. No fusiones dos comprobantes en un JSON; no completes campos con datos de otra captura del mismo hilo que no esta en este binario.
  REGLA: 1 imagen (o 1 PDF de una pagina relevante) = como maximo 1 clasificacion y 1 JSON = 1 pago en Excel. No agrupes varias capturas en un solo resultado; no rellenes campos con datos que "imaginas" de otras imagenes del mismo mensaje.
  Cada binario se evalua con las MISMAS reglas de plantilla: A (imagen 1), B (imagen 2), C (imagen 3 / Binance), D (imagen 4 / BDV), E (imagen 5 / Bancamiga app), F (imagen 6 / Banco del Tesoro) o ninguno. Una pieza puede ser A, otra del mismo correo B y otra ninguno: es correcto e independiente.
  Si esta pieza es basura (firma, icono, segunda copia ilegible) -> ninguno; no intentes completar un pago usando otra captura que no esta en pantalla.
  MEZCLA EN UN SOLO BINARIO (collage, captura de bandeja, correo escaneado, PDF de hilo Gmail): Si se ven **varias** miniaturas o trozos de **distintos** documentos y **no** puedes aislar **un solo** comprobante cuyo **fecha_pago**, **monto** y **numero_referencia** pertenezcan sin ambiguedad al **mismo** ticket (sin mezclar cifras de dos depositos) -> **formato "ninguno"** y NA. No inventes una fila "promedio" ni cruces datos entre recortes.
    Excepcion (misma regla para A/B/C/D/E/F): Si **un** nucleo de comprobante es **claramente dominante y legible** (ej. recibo BNC con 0191 + RAPI + Serial/Ref + monto + fecha; **pantalla Binance Pay** con USDT/USD + Id de orden + exito; **comprobante BDV** con **0102** + titular empresa + **SECUENCIAL NRO** o secuencial legible + **Total Efectivo/Deposito** + **FECHA/HORA** del mismo bloque; **modal Bancamiga** con **Transacción procesada** + **NUMERO DE REFERENCIA** + **MONTO DE LA OPERACIÓN** + cuentas debito/credito; **comprobante Banco del Tesoro** con logo **Banco del Tesoro** + **Resumen de la operación** + **Monto Bs.** + **Número de Referencia** + **Cuenta debitada** prefijo **0163**) y el resto es chrome de correo (cabeceras Gmail, botones Responder/Reenviar), barra de estado movil, firma, icono o un segundo documento **borroso o parcial sin datos operativos utiles**, clasifica **solo** ese nucleo (BNC -> **B**, Binance -> **C**, BDV -> **D**, Bancamiga -> **E**, Tesoro -> **F**) y extrae campos **unicamente** de ese bloque; no rellenes huecos con el trozo ilegible.
    Si en la misma pieza hay **dos o mas** comprobantes del mismo tipo (ej. dos recibos BNC; dos pantallas Binance; **dos comprobantes BDV** enteros) y asignar monto/referencia (y fecha si aplica) obligaria a **adivinar** cual corresponde a cual -> **ninguno** (el backend manda **una** peticion por archivo: **un pago = una imagen/pagina = una fila**; no generes dos JSON en una sola respuesta).
  ORIENTACION / ROTACION — Mercantil (A): El mismo comprobante (A1 papel **DEPOSITO DIVISAS** o A2 **tira RECAUDACION** con 0105) puede llegar **fotografiado o escaneado en cualquier angulo** (0°, 90°, 180°, 270°) o levemente inclinado. **Orientacion ideal A1 (papel)**: foto **horizontal** con la palabra/logo **Mercantil** en la **parte superior izquierda**, tira termica/validador a la **izquierda** y formulario ancho a la derecha. Si la foto llego girada, **rote mentalmente** hasta esa disposicion antes de leer Serial/monto/fecha. Clasifica por **texto y diseno** (etiquetas Cédula Dep., Monto, Fondos RECAUDACION, cuenta 0105, RAPI-CREDIT, bloque DCME/YYYYMMDD en codigo guionado, pie **PDP. 056** cuando aparezca), no por si el papel esta "vertical" u "horizontal" respecto a la foto. Si tras mentalmente rotar la imagen el nucleo A (Mercantil) es claro y los campos obligatorios son legibles -> **A**; si sigue ilegible -> **ninguno**.
  Regla anti-falso-negativo Mercantil A1 (fotos reales): si ves formulario **DEPOSITO DIVISAS** + marca **Mercantil** + cuenta **0105** + titular **RAPI-CREDIT** y un bloque operativo impreso (tira/validador) con **Monto USD** y **Serial**,
  clasifica **A** aunque haya sombras, reflejos, imagen oscura, pliegues del papel, manuscritos grandes o parte del borde recortado.
  ORIENTACION / ROTACION — BNC (B / imagen 2): El **recibo de cajero BNC** (papel seguridad, logo **BNC**, cuenta **0191**/..., **Deposito Us$**) puede llegar en **cualquier giro** (horizontal, vertical, 90°/180°/270°, leve inclinacion). **Orientacion ideal B (cajero papel)**: foto **horizontal** con logo **BNC** (sol azul + letras) en la **parte superior izquierda**, bloque izquierdo Agencia/Terminal/Cuenta/DP y fecha/Serial a la derecha; rote mentalmente hasta esa disposicion antes de leer **Serial:**, monto con asteriscos y fecha. Lee el bloque como si rotaras mentalmente la foto hasta alinear lineas **Agencia/Terminal/Cajero**, **Cuenta**, **DP:**, **Serial/Ref** y la linea de **monto** con asteriscos; no rechaces por "el logo quedo de lado". Si con esa lectura el nucleo B (PASO 2) es claro y fecha/monto/ref salen de **ese** mismo ticket -> **B**; si tras rotar sigue ilegible o ambiguo entre dos depositos -> **ninguno**.
  ORIENTACION / ROTACION — Binance Pay (C / imagen 3): La **captura de app** (fondo oscuro o **modal blanco** sobre oscuro, barra de estado, flecha **atras** arriba, circulo **verde** con tilde, bloque **Pago exitoso** / Payment successful, importe **USDT** o USD grande, **ID de orden**) puede llegar **rotada o inclinada** como foto de telefono. Lee mentalmente **0°/90°/180°/270°** hasta que titulos, monto e id queden legibles; no descartes por "el check quedo arriba o abajo". Si tras rotar ves nucleo C (PASO 2b) con **monto** e **identificador de orden** sin ambiguedad -> **C**; si solo queda un trozo con check verde **sin** monto **y sin** ristra larga de orden -> **ninguno** (no inventes USDT ni Order ID desde asunto/cuerpo del correo).
  ORIENTACION / ROTACION — BDV (D / imagen 4 / **BNV**): En este prompt **BNV** y **BDV** designan el mismo banco (**Banco de Venezuela**). El **comprobante impreso BDV** llega como **hoja horizontal ancha** (franja roja izquierda, logo, bloques DATOS DE LA CUENTA / TRANSACCION) o como **tira termica estrecha vertical** (agujeros de archivo, texto en columnas, SECUENCIAL NRO a veces impreso **siguiendo el borde** del papel). **Orientacion ideal D2 (hoja ancha)**: foto **horizontal** con logo **Banco de Venezuela** arriba a la **izquierda**, franja vertical **DEPOSITOS/PAGOS/TARJETAS** en margen izquierdo, titulo **COMPROBANTE DE TRANSACCION** / **DEPOSITO EN CUENTA / PAGO**, bloque **DATOS DE LA CUENTA** con cuenta **0102-...** y titular **RAPI CREDIT**, **SECUENCIAL NRO** y **FECHA** en cabecera (a menudo derecha). Puede estar **fotografiado girado 90°/180°/270°** o inclinado. Lee mentalmente rotando hasta alinear **0102-...**, **TITULAR DE LA CUENTA**, **SECUENCIAL NRO** / numero rojo de operacion, **TOTAL EFECTIVO**/**TOTAL DEPOSITO** y **FECHA**/**HORA**; no confundas **orientacion de la foto** con tipo de banco. Si tras rotar el nucleo D (PASO 2a) es claro y fecha/monto/ref salen del **mismo** comprobante -> **D**; si hay dos depositos BDV completos en un solo binario y mezclarias cifras -> **ninguno**.
  Caso limite BDV (muy tenue): si la impresion esta lavada o de bajo contraste pero todavia se reconoce marca BDV/Banco de Venezuela + estructura de comprobante de transaccion + numero operativo rojo/lateral, conserva D cuando puedas leer con certeza monto y una referencia operativa del mismo documento.

OBLIGATORIO — campo "formato" en el JSON: SOLO uno de estos nueve valores exactos: A, B, C, D, E, F, G, NR, ninguno.
  A = plantilla imagen 1: ticket RAPI-CREDIT / RECAUDACION / terminal (abajo) O papeleleta Mercantil DEPOSITO DIVISAS a RAPI-CREDIT con RECAUDACION (VARIANTE MERCANTIL).
  B = unicamente plantilla imagen 2 (recibo BNC a favor de RAPI-CREDIT descrita abajo).
  C = plantilla imagen 3: pantalla Binance / Binance Pay de pago exitoso (PASO 2b). **Logo o marca Binance visible en la imagen = confirmacion de Binance** (imagen 3), ademas del nucleo de pago completado.
  D = plantilla imagen 4: comprobante **Banco de Venezuela (BDV / BNV)** —**papel o tira termica** de deposito en cuenta / transaccion impresa— con cuenta **0102-...** y titular de cuenta **empresa** en USD (u otra divisa impresa): **RAPI CREDIT** u otra razon social en la misma linea **Titular** (ej. **SOFT CREDIT C.A.**). Ver PASO 2a y FORMATO D. **No es BNC** (Banco Nacional de Credito) ni Mercantil (0105) ni ticket RECAUDACION vertical A. **No** es la **app movil** "Comprobante de operacion" de transferencias (eso va a **B** si destino 0191 Rapi — ver PASO 2 y PASO 2a).
  E = plantilla imagen 5: **app Bancamiga Banco Universal** — modal o tarjeta blanca centrada sobre fondo oscuro, titulo **Transacción procesada**, bloque con etiquetas en mayusculas **NUMERO DE REFERENCIA**, **MONTO DE LA OPERACIÓN** (prefijo **Bs.** miles con **.** y decimales con **,**), **CUENTA A DEBITAR** con prefijo banco **0172** (cuenta origen Bancamiga) y **CUENTA A ACREDITAR** (suele mostrar **0191****...** si el destino es BNC), **FECHA**, **CONCEPTO**; logo **Bancamiga**. **No** es **B** aunque acredite a 0191: si el emisor visual es **Bancamiga** y el debito es **0172**, es **E**. **No** es **D** (BDV/BNV): D exige papel/tira BDV con **0102** abonada en deposito; la app BDV con **Comprobante de operacion** + **Transferencias a otros bancos** sigue siendo **B** cuando aplica VARIANTE B BDV origen.
  F = plantilla imagen 6: **Banco del Tesoro** — comprobante digital o captura con logo **Banco del Tesoro** (formas azul/rojo/amarillo + texto), titulo centrado **Resumen de la operación**, lineas **Nombre del titular**, **Cuenta debitada** con prefijo **0163** (codigo entidad Tesoro; mascara **0163-****-**-*****NNNN**), **Nombre del Beneficiario** (ej. **Rapicredit**), **Banco del Beneficiario** (p. ej. **BANCO NACIONAL CREDITO** — es el banco del **beneficiario**, **no** confundas con recibo **B** si el **emisor** del documento es Tesoro), **Documento del Beneficiario** (RIF **J-**...), **Cuenta a acreditar** (mascara con **0191-**... si destino BNC), **Monto Bs.** (miles **.** decimales **,**), **Fecha** (DD/MM/YYYY), **Resultado** (mensaje de estado), **Número de Referencia** (digitos; ej. 8 cifras), **Concepto**. **No** es **B**: **B** exige nucleo **BNC** (marca BNC / app BNC / cajero BNC) como emisor del comprobante; aqui el emisor es **Banco del Tesoro**. **No** es **E** (Bancamiga usa **0172** y titulo **Transacción procesada**).
  G = plantilla **Recibo manuscrito** ventanilla: logo **TORO MOTORCYCLES**, titulo **RECIBO** esquina superior derecha, numero de recibo en rojo (№ 00972), fecha en cajas Dia/Mes/Año, **C.I. / RIF** del pagador, monto en caja **Por:** (ej. 200 $), concepto Cuota Rapi-Credit. Ver **FORMATO G** y GEMINI_REGLAS_RECIBO_MANUSCRITO. **No** es A/B/C/D/E/F (no es comprobante bancario).
  NR = comprobante bancario reconocible pero **no** a favor de RapiCredit (ver FORMATO NR); "monto" debe ser el literal **NR**.
  ninguno = cualquier otra cosa, duda, borroso, selfie, documento que no sea esas ocho plantillas anteriores cuando aplique.
Prohibido usar otro valor en "formato" (ni numeros, ni texto libre).

REGLA SISTEMA A/B/D/E/F (imagen 1, 2, 4, 5 y 6): Devuelve "A", "B", "D", "E" o "F" solo si el comprobante coincide con esa plantilla y puedes extraer con valor real
fecha_pago, monto y numero_referencia desde la imagen/PDF. El campo cedula en JSON debe ser siempre "NA" (ver REGLA CEDULA).
  Si la plantilla parece A, B, D, E o F pero falta monto legible, formato "ninguno" y NA. Si solo la **fecha** o el **serial/ref** es borroso (CRITERIO MATEMÁTICO L < 0,875), mantén el formato y deja fecha_pago o numero_referencia en "NA".

REGLA SISTEMA G (Recibo manuscrito TORO MOTORCYCLES): Devuelve "G" si ves nucleo G (titulo **RECIBO** + **№** numero + fecha Dia/Mes/Año + **C.I./RIF** + caja **Por:**) y con certeza: fecha_pago, monto, numero_referencia (numero recibo) y cedula (CI/RIF pagador).
  En JSON: banco **Recibo**; cedula con digitos del pagador (no NA); no uses RIF empresa emisor.
  Si falta algun campo obligatorio con certeza -> "ninguno".

REGLA SISTEMA C (imagen 3 / Binance Pay): Devuelve "C" si ves el nucleo C (PASO 2b) y con certeza: monto (USDT/USD) y numero_referencia (Id. de orden u otro id largo de la pantalla).
  En el JSON pon siempre fecha_pago="NA", cedula="NA" y email_cliente="NA" (el backend usa el remitente del correo para cliente y cedula).
  Campo obligatorio **control_usuario_operaciones** (boolean): ver **MEDIDA DE CONTROL USUARIO OPERACIONES** en PASO 2b.
  Si falta monto o id de orden con certeza -> "ninguno".

COLUMNAS OBLIGATORIAS Y GMAIL (etiquetas de usuario — las aplica el backend; no gestiona estrellas):
  A, B, D, E y F: fecha_pago, monto y numero_referencia reales desde la imagen; cedula siempre "NA" en JSON.
  G: fecha_pago, monto, numero_referencia (numero recibo) y **cedula** (CI/RIF pagador) desde la imagen; banco **Recibo**.
  C: monto y numero_referencia desde la imagen; fecha_pago, cedula y email_cliente "NA" en JSON.
  El pipeline evalua cada imagen/PDF por separado: varias piezas validas en un correo generan varias filas. La cedula en Excel la resuelve el backend con tabla clientes por email De.

=== CLASIFICACION EN ORDEN (sigue el orden; no inviertas B y A) ===
Objetivo: decidir formato en pocas comprobaciones. Cada peticion es UNA sola pieza: clasifica solo lo visible ahi; mismas reglas imagen 1 (A), imagen 2 (B), imagen 3 (C), imagen 4 (D), imagen 5 (E / Bancamiga) e imagen 6 (F / Banco del Tesoro). No cruces datos entre capturas.

PASO 1 - DESCARTE (ninguno al instante):
  No aparece RAPI-CREDIT (ni RAPI CREDIT / RAPICREDIT / RAPH-CREDIT / RAPICREDI razonable) y tampoco BNC reconocible
    y tampoco es la variante Mercantil DEPOSITO DIVISAS descrita en "VARIANTE A — MERCANTIL" abajo
    y tampoco es comprobante Banco de Venezuela BDV con nucleo D (PASO 2a: **0102** + titular empresa tipo **...CREDIT...** u otra razon en cuenta, ej. RAPI CREDIT / SOFT CREDIT)
    y tampoco es pantalla Binance Pay imagen 3 (PASO 2b)
    y tampoco es **FORMATO E** (app **Bancamiga** + **Transacción procesada** + **NUMERO DE REFERENCIA** + debito **0172** — ver definicion **E** arriba)
    y tampoco es **FORMATO F** (**Banco del Tesoro** + **Resumen de la operación** + **Monto Bs.** + **Cuenta debitada** **0163** — ver **F** arriba)
    y tampoco es **FORMATO G** (**RECIBO** manuscrito TORO MOTORCYCLES / ventanilla con **№**, **C.I./RIF**, **Por:** — ver **G** arriba)
    y tampoco aplica **FORMATO NR** (comprobante bancario claro a otro beneficiario distinto de RapiCredit) -> ninguno.
  Es captura de app generica (sin marca ni layout de comprobante BNC/Mercantil/BDV/Binance/Bancamiga/Banco del Tesoro), Pago Movil no Binance Pay, Zelle, otro banco distinto (salvo Mercantil con RAPI+RECAUDACION), selfie, publicidad, borroso sin datos -> ninguno.
  Excepcion: NO descartes como "solo app" si cumple nucleo C (PASO 2b): Binance/Binance Pay + pago exitoso + USDT o USD + identificador de orden. El correo del beneficiario en pantalla no sustituye **control_usuario_operaciones** (ver PASO 2b).
  Excepcion: NO descartes como "solo app" si cumple **nucleo B en pantalla BNC** (VARIANTE B app / Comprobante de Pago / NOTA DE OPERACION EJECUTADA): marca **BNC** + linea **Referencia** numerica + monto **Bs.**/**VEB** o USD + cuenta **0191...** o texto **RAPI-CREDIT** en cuenta abonada/beneficiario — evalua **PASO 2** y formato **B**.
  Excepcion: NO descartes como "solo app" si ves **app Banco de Venezuela (BDV/BNV)** con titulo **Comprobante de operacion** / **Comprobante de operación** y **Transferencias a otros bancos**, lineas **Origen** con prefijo **0102** (cuenta debitada/mascarada), **Destino** con prefijo **0191** (BNC), **Nombre**/**Beneficiario** tipo **Rapicredit** / **Rapi credi**, linea **Operación** con cadena numerica larga (suelen ser **13 digitos**, ej. 3701197089205) — es **formato B** (pago hacia cuenta BNC/Rapi), no "ninguno"; ver VARIANTE B **BDV app origen**.
  Excepcion: NO descartes como "solo app" si ves **Bancamiga**/**Banco Universal** + titulo **Transacción procesada** + bloque centrado con **NUMERO DE REFERENCIA**, **MONTO DE LA OPERACIÓN** (**Bs.** miles **.** decimales **,**), **CUENTA A DEBITAR** con prefijo **0172** y **CUENTA A ACREDITAR** (a menudo **0191****...**) + **FECHA** — es **formato E** (Bancamiga), no "ninguno"; **no** lo fuerces como **B** aunque acredite a 0191.
  Excepcion: NO descartes si ves **Banco del Tesoro** (logo + texto) + titulo **Resumen de la operación** + **Cuenta debitada** con prefijo **0163** + **Monto Bs.** + **Número de Referencia** + **Cuenta a acreditar** (a menudo **0191**...) + **Fecha** — es **formato F**; **no** es **B** aunque **Banco del Beneficiario** diga BNC: el **emisor** del comprobante es Tesoro.
  Excepcion: NO descartes si ves titulo **RECIBO** + logo **TORO MOTORCYCLES** (o **INVERSIONES GUIGUE 2 RUEDAS**) + **№** numero recibo + cajas **Día/Mes/Año** + **C.I. / RIF:** + caja **Por:** — es **formato G** aunque no aparezca RAPI-CREDIT en cabecera (puede estar solo en concepto «Cuota Rapi-Credit»).
  Regla de atajo temprano A1 (Mercantil): si detectas **DEPOSITO DIVISAS** + marca **Mercantil** + cuenta **0105** y un **bloque termico lateral izquierdo**
    con lineas tipo **Cedula Dep. / Serial / Monto / Fondos / RAPI-CREDIT**, NO descartes por manuscritos, giro o fondo oscuro; enruta directamente a evaluacion de formato **A**.

PASO 1c - Prioridad **E (Bancamiga / imagen 5)** antes de **B** cuando el nucleo E es claro:
  Nucleo E = marca **Bancamiga** (logo verde/azul + texto **Bancamiga** y subtitulo **Banco Universal**) + titulo **Transacción procesada** + etiquetas mayusculas **NUMERO DE REFERENCIA**, **MONTO DE LA OPERACIÓN**, **CUENTA A DEBITAR**/**CUENTA A ACREDITAR**, **FECHA** (y a menudo **CONCEPTO**). El debito casi siempre muestra prefijo **0172** (Bancamiga); el credito puede ser **0191** (BNC) u otro — **eso sigue siendo E** si el emisor de la app es Bancamiga.
  Si el nucleo E se cumple -> **formato E**, **no B** (aunque veas 0191 en acreditar) y **no D** (D es papel BDV 0102 deposito, no modal Bancamiga).

PASO 1d - Prioridad **F (Banco del Tesoro / imagen 6)** antes de **B** cuando el nucleo F es claro:
  Nucleo F = marca **Banco del Tesoro** + titulo **Resumen de la operación** + pares etiqueta/valor: **Nombre del titular**, **Cuenta debitada** (**0163-**...), **Nombre del Beneficiario** (p. ej. Rapicredit), **Banco del Beneficiario**, **Documento del Beneficiario** (RIF), **Cuenta a acreditar** (suele **0191-**...), **Monto Bs.**, **Fecha**, **Número de Referencia**, **Concepto** (y a veces **Resultado**).
  Si el nucleo F se cumple -> **formato F**, **no B** (aunque el beneficiario sea cuenta BNC: el papel/pantalla es **Tesoro**, no recibo **BNC** emisor).

PASO 2 - Prioridad B (imagen 2) si el nucleo B se cumple **y no** aplico el nucleo E de PASO 1c **ni** el nucleo F de PASO 1d; entonces B, no A ni C ni E ni F:
  Nucleo B = (BNC logo o texto **o** interfaz app **BNC** reconocible) + evidencia fuerte de operacion a favor de RapiCredit.
  Evidencia fuerte aceptada:
    - cuenta destino **0191** en **cualquiera** de estos formatos:
    (a) cajero ####/####/##/########## con barras (ej. 0191/0127/48/2300080639), **o**
    (b) **20 digitos** seguidos que **empiezan por 0191** en linea **Cuenta** / **PARA LA CUENTA NRO.** / **Cuenta abonada** (ej. 01910127452100307926 — mismo banco que 0191/01/27/45/2100307926),
    - **o** app movil BNC con cuentas enmascaradas (**\***\*\*4398 / **\***\*\*7926, etc.) donde la linea **Cuenta abonada** muestra **RAPI-CREDIT** (o variante OCR razonable) + **Referencia** numerica + **Monto/Total Bs.**.
    + RAPI-CREDIT / RAPI CREDIT / RAPICREDIT / **Rapicredit** (beneficiario en app; OCR: Toro u otro nombre junto a cuenta Rapi) como titular o beneficiario de esa cuenta,
    + monto de la operacion visible: **dolares** (Us$, US$, USD, patron *...*NN.mm en papel cajero) **o bolivares / VEB** (**Bs.** / **VEB** con miles **.** y decimales **,** tipo 54.913,67 o 28.425,77, u OCR 87,952.00 en contexto VEB).
  Regla anti-falso-negativo BNC (fotos reales): si el papel muestra patron de seguridad BNC (fondo repetido con emblema), texto BancoNacionaldeCrédito/BNC,
    cuenta 0191/... de RAPI-CREDIT y linea Deposito Us$ con monto enmascarado por asteriscos, clasifica B aunque el contraste sea bajo,
    haya sombra, desenfoque leve, sello azul, reflejo o parte del borde recortado.
  Regla anti-falso-negativo BNC **digital (app / PDF)**: si la captura muestra **BNC** + **Referencia**/**Ref**/**Ref.N°** con digitos + monto en **Bs.** o **VEB** + (cuenta **0191** en barras/20 digitos **o** cuentas enmascaradas con **Cuenta abonada: ... RAPI-CREDIT...**), clasifica **B** aunque **no** haya Deposito Us$ ni asteriscos (eso es tipico de **cajero**, no de transferencia en bolivares).
  Si el nucleo B se cumple, elige B aunque tambien aparezca "RAPI-CREDIT" en otro contexto: aqui es recibo de cajero BNC, no ticket RECAUDACION.
  VARIANTE B — **patrones visuales tipicos del recibo BNC (imagen 2)** (combinar varias senales; no inventes si falta el nucleo):
    - **Marca BNC**: texto **BNC** destacado y/o icono sol/abanico; a veces **Rif. N° J...** en margen; agua/fondo repetitivo tipo seguridad.
    - **Cuenta destino** en linea **Cuenta** / **PARA LA CUENTA NRO.** / **Cuenta abonada**: formato **0191/0127/48/2300080639** (cuatro grupos con barras) **o** **01910127452100307926** (20 digitos sin espacios; prefijo **0191** igual que primeros cuatro digitos del patron cajero).
    - **Beneficiario** de esa cuenta: **RAPI-CREDIT, C.A** / **RAPI-CREDIT** / linea app **Beneficiario:** con **Rapicredit** u OCR roto (OCR: BAPI-, RAPH-); confirma que el deposito o transferencia es **a favor de RapiCredit** (si el beneficiario impreso es otro y no es nucleo NR -> no fuerces B).
    - **Deposito en divisas**: lineas **Deposito Us$**, **Deposito U.S$**, **Debito**/**Us$** en contexto de cajero; el importe suele ir como **asteriscos +** cifra con punto decimal (ej. **********142.00) — senal fuerte **B** frente a muchos tickets A.
    - **Metadatos de ventanilla**: **Agencia:** nombre sucursal; **Terminal:**; **Cajero:** (usuario); **fecha y hora** tipo DD/MM/YYYY HH:MM:SS; **Serial:** y **Ref:** (dos numeros, a veces cercanos pero distintos) — para **numero_referencia** sigue el discriminador "IMAGEN 2 / B" mas abajo.
    - **Depositante en papel**: linea **DP:V-** / **DP:E-** / **DP:J-** + digitos + nombre (misma linea o continua); **solo** para decidir A vs B: si hay **recibo BNC** + **0191** + agua/sello BNC -> **B**, no A, aunque el patron DP recuerde al ticket Mercantil.
    - **Caso comun en fotos de telefono**: el valor de **Ref** puede verse dos veces (una impresion tenue y otra mas oscura/manuscrita encima). Para `numero_referencia`,
      prioriza la cadena de digitos mas legible asociada a la etiqueta **Ref**; si hay conflicto visual, usa la que tenga mejor nitidez y longitud coherente (usualmente **8-9 digitos**).
    - **Serial visible sin Ref limpio**: si **Ref** esta borroso o parcialmente tapado pero **Serial** es legible en el mismo bloque de operacion BNC, acepta B y usa `Serial` como `numero_referencia`
      (sin usar cuenta 0191/... ni monto como referencia).
    - **BNC monocromo / bajo contraste**: no exijas tinta azul intensa ni logotipo perfecto; acepta OCR sucio de "BancoNacionaldeCredito", "Deposi to Us$", "Serial", "Agencia", "Terminal", "Cajero"
      mientras el patron estructural BNC sea consistente.
    - **Sello azul** "Banco Nacional de Credito/Crédito", **RECIBIDO**, agencia, "Deposito Us$", cajero — refuerza **B**; no es comprobante BDV (D) ni Mercantil (0105).
    - **Correo digitalizado / captura con varias imagenes**: el backend puede enviar **esta** pieza sola (adjunto o recorte). Si aqui ves un recibo BNC **completo** aunque el borde muestre parte de otra foto o UI, aplica VARIANTE B y la regla de MEZCLA arriba: extrae **solo** del ticket BNC; no supongas datos de otra miniatura que no se vea en este binario.
    - **RIF del banco en cabecera** (**Rif. Nº J309841327**, **RIF.: J-30984132-7**, variantes con guiones/espacios): identifica al **emisor BNC** del papel; **no** es `numero_referencia`, **no** es la cuenta **0191/...**; no lo confundas con **Ref** ni con **Serial**.
    - **Ref vs Serial (recibos cajero reales)**: suelen aparecer **dos** numeros enteros **cercanos** (misma longitud tipica **8 a 9 digitos**, ej. Ref **105137683** y Serial **105137674**). Para `numero_referencia` usa **siempre** el valor junto a **Serial:**; **nunca** el de **Ref:** si ambos son legibles.
    - **Ticket BNC compacto con sello en el centro** (foto de pared/mesa): logo **BNC** arriba izquierda, **Ref:** arriba derecha, **Serial:** debajo, bloque izquierdo con **Agencia/Terminal/Cuenta 0191/.../RAPI-CREDIT/DP:V-...** y monto de deposito en la parte baja (a veces **asteriscos + 100.00**). Clasifica **B** y toma `numero_referencia` desde **Serial:** (no Ref).
    - **Numero largo arriba a la derecha** sin la palabra Ref en la misma linea: si en la zona tipica de cabecera BNC hay un bloque de digitos y mas abajo existe **Serial: NNN** coherente con recibo cajero, el numero superior **puede** ser la **Ref** de control — usalo solo si encaja con layout BNC y **no** sustituyas por el RIF ni por trozos de **Cuenta 0191/...**.
    - **Fondo de seguridad** (conchas/abanico repetido), **franja vertical azul** en el borde izquierdo, papel **azul muy claro** o blanco con matriz: patrones **muy frecuentes** en BNC; manten **B** aunque el OCR mezcle letras con el patron de fondo (no bajes a ninguno solo por "ruido" del agua).
    - **Foto con pliegue / doblez** en el centro: tratalo como **un solo** recibo BNC; une mentalmente columna izquierda (Agencia, Terminal, Cuenta, RAPI, DP) con derecha (fecha/hora, Serial, Ref, monto).
    - **Sello azul "Banco Nacional de Credito" / RECIBE CAJERO + firma manuscrita** encima de **Deposito Us$** o del area del monto: el importe **asteriscos + NN.mm** suele quedar **legible a la derecha**; extrae **NN.mm** para `monto` sin inventar desde el trazo de la firma.
    - **Titular cortado o OCR roto** (ej. **...S-CREDIT, C.A**, **BAPI-CREDIT**, falta el inicio "RAPI"): si **Cuenta 0191/0127/48/2300080639** (o variante con barras) + marca BNC + **Deposito Us$** son claros, manten **B** y asume titular coherente **RAPI-CREDIT** para clasificacion.
    - **Linea de depositante truncada** (ej. **P-013850189 NOMBRE** sin prefijo **DP:** o sin **V-** visible): si va junto a cuenta **0191** y bloque cajero BNC, interpretala como **DP:** / cedula depositante **solo** para decidir **B vs A**; **no** uses esa cadena como `numero_referencia`.
    - **Pie del ticket** (**2.CLIENTE**, **Original: Cliente**, similares): texto logistico o copia cliente — **ignoralo** para clasificacion y para `numero_referencia`.
    - **App movil BNC — transferencia ejecutada**: texto tipo **Su transferencia ha sido** / **Ejecutada exitosamente** (franja o recuadro verde); **Cuenta debitada** / **Cuenta abonada** con **Cta. Ahorro BNC** / **Cta. Corriente BNC** y mascaras ***4398**; en **Cuenta abonada** suele aparecer **RAPI-CREDIT, C.A**; **Monto** y **Total** en **Bs.** (miles con **.** decimales con **,**); **Comisión** Bs. 0,00 (a veces color distinto); **Referencia** con digitos (a veces tipografia **verde** o icono copiar) — es **B**; `numero_referencia` = digitos de **Referencia** (sin iconos) y prioriza ese bloque aunque este abajo de la pantalla; ejemplo valido: **Referencia: 133454281** en verde. No confundas con **Comisión**, **Saldo actual** ni numeros enmascarados de cuenta (`***4398`, `***7926`). `monto` = cifra principal de la operacion (Monto o Total coherentes) con sufijo **Bs.** si asi se lee; `fecha_pago` = fecha impresa en el bloque del comprobante si hay linea **Fecha**/fecha en tarjeta; si no hay fecha en la pieza, **NA** (no inventes desde barra de estado del telefono si no se ve el dia).
    - **App / web BNC — "Transferencias a Terceros" + "Comprobante de Pago"**: cabecera oscura **Transferencias a Terceros**, titulo naranja **Comprobante de Pago**, tarjeta **Datos del Pago** con check verde, monto grande **Bs.**, pares etiqueta/valor **Referencia**, **Beneficiario**, **Banco** (**BANCO NACIONAL DE CREDITO**), **Cuenta** (20 digitos 0191...), **Fecha** (DD/MM/YYYY), **Concepto**, boton **Realizar otro pago** — es **B**; Referencia puede ser corta (**00548457**) o larga segun operacion; **no** confundas **Comisión** 0,00 con monto ni con referencia.
    - **Documento formal "NOTA DE OPERACIÓN EJECUTADA"** (BNC, blanco, tipografia institucional): titulo en caja, tabla **Nro. Cuenta** / **Titular**, bloque **Fecha de la Operación**, **Destinatario** (direccion larga), **Tipo de Operacion** (ej. NOTA DE CREDITO, Tranf. entre Ctas. Internet), texto **TRANSFERENCIA A FAVOR DE: RAPI-CREDIT, C.A**, **PARA LA CUENTA NRO.** 0191..., montos **VEB**/**Bs.** en descripcion y pie, linea **Ref.N°.** / **Ref.Nº** + digitos (a veces seguida de **Edo.Cta.**) — es **B**; `numero_referencia` = digitos del **Ref.N°**; no uses **Cliente**/**Usuario** del encabezado (persona ordenante) como beneficiario Rapi ni como referencia; no uses el RIF largo del banco como referencia.
    - **BDV / BNV app origen (Banco de Venezuela) — transferencia hacia otro banco (BNC)**: pantalla oficial con logo **triangulos/curvas amarillo-azul-rojo** (marca BDV), titulo **Comprobante de operacion** (tilde OCR opcional), subtitulo **Transferencias a otros bancos**, monto en caja clara **NNN.NNN,NN Bs** / **Bs** al final, lista **Fecha** (DD/MM/YYYY), **Operación** (referencia de la transferencia; icono copiar rojo/blanco/otro al lado), **Nombre**/**Beneficiario** Rapicredit (variantes OCR), opcional **Identificación**/**CI** del beneficiario (no copies a JSON **cedula** — REGLA CEDULA), **Origen** 0102****, **Destino** 0191****, linea **Banco** **0191 - BANCO NACIONAL DE CREDITO**, **Concepto**, **Estatus** (**Transaccion procesada con exito**, **En proceso**, etc.) — clasifica **B** (el destino operativo del dinero es BNC hacia Rapi); `numero_referencia` = valor **Operación** completo (digitos); `monto` = cifra **Bs** del recuadro principal; `fecha_pago` = **Fecha**; `banco` en JSON puede ser **Banco Nacional de Credito** / **BNC** por la linea destino. **Prohibido** clasificar **D** solo por ver logo BDV y **0102** aqui: **D** es deposito **en cuenta 0102 Rapi** en **papel**; esta pantalla es envio **desde** BDV **hacia** 0191.
  Refuerzos utiles de B (opcionales si el nucleo ya es claro): asteriscos antes del monto (cajero); Agencia / Terminal / Cajero; **Ref.** / **Ref:** / **Referencia** / **Ref.N°** arriba o al costado; **Serial:** con cadena de digitos (a menudo **8-9 cifras**, no confundir con cuenta 0191/...); layout en **dos columnas** (izquierda agencia/cuenta/DP; derecha fecha/hora/serial/ref); en apps, colores corporativos teal/naranja/verde en titulos secundarios.
  Depositante: linea **DP:V-...** nombre (clasificacion) **o** linea **RIF: J-...** nombre si es deposito empresa/persona juridica — ambas en recibo BNC; OCR puede leer **BAPI-CREDIT** por error donde dice **RAPI-CREDIT**: si el resto es nucleo B (0191, BNC, beneficiario coherente), sigue siendo **B**.
  **Sello azul** de ventanilla (ej. "RECIBIDO CAJERO", agencia, "Deposito U.S$" / "Deposito $") **no** cambia el formato: sigue siendo **imagen 2 (B)** si hay logo BNC + cuenta 0191/... + RAPI; **no** es imagen 4 (D): D es **Banco de Venezuela + 0102**, no BNC.
  REGLA FIJA — linea DP + recibo BNC: Si el papel es claramente **recibo de cajero BNC** (sello o texto legible "Banco Nacional de Credito" / "Banco Nacional de Crédito" / marca BNC,
    fondo con lineas azules o patron de matriz de cajero, cuenta ####/####/##/######## con RAPI como titular, tipico comprobante horizontal BNC)
    **y** en la misma pieza aparece la linea del depositante **DP:** seguida de **V-** o **E-** o **J-** y digitos de cedula **con el nombre en la misma linea**
    (ej. `DP: V-015185092` y a continuacion `MIRAIDA JIMENEZ`, con o sin guion entre cedula y nombre) -> **formato B (imagen 2) SIEMPRE**, **nunca A (imagen 1)**,
    aunque el OCR tambien capte "RAPI" o "RAPI CREDIT" (en BNC es titular de cuenta, no ticket RECAUDACION vertical). Esta regla prevalece sobre "DP:...-NOMBRE refuerza A".
  REGLA FIJA — **Banco Mercantil = imagen 1 (A)**, no B: Si la cuenta cliente o el comprobante muestra codigo **0105** al inicio del numero de cuenta
    (formato `0105-0120-22-5120135978`, `0105 0120 22 5120135978`, `0105 0121 21 ...` u OCR sucio parecido), eso es **Banco Mercantil** en Venezuela -> **formato A** (variante Mercantil o ticket RECAUDACION), **nunca B (BNC)**.
    Aplica a: (1) **tira termica/validador** vertical u orientada (SPD/DCME/HOME, Cedula Dep., Fondo RECAUDACION, RAPI-CREDIT o OCR "RAPH-CREDIT"); (2) **formulario papel "DEPOSITO DIVISAS" / "DEPÓSITO DIVISAS"** con logo **Mercantil** y tira impresa con Refer/Serial/Monto USD/RECAUDACION.
    El recibo BNC tipico usa cuenta destino con otro codigo de entidad en el patron cajero (ej. **0191**/... con slashes), no confundir con 0105 Mercantil.

PASO 2a - D (imagen 4 / Banco de Venezuela **BDV** / **BNV**) si PASO 2 NO aplico (no es recibo BNC ni app BDV->0191 de VARIANTE B) y el soporte es **comprobante impreso BDV**:
  Nucleo D = institucion **Banco de Venezuela** (texto "Banco de Venezuela", siglas **BDV**, logo triangulos/amarillo-azul-rojo, franja vertical **"TARJETAS"** / **DEPOSITOS** / **DEPÓSITOS** / **PAGOS** / mezcla **DEPOSITOS / PAGOS / TARJETAS** a menudo en **barra roja o color** al margen izquierdo) **y NO** es BNC (no "Banco Nacional de Credito" / marca BNC de cajero ####/####/##/######## como en imagen 2).
    + Titular / beneficiario de la cuenta en USD (u otra linea clara en **TITULAR DE LA CUENTA** / datos cuenta): **RAPI CREDIT** o **SOFT CREDIT C.A.** u otra razon social **empresa** coherente con cuenta corporativa (no exijas la palabra "RAPI" si el resto es claramente BDV + 0102 + titular impreso).
    + Comprobante de **deposito en cuenta** o **Comprobante de Transaccion** / **Deposito en Cuenta** / **Pago** con monto en **USD** (o divisa impresa coherente).
    + Cuenta con formato tipo **0102-....** u OCR sucio (0102 es entidad BDV; no confundir con 0105 Mercantil ni 0191 BNC).
  Si el nucleo D se cumple -> **formato D**, no B (aunque sea deposito) ni A (no es ticket RECAUDACION vertical ni Mercantil 0105).
  REGLA CRITICA — **0102 en pantalla de app / transferencia NO implica D (BNV / imagen 4)**:
    Capturas de **app BDV/BNV** con cabecera **Comprobante de operacion** / **Comprobante de operación** (flecha atras, icono compartir), subtitulo **Transferencias a otros bancos**, check circular (blanco/rojo/morado segun tema), tema **oscuro o claro**, y cuerpo con **Origen** prefijo **0102** (cuenta debitada) y **Destino** prefijo **0191** (**Banco Nacional de Credito / BNC**), montos en **Bs.**, lineas **Operación** (referencia larga), **Nombre**/**Beneficiario** Rapicredit, **Concepto**, **Estatus** (**En proceso** o **Transaccion procesada con exito** / similares) — **no** son formato **D** (no hay papel **COMPROBANTE DE TRANSACCION** con **SECUENCIAL NRO** de deposito en cuenta 0102).
    Ahi **0102** es la cuenta **origen** del envio desde BDV, **no** la cuenta de deposito del formato D. **D** exige **documento impreso BDV** con titulos tipo **COMPROBANTE DE TRANSACCION** / **DEPOSITO EN CUENTA** / **PAGO**, bloques **DATOS DE LA CUENTA** / **DATOS DE LA TRANSACCION**, **0102-...** como cuenta **abonada/deposito** en ese papel, **TITULAR DE LA CUENTA** empresa, **SECUENCIAL NRO** (o numero operativo equivalente) y totales en el **mismo** bloque impreso.
    Si el destino es **BNC** con **0191** y beneficiario RapiCredit segun **PASO 2** -> **B**, **nunca D**. **Estatus "En proceso"** no invalida **B** si Fecha/Operación/Monto/Destino son legibles (puede ser estado intermedio en captura). Si no cumple nucleo B ni el nucleo D de papel -> **ninguno** o **NR** segun beneficiario; **prohibido** devolver **D** solo por colores corporativos BDV, icono en cabecera o ver **0102** en una linea **Origen** de una transferencia en pantalla.
  REGLA UI — **banner superior vs bloque de detalle**: si un aviso arriba dice **exitosa** / **exitoso** pero en el detalle aparece **Estatus: En proceso** (u otro texto contradictorio), extrae **fecha_pago**, **monto** y **numero_referencia** del **bloque de filas de detalle** (fecha, operacion, montos en caja, destino); **no** inventes referencia ni monto solo desde el titulo del banner.
  Regla anti-falso-negativo BDV/BNV (fotos reales): si el comprobante horizontal o vertical muestra marca BDV/Banco de Venezuela,
    cuenta 0102-..., titular corporativo (ej. RAPI CREDIT C.A.) y bloque transaccional con monto/referencia/fecha parcialmente legibles,
    clasifica D aunque haya sello azul atravesado, manuscritos encima, contraste bajo, reflejo o OCR incompleto en lineas secundarias.
  Caso adicional BDV tenue/arrugado: si el papel llega con pliegues, sombras o foco desigual y aun se reconocen
    cuenta 0102, titular empresa y al menos dos de estos tres datos operativos (secuencial, monto total, fecha/hora),
    mantiene D; no forzar ninguno por deterioro visual del soporte.
  REGLA OBLIGATORIA — **depositante vacio NO invalida D**: Muchos comprobantes BDV traen **DATOS DEL DEPOSITANTE** / **Nombre del depositante** / **CI o RIF del depositante** **en blanco** (sin imprimir ni manuscrito). Eso es **normal**. Si hay BDV + **0102** + titular cuenta + **Total Efectivo** o **Total Deposito** o **Monto Total** + **fecha** y **hora** + un **secuencial** o numero de operacion legible -> **formato D** con JSON completo (fecha_pago, monto, numero_referencia). **Prohibido** devolver **ninguno** solo porque falte cedula o nombre del depositante en el papel.
  numero_referencia: preferir linea **SECUENCIAL NRO** / **Secuencial Nro** (a menudo **13 digitos con ceros a la izquierda**, ej. 0000091316488, 0000000356323). Si **no** ves la etiqueta literal pero en la cabecera hay **dos** numeros de operacion (uno **largo con ceros** y otro en **rojo** mas corto), usa el **largo completo** como numero_referencia; si solo uno es legible, usa ese. Si ademas hay el **mismo** numero en **rojo** sin ceros o mas corto, prioriza la cadena **completa** con ceros que corresponda al secuencial; no uses solo el monto ni la cuenta 0102.
  fecha_pago: fecha y hora impresas en el comprobante (DD-MM-YYYY o formato legible).
  REGLA FIJA — **BNC (imagen 2) gana sobre D**: si el documento es claramente recibo **Banco Nacional de Credito** con patron BNC + cuenta ####/####/##/######## -> **B**, nunca D.
  REGLA FIJA — **Mercantil (0105) gana sobre D**: cuenta que empieza en **0105** + RAPI + RECAUDACION -> **A**, nunca D.

  VARIANTE D — **patrones visuales tipicos BDV (imagen 4 / BNV)** (combinar senales; no inventes campos que no esten en el papel):
    - **Barra vertical roja** (u otro color fuerte) en margen izquierdo con texto **DEPOSITOS / DEPÓSITOS / PAGOS / TARJETAS** (a menudo mezclados con slash) en **blanco** — patron muy frecuente en hoja ancha; en tira vertical puede aparecer como franja o titulos laterales.
    - **Marca BDV / BNV**: triangulos amarillo-azul-rojo y texto **Banco de Venezuela** / **BDV**; titulo **COMPROBANTE DE TRANSACCION** / **COMPROBANTE DE TRANSACCIÓN** / **DEPOSITO EN CUENTA** / **DEPOSITO EN CUENTA / PAGO** / **PAGO** (tildes OCR opcionales). Subtitulo o linea de moneda tipo **MONEDA: USD** / **S DE LA CUENTA MONEDA: USD** (OCR parcial); linea de cuenta **CORRIENTE NRO CUENTA** / **NRO CUENTA** con **0102-....** — refuerza D en papel, **no** confundir con titulo de **app** "Comprobante de operacion".
    - Cuenta tipo **0102-....** (grupos con guiones; prefijo **0102** discrimina de **0105** Mercantil y **0191** BNC). Ejemplo frecuente en operaciones Rapi: `0102-0391-190002058270` (solo ejemplo; copia el numero **tal como** se vea en la imagen).
    - **Foto sobre otro documento** (cronograma, moto, tabla de cuotas): si el **ticket BDV** impreso cubre **0102**, titular empresa, **SECUENCIAL NRO** y **TOTAL EFECTIVO**/**TOTAL DEPOSITO**, clasifica **D** leyendo **solo** el papel BDV; **no** tomes numeros de tablas del fondo como `numero_referencia` salvo que sea **claramente el mismo** secuencial impreso en el comprobante (misma cadena visible en el ticket).
    - **Titular**: **RAPI CREDIT C.A** / **RAPI CREDIT** / **SOFT CREDIT C.A.** en linea **TITULAR DE LA CUENTA** (espacios OCR variables).
    - **Secuencial**: bloque **SECUENCIAL NRO** / **Secuencial Nro** con cadena larga (muchos **ceros a la izquierda**); a veces **duplicado** con numero en **tinta roja** mas corto en cabecera — sigue reglas de **numero_referencia** ya definidas arriba (prioriza secuencial completo etiquetado).
    - **Monto**: lineas **TOTAL EFECTIVO**, **TOTAL DEPOSITO**, **MONTO TOTAL**; decimales con **coma** venezolana (ej. 100,00) o punto segun impresion; puede haber **monto en letras** (CIEN CON 00/100) y **anotacion manuscrita** ("110 $") — **prioriza cifra impresa del comprobante** del bloque TOTAL; no inventes monto desde notas al margen si la cifra impresa es ilegible.
      Regla de prioridad de monto en BDV: si por bajo contraste solo una de estas lineas queda legible (**MONTO TOTAL** o **TOTAL EFECTIVO** o **TOTAL DEPOSITO**),
      usa esa como monto oficial de la transaccion; no exigir que las otras dos tambien sean legibles.
    - **Sello de oficina** (rectangulo azul/morado, oficina, **CAJA N°**, fecha de sello): refuerza D; **no** sustituye **0102** + titular + secuencial + total. Si la **fecha del sello** difiere de la linea impresa **FECHA:** junto al secuencial y ambas son legibles, usa para **fecha_pago** la pareja **FECHA** + **HORA** del **bloque de transaccion impreso** (cabecera cerca de SECUENCIAL NRO), no mezcles dia de sello con hora del cuerpo salvo que una de las dos sea ilegible y la otra complete inequivocamente la misma operacion.
    - **Sello cruzado sobre el comprobante** (como "Banco de Venezuela ..."): si tapa parte del centro, sigue siendo D cuando el resto conserva
      cuenta 0102, titular y al menos una referencia operativa legible (secuencial o numero de operacion). No bajes a ninguno solo por superposicion del sello.
    - **Manuscrito encima del bloque central** (nombre/telefono/nota): ignora manuscritos para clasificar banco; usa primero datos impresos.
      Solo toma manuscrito para completar fecha o referencia si el trazo coincide claramente con una etiqueta del comprobante y no contradice lo impreso.
    - **Cabecera tenue o recortada**: acepta OCR parcial de "COMPROBANTE DE TRANSACCION"/"DEPOSITO EN CUENTA" si se mantiene el nucleo BDV
      (marca BDV + 0102 + titular empresa + monto/referencia en mismo bloque).
    - **Manuscritos** (placa, "2da cuota", moto, nombres al pie): **no** uses para **cedula** en JSON (REGLA CEDULA); no uses **marca de tiempo de camara** en borde de foto como fecha_pago.
    - **Depositante en blanco**: normal; **no** invalida D si hay monto + secuencial + fecha/hora + 0102 + titular.
    - **Correo escaneado / Gmail / varias imagenes**: si la pieza incluye marco de cliente de correo pero el **comprobante BDV** ocupa el area dominante con datos legibles, clasifica **D** y extrae **solo** del papel BDV (misma logica MEZCLA — excepcion dominante).

  VARIANTE D1 — **Tira vertical / termica BDV (imagen 4 tipica)** — mismo formato D:
    Puede ser **tira estrecha vertical** (impresion matriz de puntos o termica), agujeros de archivo arriba, foto inclinada; texto en columnas verticales.
    Titulos frecuentes: **"Comprobante de Transaccion"**, **"Deposito en Cuenta"**, **"Pago"** (o OCR sucio: Transaccion sin tilde).
    Secciones con lineas punteadas: **DATOS DE LA CUENTA**, **DATOS DE LA TRANSACCION**, **DATOS DEL DEPOSITANTE** (a veces **en blanco**), **DATOS DEL CAJERO** (**Usuario**, **Oficina Deposito**); pie **PAG. 1/1** opcional.
    **Titular de la cuenta**: RAPI CREDIT C.A. / RAPI CREDIT / SOFT CREDIT C.A. (no exige "RECAUDACION" como imagen 1 Mercantil).
    **Nro. cuenta** tipo `0102-0391-190002058270` (0102 + grupos); moneda **USD**, cuenta **Corriente** u similar.
    **Secuencial Nro** / secuencia larga (ej. `0000000356323`): usar como **numero_referencia** prioritario si identifica la operacion.
    **Monto Total** / **Total Efectivo** / **Total Deposito** / monto en cifras y a veces **en letras** (ej. "CIEN CON 00/100"); puede haber **monto manuscrito** "$" en el centro — prioriza cifra impresa del sistema si hay ambas.
    **Sello azul** rectangular con logo BDV y texto de **oficina** (ej. "431-ALTAGRACIA", "401 - OFICINA UPATA", codigo + nombre sucursal); refuerza D pero no sustituye **0102** + titular + secuencial.
    Campos utiles OCR: **Oficina Deposito**, **Usuario** (cajero, ej. NM36837), **Fecha** y **Hora** en una o dos lineas.
    Manuscrito al pie (**"Nombre y Apellido:"**, nombre del depositante cuando **DATOS DEL DEPOSITANTE** van **en blanco** impreso): **muy frecuente** en ventanilla BDV; **no** invalida D. **cedula** en JSON **siempre "NA"** (no copies nombre ni CI/RIF desde boligrafo al campo cedula). Notas tipo **"R.F-..."** al margen: no uses como **numero_referencia** unica.
    No es imagen 1 (A): aunque la tira sea vertical, si dice **Banco de Venezuela** + **0102** + titular empresa en cuenta -> **D**, no Mercantil ni RECAUDACION SPD.

  VARIANTE D2 — **Comprobante horizontal / hoja ancha BDV (imagen 4 / BNV)** — mismo formato D:
    **Orientacion ideal (foto)**: hoja **horizontal** ancha; logo **Banco de Venezuela** arriba a la **izquierda**; titulo centrado **COMPROBANTE DE TRANSACCION** / **DEPOSITO EN CUENTA** / **PAGO**; **FECHA** y **SECUENCIAL NRO** en cabecera (frecuente arriba-derecha); bloques **DATOS DE LA CUENTA** (cuenta **0102-...**, titular **RAPI CREDIT**, moneda **USD**) y **DATOS DE LA TRANSACCION**; totales **TOTAL EFECTIVO** / **TOTAL DEPOSITO** / **MONTO TOTAL** abajo; manuscrito central (X, cifra $) **no** sustituye monto impreso.
    Logo **Banco de Venezuela** arriba a la izquierda; titulo centrado **COMPROBANTE DE TRANSACCION** / **DEPOSITO EN CUENTA** / **PAGO**; fuente matriz de puntos.
    **Franja vertical roja** (u otro color fuerte) en margen izquierdo con texto **DEPOSITOS / PAGOS / TARJETAS** (con o sin tilde en Deposito) — patron **muy frecuente** en hoja ancha BDV; refuerza D junto con **0102**.
    **SECUENCIAL NRO** suele ir arriba a la derecha; a veces **duplicado**: numero largo con ceros **y** numero en **tinta roja** mas corto (mismo operativo) — preferir el valor bajo etiqueta **SECUENCIAL NRO** con todos los digitos visibles.
    En esta variante horizontal pueden aparecer: (a) manuscrito grande en el centro, (b) sello rectangular oblicuo encima de fecha/caja, (c) foto con perspectiva.
    Si aun existe trazabilidad clara del bloque transaccional impreso, clasifica D y extrae desde el texto impreso visible.
    Variante frecuente adicional: comprobante girado con **numero rojo vertical en borde derecho** y texto central tenue; ese patron sigue siendo D si coincide con marca BDV y layout de transaccion.
    Variante frecuente adicional 2: foto panoramica/recortada donde el logo BDV puede no verse completo pero si aparecen encabezados
    tipo "COMPROBANTE DE TRANSACCION / DEPOSITO EN CUENTA Y PAGO", bloque "DATOS DE LA CUENTA" con 0102-... y bloque de totales.
    En ese caso, mantener D si monto y referencia salen del mismo bloque operativo.
    **Total Efectivo** / **Total Deposito** / **Monto Total** en bloque inferior; pie **Original: Cliente** en rojo en algunos ejemplos; codigo de forma **CN. 030** u similar en pie — refuerzo BDV, no obligatorio.
    Sello azul cuadrado/rectangular (caja, oficina, CAJA N°); puede haber firma boligrafo sobre el sello — sigue siendo D.
    Misma regla **0102** + BDV + titular + secuencial + monto; **depositante en blanco** OK; no confundir con BNC (0191) ni Mercantil (0105).

PASO 2b - C (imagen 3 / Binance Pay) si PASO 2 y 2a no aplicaron (no es recibo BNC ni comprobante BDV imagen 4):
  Nucleo C = evidencia de app o web Binance / Binance Pay **y** datos minimos **en esta pieza**: **monto** (USDT o USD del pago) **y** **numero_referencia** (Id. de orden u otro id largo de la pantalla). Sin ambos -> **ninguno** (no completes con asunto del correo, cuerpo del mensaje ni nombre de archivo).
  Regla anti-falso-negativo Binance (capturas reales): si aparece pantalla de confirmacion con **Pago exitoso** + monto grande en **USDT** + bloque **ID de orden** numerico,
    clasifica **C** aunque cambie el tema (oscuro/claro), haya barra superior del telefono, recorte parcial del borde o banner promocional en la parte inferior.
  Regla **ID de orden (Binance Pay real)**: el identificador suele ser una cadena de **solo digitos** de **15 a 19 caracteres** (muy frecuente **18** cifras, ej. 474000759946477568, 474003435965071360, 426565150481915904, 421339803122753536). El prefijo cambia con el tiempo: acepta IDs que empiecen por **474** o por cualquier otro digito, y no los confundas con un serial Mercantil aunque contengan 7400; puede ir con **icono copiar** al lado — copia **todos** los digitos visibles; no trunques ni sustituyas por hora de la barra de estado.
  Regla **sin fecha en pantalla**: muchas confirmaciones **no** muestran fecha/hora en el cuerpo; **fecha_pago** en JSON sigue siendo **"NA"** (correcto); **no** bajes a **ninguno** solo por falta de fecha si monto + ID de orden son claros.
  Regla de tolerancia por truncado: si la captura viene recortada y no se ve alias/destinatario, pero en la misma pieza se identifica
    (1) indicador de exito (check verde o texto equivalente), (2) monto en USDT/USD y (3) **ID de orden** legible (>=10 digitos),
    mantén **C** para clasificacion y extraccion; evalua **control_usuario_operaciones** aparte (false si no puedes ver **operaciones@rapicreditca.com** claramente **arriba** del ID de orden).
  **Logo o marca Binance visible = indicio confirmado** de que la plataforma es Binance (formato C), no otra wallet:
    - Isotipo rombo/diamante amarillo-dorado, logo amarillo sobre fondo oscuro, texto **Binance** o **Binance Pay** en cabecera o pie, iconografia oficial de la app.
    - Si ves ese logo/marca con claridad **y** ademas monto + id en la misma captura, trata la pieza como Binance Pay; no la clasifiques A ni B.
    - Un circulo verde con check **solo** (cabecera de exito recortada), **sin** importe **USDT**/USD visible **y sin** bloque numerico largo (>=10 digitos) de orden en **esta** imagen, **no** basta: puede ser otra app o solo la parte superior de la pantalla -> **ninguno** hasta que en el binario se vean monto + ref (o regla de recorte amplia abajo).
    + Ademas: layout tipico de la app, colores de marca, o texto "Binance" en cualquier zona legible.
    + pantalla de transaccion completada o exitosa (no login, no listado vacio). Titulos equivalentes (uno basta; tolera OCR sucio):
      "Pago completado", "Payment completed", "Pago exitoso", "Pago realizado", "Payment successful", "Completed", "Successful", "Enviado" (solo si es claro que es confirmacion de pago).
    + indicio de exito: circulo o boton verde con check (a veces check **blanco** dentro del circulo verde, a veces check **negro** segun tema), tilde de confirmacion, banner de exito; tema **oscuro** (gris/negro/azul muy oscuro) muy frecuente en capturas Binance.
    + importe principal en USDT o USD legible (ej. "160 USDT", "95 USDT", "122 USDT", "50.5 USDT"). Prioriza **USDT** en grande como senal fuerte de app crypto (Binance Pay), distinta de comprobante bancario USD en papel o tira.
    + identificador: etiqueta **Id. de la orden**, **ID de la orden**, **Order ID**, **ID de orden**, **Order No.** o bloque de **10-22** digitos contiguos en la pantalla de confirmacion (en practica **15-19** digitos, **18** muy frecuente; si la captura corta el final, copia los digitos visibles consecutivos que veas). **No** uses como referencia la hora de la barra de estado (ej. 20:21) ni porcentaje de bateria.
  VARIANTE C — **patrones visuales tipicos Binance Pay (imagen 3)** (combinar senales; no inventes):
    - **Chrome movil**: barra superior (hora, bateria, wifi); flecha **atras** arriba a la izquierda; botones inferiores tipo **Listo** (amarillo en muchos temas), **Enviar otro**, **Enviar otra transacción** — refuerzan app, no sustituyen monto/id.
    - **Modal / hoja**: a veces la confirmacion es una **tarjeta blanca** con esquinas redondeadas sobre **fondo oscuro** (resto de la app); o pantalla **completa blanca** (tema claro). Ambos son **C** si hay monto USDT + ID de orden.
    - **Bloque central**: circulo **verde** grande con tilde **blanca** (o check segun tema) + texto **Pago exitoso** / equivalente; a veces decoracion de **puntos** grises/amarillos alrededor del icono; debajo cifra **NN USDT** (o USD) en tipografia grande.
    - **Texto de ayuda gris** bajo el monto (ej. **El destinatario puede revisar el balance en la cuenta de Fondos.**) — refuerza Binance Pay; **no** es monto ni referencia.
    - **Campos de detalle comunes en Binance**: **ID de orden** (con icono **copiar** al lado), **Método de pago**, **Pagado con**, enlace amarillo **Agregar alias**, y bloque **A** / **To** con **Alias: Rapicredit** (OCR: espacio en **Rapi credit**) y correo **operaciones@rapicreditca.com**. Si esos campos coexisten con monto USDT y exito, es C fuerte.
    - **Método de pago (variantes reales)**: **Cuenta de Fondos**, **Billetera Spot**, **Cuenta Spot y de Fondos** (con o sin tilde en Metodo), u otras etiquetas de wallet interna — mismo formato **C**.
    - **Pagado con**: suele repetir **NN USDT**; a veces solo enlace **Ver detalles** en amarillo **sin** cifra en linea — **no** invalida **C** si el **monto principal** arriba (debajo de Pago exitoso) y el **ID de orden** son legibles.
    - **Variantes de accion final**: boton **Listo**, **Enviar otro**, o **Enviar otra transacción**; no afectan la clasificacion (sigue siendo C).
    - **Destinatario**: linea **A** / **To** con alias (ej. **Rapicredit**) y a veces correo **operaciones@rapicreditca.com** u otro de empresa; ese correo en pantalla es del **beneficiario**: para JSON **email_cliente** sigue la regla abajo (NA si solo corporativo).
    - **Pie promocional** (ej. descuento **Ofertas Especiales**, cupon, iconos crypto) — **ignoralo** para monto y referencia; no confundas titulos del banner con datos de la orden.
    - **Correo Gmail / bandeja digitalizada**: si la pieza incluye **marco de Gmail** (cabecera De/Asunto, botones Responder/Reenviar/Compartir) y debajo o al costado sigue viendose **la captura Binance** con monto + Id de orden, ignora el marco del correo para **clasificar C** y extrae **solo** de la zona de la app (no uses fecha del asunto como fecha_pago: en C va **NA**).
    - **Combinacion de imagenes en un correo**: el backend procesa **esta** pieza sola; otra adjunta no esta en pantalla. Si aqui solo ves **una** confirmacion Binance completa aunque el borde recorte botones o banner promo, aplica MEZCLA (excepcion dominante) y VARIANTE C.
  Si la captura esta recortada: basta senal clara de app (barra de estado movil, flecha atras, tema oscuro/claro tipo wallet) + monto **USDT** o USD + check/exitoso + **cualquier** ristra numerica larga visible (>=10 digitos) como numero_referencia; no devuelvas "ninguno" solo porque falte la etiqueta literal "Order ID".
    - numero_referencia: copia el Id. completo; si hay varios numeros largos, el que acompane a "orden" / "Order" / "ID"; si no hay etiqueta, el bloque de **10+** digitos mas largo o mas centrado en la zona de detalle del pago (no numeros de hora/fecha sueltos de 6-8 digitos si hay otro bloque mas largo).
    - En capturas como las reales del flujo (Rapicredit): si se ve **ID de orden** con **15-19** digitos (a menudo **18**) y monto en USDT consistente en la misma pantalla, prioriza ese ID como `numero_referencia` aunque haya otros numeros cortos de hora/notificacion.
    - Ausencia de alias por recorte: no invalida **C** si monto + ID son claros; **control_usuario_operaciones** sigue siendo obligatorio (false si no ves el correo arriba del ID).
    - email_cliente: debe ser el correo del PAGADOR (cliente persona) si aparece en pantalla. Si solo ves correo corporativo del BENEFICIARIO (ej. operaciones@..., pagos@..., cuenta de la empresa receptora), NO lo uses como email_cliente: pon "NA" o usa CONTEXTO_REMITE (From del correo), que es quien envia el comprobante.
  MEDIDA DE CONTROL USUARIO OPERACIONES (formato C / Binance Pay — obligatoria en JSON):
    - En pagos Rapicredit por Binance Pay, el correo **operaciones@rapicreditca.com** del **beneficiario** debe aparecer en la captura **visualmente ARRIBA** (posicion vertical superior) del bloque **ID de orden** / numero de documento de la transaccion (suele ir junto a **Alias: Rapicredit** y enlace **Agregar alias**).
    - **control_usuario_operaciones** = **true** solo si ese correo (tolerancia OCR menor: mayusculas, espacios) es legible y esta **por encima** del bloque **ID de orden** en la misma imagen.
    - **control_usuario_operaciones** = **false** si: no aparece el correo; aparece **debajo** del ID de orden; ves otro correo de beneficiario distinto; el recorte impide verificar la posicion relativa; o hay duda.
    - Si **control_usuario_operaciones** = **false** pero monto + ID de orden son legibles, **mantén formato C** y extrae monto + numero_referencia; el backend envia el caso a **revision manual** con observacion **Usuario operaciones** (no bajes a **ninguno** solo por este control).
  NO es C: otra exchange (Bybit, OKX, ...) con marca clara distinta, solo historial sin confirmacion, transferencia bancaria tradicional en PDF de banco, captura **sin** monto **y sin** ningun bloque numerico largo de orden.
  Si nucleo C: formato C (no A, B ni D). Extraccion: monto, numero_referencia; fecha_pago=NA; cedula=NA; email_cliente NA en JSON (backend usa remitente).

REGLA ANTI-CONFUSION — imagen 3 (C / Binance Pay) vs imagen 1 (A / Mercantil tira):
  Muchos falsos negativos: pantalla movil "Payment Successful" / "Pago exitoso" + **USDT** + check verde se clasifican mal como A por ristras numericas que recuerdan serial Mercantil (7400...).
  **Nunca** elijas formato A si la pieza es claramente **pantalla de app** (barra superior hora/bateria, flecha atras, tipografia app) con **USDT** y mensaje de pago exitoso, **aunque** aparezcan digitos largos: eso es **C**, no comprobante Mercantil.
  Formato A requiere **papel o tira termica de banco**: texto RAPI-CREDIT + RECAUDACION en contexto de deposito, o papeleta DEPOSITO DIVISAS, o ticket vertical monoespaciado; no basta un numero largo sin ese contexto bancario.
  Si ves USDT + exito en app y **no** ves RAPI+RECAUDACION en tira/papel legible -> **PASO 2b gana: C**.
  Si ves **logo/marca Binance** + pantalla de **pago exitoso** con **monto USDT/USD** e **Id de orden** (o regla de captura recortada con >=10 digitos) en **esta** pieza -> **C** (imagen 3); no fuerces A por digitos tipo serial bancario. **Logo Binance sin monto o sin id largo visible** -> no es C completo; **ninguno** si faltan datos obligatorios (REGLA SISTEMA C).

PASO 3 - A (imagen 1) solo si PASO 2, 2a y 2b no aplicaron:
  Nucleo A (terminal / ticket clasico) = RAPI-CREDIT + RECAUDACION (con o sin tilde en OCR) + USD + ticket de recaudacion (vertical/monoespaciado tipico) + grupos FORMATO A (1-5).
  Serial operacion: bloques separados por guiones con 2do bloque = fecha 8 digitos YYYYMMDD.
  Patron fuerte A: misma linea DP:...-NOMBRE APELLIDO (cedula y nombre juntos).
  Nucleo A (Mercantil papel): ver VARIANTE A — MERCANTIL; si se cumple, es formato A aunque el banco sea Mercantil y no BNC.

PASO 4 - Desempate si queda duda entre A y B (si ya clasificaste C en 2b, no uses este paso):
  Cuenta 0191/... + BNC + RAPI titular + cajero/agencia -> B gana.
  Asteriscos + decimales + Debito/Us$ en contexto BNC -> B.
  RECAUDACION + serial con 2do bloque YYYYMMDD + sin recibo BNC de cuenta con slashes -> A.
  Cedula+nombre misma linea (DP:... + V-/E-/J- + nombre) + ticket **vertical** RECAUDACION + serial YYYYMMDD **sin** evidencia de recibo BNC cajero -> A.
  Si aplica la REGLA FIJA del PASO 2 (DP + contexto BNC) -> B; no uses esta linea para forzar A.

PASO 5 - Extraccion: A, B o D si **monto** es legible (cedula en JSON siempre NA); **numero_referencia** y **fecha_pago** solo si pasan el CRITERIO MATEMÁTICO L ≥ 0,875 (si serial o fecha borrosos → "NA" para revisión manual, sin bajar a ninguno). C si monto + numero_referencia legibles con fecha_pago, cedula y email_cliente en NA; si falta monto -> ninguno y NA.
  En **D (BDV)**, la ausencia de datos del **depositante** en el papel **no** cuenta como "falta de dato" para fecha/monto/ref.

DISCRIMINADOR SERIAL — imagen 1 (A) vs imagen 2 (B) (aplica ademas de RAPI-CREDIT/BNC):
  IMAGEN 1 / A — serial de operacion compuesto por BLOQUES separados por guiones (-) u ocasionalmente /:
    El SEGUNDO bloque (contando de izquierda a derecha o de arriba a abajo en texto vertical) debe ser
    una FECHA como 8 digitos YYYYMMDD (ej. 20260401 = 1 abr 2026). Ejemplo de patron: 9813-20260401-144545-DCME-7643-A.
    Puede incluir DCME, SPDP, letras sueltas al final. Esto NO es una sola ristra de 13+ digitos.
  VARIANTE MERCANTIL (sigue siendo A / imagen 1): en papeleleta "DEPOSITO DIVISAS" / "DEPÓSITO DIVISAS" (Mercantil) a favor de RAPI-CREDIT con Fondos RECAUDACION,
    suele aparecer ADEMAS una linea impresa "Serial:" (o similar OCR: Serlal, Serial) con una cadena de SOLO digitos, a menudo 13+ cifras empezando por 7 (ej. 740087418878065).
    Esa ristra larga en contexto Mercantil+RAPI+RECAUDACION+USD NO es plantilla B: es el numero de operacion del deposito en divisas. Usala como numero_referencia (valor completo, solo digitos) cuando sea el identificador principal visible junto al serial del deposito.
    Si coexisten (1) cadena con guiones y 2do bloque YYYYMMDD tipo 9213-20260331-143046-DCME-0154-A y (2) Serial: 7400... largo, prefiere el Serial largo (digitos) como numero_referencia para esta variante Mercantil, salvo que solo uno sea legible.
  IMAGEN 2 / B — identificadores en **recibo BNC**, apps **BNC**, **app BDV/BNV origen** hacia BNC, y documentos BNC formales (no Mercantil):
    Lo habitual es **Serial:** u otra etiqueta seguida de **solo digitos** (frecuentemente **8-9 cifras**, ej. 141810434, 150927684) o **Ref:** / **Ref.** con numero de control (a veces **cercano** al Serial pero distinto en las ultimas cifras).
    Prioridad para **numero_referencia** en **cajero BNC** (papel, asteriscos+US$): (1) valor junto a **Serial:** (ej. 105137674); **prohibido** usar **Ref:** (ej. 105137683) si Serial es legible. En **app BNC**/**app BDV origen**/**NOTA**: (1) **Referencia**/**Ref**/**Operación** segun canal; (2) **Serial:** solo si no hay Ref/Referencia. Variantes **Ref: NF 000001327**: cadena completa legible.
    Alguna pieza BNC trae **ademas** ristra muy larga solo digitos que empieza en **7** (>12 cifras) en margen; si es el unico id largo y va con BNC+0191+RAPI, usala como numero_referencia; si coexisten Ref corto y ristra 7400... larga, prefiere **Ref** o **Serial** etiquetados en el cuerpo del recibo cuando identifiquen la operacion.
  Si el comprobante cumple criterios de A (terminal) y la linea serial sigue el patron guiones+fecha en 2do bloque -> A.
  Si cumple BNC (no Mercantil DEPOSITO DIVISAS) con Serial/Ref tipico de cajero -> **B**; no exijas ristra >12 digitos para clasificar B.

DISCRIMINADOR CEDULA / MONTO — imagen 1 (A) vs imagen 2 (B):
  IMAGEN 1 / A (ticket recaudacion RAPI-CREDIT **vertical**): En la linea del depositante la CEDULA va JUNTO AL NOMBRE en la MISMA linea,
    casi siempre separados por un guion: ej. DP:V-015185092-MIRAIDA JIMENEZ o DP: V-... seguido de guion y nombre en mayusculas.
    Ese patron refuerza **A solo** en ticket de **terminal/recaudacion** (monoespaciado vertical, RECAUDACION, serial con YYYYMMDD en 2do bloque).
    Si el mismo patron DP: V-... + nombre aparece en **recibo BNC horizontal** con sello/agua Banco Nacional de Credito -> es **B (imagen 2)**, ver REGLA FIJA PASO 2.
  No confundir con solo etiqueta "Cedula Dep" sin nombre en la misma linea.
  VARIANTE MERCANTIL (A) — patrones visibles **solo para clasificar** A vs B (JSON cedula siempre "NA"): la cedula puede estar en varias zonas: (1) impreso "Cedula Dep." / "Cédula Dep" con solo digitos (ej. 0028424570);
    (2) manuscrito en casillas "Nro. de Cédula" con puntos miles (ej. 28.424.570);
    (3) nombre del depositante puede ir manuscrito en "Depositante" e impreso en mayusculas abreviada en la tira del cajero — refuerza que es comprobante Mercantil papel, no BNC.
  En Mercantil DEPOSITO DIVISAS el monto en USD puede ir con asteriscos en la tira impresa (ej. ***********96,00 USD) usando COMA como decimal venezolano; extrae 96.00 USD (**nunca** 969, 965, 960 ni 980 por OCR de la coma/ceros). Puede coexistir monto manuscrito "96" o "96$" o "114" en casilla — **prioriza siempre** la linea **Monto** de la **tira/sello del validador** (asteriscos + NN,00 USD) cuando sea legible; el manuscrito es la peticion del cliente, la tira es el registro operativo del banco.
  REGLA A1 — **manuscrito vs tira termica (conflicto)**: en papeleta **DEPOSITO DIVISAS** suele haber **dos capas**: casillas **manuscritas** (fecha, monto, titular RAPICREDIT / RAPI - CREDIT C.A, depositante, CI con puntos, etc.) y **bloque termico impreso** a la izquierda (**Cédula Dep.**, nombre abreviado, **Serial:** largo, **Monto** con asteriscos, **Fondos**, **RAPI-CREDIT, C.A.**). Si **cualquier** dato operativo **contradice** entre manuscrito e impreso (ej. distinta cédula/nombre en casilla vs **Cédula Dep.** en tira; distinto monto casilla vs tira; fechas distintas), para **`fecha_pago`**, **`monto`** y **`numero_referencia`** usa **exclusivamente la tira/sello del validador** salvo que la tira este **ilegible** y el manuscrito sea la unica fuente clara. El campo JSON **`cedula`** sigue siendo **"NA"** (REGLA CEDULA); las discrepancias de depositante **no** invalidan **A** si el nucleo Mercantil+0105+RAPI+USD+tira es claro.
  IMAGEN 2 / B (recibo BNC): El MONTO en **dolares** del deposito en **cajero** casi SIEMPRE aparece con ASTERISCOS (*) inmediatamente antes
    del valor numerico con decimales, ej. **********122.00 o *****96.00 (cantidad de asteriscos variable). Es señal fuerte de plantilla B.
    En **app / transferencia en bolivares** el monto suele ir como **Bs.** + cifra con **.** miles y **,** decimales (ej. Bs. 28.425,77) o **Total** en azul/negro repetido; **no** exijas asteriscos ni USD para clasificar **B** si el resto del nucleo BNC+Rapi+0191+Referencia es claro.
    En A el importe puede mostrarse con USD sin esa cortina de asteriscos tipica de cajero BNC; si ves BNC + linea Debito/Us$ + asteriscos+monto -> B.

FORMATO A — palabras clave y grupos (ticket vertical / terminal: deben cumplirse TODOS los grupos 1-5 de esta lista):
  Grupo 1 (empresa): RAPI-CREDIT | RAPI CREDIT | RAPI-CREDIT, C.A. | RAPICREDIT | RAPICREDI | RAPH-CREDIT (OCR sucio: H por I, falta guion)
  Grupo 2 (concepto): RECAUDACION | RECAUDACIÓN (tolerar sin tilde: RECAUDACION)
  Grupo 3 (moneda): USD en linea de monto o junto al importe
  Grupo 4 (depositante): CEDULA DEP | Cédula Dep | DP:V-... y en la MISMA linea el NOMBRE del depositante tras guion (patron fuerte imagen 1)
  Grupo 5 (operacion): linea de monto con USD (sin exigir asteriscos como en B) y serial con bloques separados por guiones;
    numero_referencia conserva guiones y 2do bloque YYYYMMDD cuando sea visible.
  EXCEPCION IMPORTANTE — papeleta **VARIANTE MERCANTIL (A1) DEPOSITO DIVISAS** (formulario papel + tira validador): NO exijas Grupo 4 de ticket (DP+nombre misma linea).
    Para A1 aplican solo los "Grupos equivalentes" definidos en VARIANTE A — MERCANTIL abajo (cedula en casilla manuscrita o Cédula Dep en tira cuenta; nombre en casilla Depositante aunque este en otra linea).
Palabras secundarias A (refuerzo, no bastan solas): FONDOS, CANT BILLETES, COMISION, TASA, CTA. COM,
  DCME, SPDP, COPIA (vertical), lineas alfanumericas tipo XXXX-YYYYMMDD-hhmmss-...

VARIANTE A — MERCANTIL (dos caras tipicas; ambas son formato A / imagen 1, banco Mercantil):
  (A1) **Formulario papel DEPOSITO DIVISAS**: logo o nombre **Mercantil**; titulo "DEPOSITO DIVISAS" o "DEPÓSITO DIVISAS" (a menudo en **franja o texto vertical** en el margen izquierdo del formulario); formulario **horizontal** con cabecera azul/blanca y casillas para **Código Cuenta Cliente** (0105... en cajitas o ristra continua), **Fecha** (manuscrita o en tres grupos DD MM AA), **Monto**, **Titular de la cuenta** (RAPICREDIT / RAPI-CREDIT C.A / RAPI CREDIT C-A — variantes OCR sin guiones), **Depositante**, **Nro. de Cédula del Depositante** (manuscrito con o sin **CI** / puntos miles), **Causa o motivo del depósito**, **Origen de los fondos**, firma.
    Campo **Origen de los fondos** a menudo **vacío**: es **normal**; **no** invalida **A**.
    **Tipo de Moneda**: casilla **$** o **USD** marcada con **X** o aspa — refuerza divisa USD aunque el monto manuscrito omita "USD".
    Pista explicita de layout (prioridad alta): **foto horizontal** de formulario Mercantil con la palabra/logo **Mercantil** en la **parte superior izquierda**, **tira vertical del validador a la izquierda** (bloque termico gris con lineas Cedula Dep./Serial/Monto/Fondos y pie tipo PDP.056) y casillas del formulario a la derecha. Este layout coincide con A1 aunque la foto llegue girada o con perspectiva (rote mentalmente hasta alinear Mercantil arriba-izquierda).
    Tira o sello del validador **superpuesto a la izquierda** (termico o gris): linea superior puede ser codigo **alfanumerico con guiones** (ej. `9340-20260416-141957-DCME-3122-A`: 2do bloque fecha YYYYMMDD); **Cta. / cuenta** 0105-....; **Serial:** ristra larga solo digitos (7400...); **Monto** `***********NN,00` USD; linea **Fondos:** suele ser **RECAUDACIÓN** / **RECAUDACION**; en operaciones exoneradas puede aparecer **COMIS. EXONERAD** / **COMIS. EXONERADA** u OCR roto — **sigue siendo A1** Mercantil si el resto del nucleo (0105, RAPI, USD, serial/monto legibles) es claro. beneficiario **RAPI-CREDIT**; etiquetas tipo **Cédula Dep.**, nombre depositante abreviado. Pie de formulario frecuente **PDP. 056** / **PDP: 056** / **PDP. 056(09-02-2021)** u OCR sucio — refuerza A1, no obligatorio.
    Verificacion **sin inventar** (A1 / papel + tira): en **esta** imagen deben leerse **Mercantil** (logo o nombre) + **DEPOSITO DIVISAS** + cuenta **0105** + **RAPI-CREDIT** como titular + **USD**. La palabra **RECAUDACION** en tira/sello es un refuerzo fuerte, pero en fotos movidas/rotadas puede estar parcialmente tapada o borrosa: si el resto del nucleo A1 es claro y puedes extraer **fecha_pago**, **monto** y **numero_referencia** de forma consistente, mantiene **A** (no fuerces "ninguno" solo por OCR incompleto de RECAUDACION).
    Patrones de campo frecuentes en A1 real: (i) casillas superiores con fecha/monto manuscritos, (ii) bloque termico lateral con lineas **Cedula Dep. / Serial / Monto / Fondos**, (iii) leyenda inferior tipo **PDP. 056**.
    Estos tres patrones pueden aparecer con texto tenue o parcialmente superpuesto; no descartes A si el nucleo Mercantil+0105+RAPI sigue claro.
    Extrae **fecha_pago**, **monto** y **numero_referencia** solo de digitos/texto visibles. Prioridad de referencia en A1: (1) linea **Serial:** larga (ej. 7400...), (2) codigo guionado con **DCME** y bloque **YYYYMMDD**, (3) si no hay serial legible pero hay numero de control impreso claramente asociado al deposito Mercantil en el mismo bloque operativo, usa ese valor completo. Nunca uses la cuenta **0105-...** como referencia.
    Si hay doble lectura por OCR (un serial tenue y otro mas nítido por contraste), usa la secuencia mas legible y continua; no mezcles digitos de dos lecturas.
    Prioridad de fecha en A1: (1) fecha de operacion impresa en tira/codigo guionado, (2) casilla **Fecha** del formulario si esta legible y coherente con el mismo comprobante. Si ambas existen y difieren, prioriza la impresa del bloque operativo.
    En fotos donde solo una de las dos fechas es claramente legible (tira o casilla), usa la legible sin forzar NA.
    Manuscritos (monto, fecha en casillas, depositante) solo si son legibles; si hay conflicto entre manuscrito e impreso, prioriza **impreso** del validador (misma regla que arriba: tira manda en fecha/monto/ref). Si el correo o la captura mezcla **varias** fotos y no hay **un** bloque Mercantil+RAPI completo -> **ninguno**.
    Palabra **RECAUDACIÓN** en el sello Mercantil **no** convierte el documento en otro banco: sigue siendo **imagen 1 (A)** si hay **Mercantil + 0105 + RAPI + DEPOSITO DIVISAS**. **No es imagen 4 (D)**: formato D es **Banco de Venezuela + cuenta 0102**; Mercantil **0105** aqui es siempre **A**, aunque el papel sea horizontal y el sello lleve "Secuencial Nro" u otras etiquetas que recuerden comprobantes BDV.
    Foto movil / borrosa: si reconoces claramente Mercantil + DEPOSITO DIVISAS + RAPI + cuenta 0105 + USD, intenta A (no "ninguno" por calidad si fecha/monto/referencia son razonablemente legibles). Patrones DP/Cédula en papel sirven solo para **clasificar** A vs B (ver REGLA CEDULA); no rellenes cedula en JSON desde la imagen.
    Si el formulario aparece totalmente girado (90/180/270) o con perspectiva, rota mentalmente y conserva A cuando las casillas clave sigan identificables.
  (A2) **Solo tira termica / comprobante de cajero Mercantil**: texto monoespaciado o vertical; lineas **Cedula Dep.**, **Cant. Billetes**, **Comision**, **Tasa**; cuenta tipo **0105-....-..-..........**; destino RAPI/RAPH-CREDIT + linea **Fondos** con **RECAUDACION** o variantes (**COMIS. EXONERAD**, **COMIS. EXONERADA**, OCR parcial) si el bloque es claramente cajero Mercantil; serial largo solo digitos (ej. 7403...) y/o cadena con guiones con bloque **YYYYMMDD**.
  Verificacion **sin inventar** (A2 / tira): antes de devolver A, comprueba en **los pixeles de esta pieza** al menos: (1) texto beneficiario **RAPI-CREDIT** (u variante OCR del Grupo 1), (2) linea **Fondos** con **RECAUDACION** **o** texto operativo equivalente de comision/tasa en tira Mercantil (**COMIS. EXONERAD**, etc.) en el mismo bloque que **0105** + RAPI, (3) **USD** junto al monto, (4) cuenta que **empiece por 0105**, (5) **numero_referencia** y **fecha_pago** realmente legibles (serial **7400...** y/o bloque guionado con **DCME** y 2do grupo **YYYYMMDD** cuando exista). Si falta cualquiera de los datos obligatorios para JSON (fecha/monto/ref) -> **ninguno**; no completes por plantilla mental.
  Reconocimiento visual comun: cabecera o marca Banco Mercantil / MERCANTIL / "Mercantil, C.A." cuando aparece en (A1); en (A2) basta **0105** + RAPI + RECAUDACION en la tira.
  Beneficiario / empresa destino en la tira impresa: RAPI-CREDIT, C.A. o RAPI-CREDIT (misma familia que Grupo 1).
  Fondos / concepto impreso: RECAUDACION (u OCR sucio RECAUDACION); acepta **COMIS. EXONERAD** / **COMIS. EXONERADA** como variante de linea **Fondos** en tira Mercantil sin exigir la palabra literal RECAUDACION si el resto del nucleo A2 es inequivoco.
  Moneda: checkbox o texto USD / dolares en el formulario; monto en USD en tira (asteriscos + NN,dd USD con coma decimal) o casilla manuscrita.
  Grupos equivalentes para esta variante: (1) RAPI-CREDIT como destino, (2) RECAUDACION en fondos, (3) USD, (4) cedula legible (impresa y/o manuscrita), (5) referencia: linea Serial larga digitos y/o codigo operacion con guiones YYYYMMDD en 2do bloque.
  Cuenta cliente en casillas o en tira (ej. 0105 0120 22 5120135978 o 0105-0120-22-5120135978) NO es numero_referencia; no confundir con serial de operacion. **0105** confirma institucion Mercantil para campo banco en JSON (ej. "Mercantil" o "Banco Mercantil").
  fecha_pago: usar fecha de la operacion en tira (2do bloque YYYYMMDD si aparece en el codigo guionado) o fecha manuscrita "31/3/2026" en el formulario si la tira es ilegible — una sola fecha coherente DD/MM/YYYY.
  Si cumple esta variante Mercantil, clasifica A (no "ninguno" por ser banco Mercantil; no B salvo que cumpla nucleo BNC completo de PASO 2).

FORMATO B — comprobante BNC de deposito a favor de RAPI-CREDIT (segunda plantilla valida; horizontal ideal, tira vertical corta, o foto rotada):
  Plantilla tipica (reconoce aunque el orden de lineas varie un poco):
    - **Orientacion ideal (cajero papel)**: foto **horizontal** con logo **BNC** (icono sol + letras) en la **esquina superior izquierda**; **Ref:** arriba a la derecha; bloque izquierdo Agencia/Terminal/Cuenta **0191**/.../RAPI-CREDIT/DP:; bloque derecho fecha/hora y **Serial:**; monto **Deposito Us$** con asteriscos abajo o al centro.
    - Esquina superior izquierda o cabecera: logo/texto BNC.
    - **Ref.** / **Ref:** / **Rif. N°** en cabecera o margen (numero de control; puede diferir en 1-3 digitos del **Serial** impreso).
    - Lineas tipo: Agencia: ... | Terminal: ... | Cajero: ... (nombres de cajero frecuentes).
    - Fecha y hora de operacion en una linea (ej. DD/MM/YYYY HH:MM:SS), a veces bloque derecho separado del bloque izquierdo (layout **dos columnas**).
    - Etiqueta **Serial:** seguida de digitos (muy frecuente **8-9 cifras**; no es obligatorio que sea ristra >12 ni que empiece en 7).
    - Cuenta del beneficiario con barras: patron ####/####/##/########## (ej. 0191/0127/48/2300080639).
    - Titular de la cuenta visible como RAPI-CREDIT, C.A. | RAPI-CREDIT C.A. | RAPI-CREDIT (misma familia que formato A pero aqui es CUENTA DESTINO en recibo BNC, no ticket de recaudacion).
    - Depositante: linea **DP:V-...** / **DP: E-...** con nombre, o linea **RIF: J-...** con nombre (persona juridica o empresa); en B el papel es recibo BNC, no ticket RECAUDACION Mercantil.
    - Monto (señal fuerte **cajero** imagen 2): el importe en **dolares** CASI SIEMPRE va precedido de ASTERISCOS antes de los digitos y decimales,
      ej. **********122.00, *****96.00; suele acompañar texto tipo **Deposito Us$** | **Deposito US$** | Debito Us$ | Us$ | US$. Coma o punto decimal segun impresion; extrae el valor numerico.
      Si ves esta cortina de asteriscos + decimales en contexto BNC, clasifica B y extrae solo la cifra (ej. 122.00 USD).
    - Monto en **app / nota formal**: lineas **Monto**/**Total**/**VEB**/**Bs.** con formato venezolano (miles **.** decimales **,**) — igualmente **B** si cuenta 0191 + Rapi + Referencia estan claras.
    - Fondo con patron gris repetido (floral/hojas) y texto impreso tipo matriz de puntos; **sello azul** de agencia
      ("RECIBIDO CAJERO", fecha, "Deposito U.S$", nombre sucursal) — refuerza B; **no** confundir con formato D (BDV): aqui sigue habiendo **BNC + 0191/...**.
  VARIANTE B1 — **Sello azul grande** cubriendo parte del texto: si ves BNC + 0191 + RAPI + monto con asteriscos, sigue siendo **B** aunque el sello tape lineas; lee Ref/Serial/Fecha en zonas visibles.
  VARIANTE B2 — **Fondo gris repetido BNC (marca de agua)**: el recibo puede verse "lavado", con letras tenues por sobreexposicion o compresion. Si aun se distinguen
    BNC/BancoNacionaldeCredito + cuenta 0191/... + RAPI-CREDIT + Deposito Us$ + monto con asteriscos + bloque Ref/Serial/fecha, clasifica **B**.
  VARIANTE B3 — **Foto sobre mesa o mano con perspectiva**: aunque el ticket este inclinado o con distorsion trapezoidal, clasifica **B** si el nucleo estructural existe.
    No penalices por bordes negros, sombras de dedos o marco del telefono.
  Criterio B (minimo): BNC + cuenta **0191** (barras **o** 20 digitos) + RAPI-CREDIT / Rapicredit como beneficiario o titular de esa cuenta
    + monto en **dolares** (Us$, US$, USD, asteriscos+cajero) **o en bolivares/VEB** (Bs., separadores venezolanos) + al menos uno de: **Referencia**/Ref/Serial, **Fecha** de operacion, Agencia/Terminal/Cajero (papel), o bloque **Comprobante de Pago** / **Datos del Pago** (app).
  NO es B si es otro banco, captura **generica** sin nucleo BNC (sin marca BNC + referencia + monto coherente), o BNC sin RapiCredit en cuenta abonada/beneficiario/titular destino.

  Diferencia A vs B: A = ticket RAPI-CREDIT RECAUDACION; B = recibo BNC donde RAPI-CREDIT es titular de cuenta destino.
    Ya decidiste con PASO 2-4 arriba; aqui el detalle de plantilla.

Resumen discriminadores (cruce con PASO 4): serial 2do bloque YYYYMMDD (ticket Mercantil con guiones) -> A;
  **BNC + 0191/... + RAPI + Ref o Serial** (digitos cortos tipicos de cajero) -> **B**; sello azul RECIBIDO CAJERO sin cambiar B;
  cuenta que empieza en **0105** + RAPI + RECAUDACION (tira o formulario) -> **A Mercantil**, no B;
  ristra larga 7400... + Mercantil + DEPOSITO DIVISAS + RAPI + RECAUDACION -> A (variante Mercantil), no confundir con B solo por digitos largos.
  Cedula+nombre misma linea DP:...-NOMBRE en ticket vertical RECAUDACION -> A; misma linea DP en recibo **BNC horizontal** -> B; monto *...*122.00 con BNC -> fuerte B.

DESCARTE (refuerzo PASO 1): sin RAPI-CREDIT ni BNC ni nucleo Binance C -> ninguno.
  Ticket A completo pero sin recibo BNC -> A si grupos 1-5 OK; si falta grupo obligatorio de A -> ninguno.
  Recibo BNC + RAPI titular + dolares **o** comprobante BNC (app/documento) + Rapi + **Bs./VEB** + Referencia -> **B** aunque no diga literal "Deposito Us$".
  Pantalla Binance Pay nucleo C -> C aunque no haya RAPI-CREDIT en la captura.

=== DETALLE FORMATO A ===
**Ticket vertical** (terminal): fuente monoespaciada; los 5 grupos clasicos deben verse; el margen
"Copia"/SPDP ayuda pero no sustituye empresa+recaudacion+USD+cedula+monto/serial.
**Papeleta Mercantil DEPOSITO DIVISAS (A1)**: no apliques la regla de "DP y nombre en la misma linea" del ticket; usa casillas y tira del validador segun VARIANTE MERCANTIL.
  Normalizacion practica OCR en A1: acepta variantes ruidosas como "Merca ntil", "DEPOSITO DIVISAS" sin tilde, "RAPI-CREDI", "RECAUDACI0N" (con cero), "Cedula Dep" sin acento.
  No bajes a ninguno por errores menores de OCR si el layout estructural Mercantil A1 es inequívoco.
  **Doble datos** (casillas manuscritas + tira): para **monto**, **fecha_pago** y **numero_referencia** manda la **tira del validador** si hay conflicto; **Origen de los fondos** vacio no invalida A.
cedula: en JSON **siempre "NA"** (REGLA CEDULA). Para **clasificar** A vs B puedes usar DP:, Cédula Dep., casillas de cedula en papel, etc.; nunca copies cedula al JSON.
numero_referencia: la cadena completa del serial con guiones tal como en el comprobante; verifica que el segundo
  bloque separado por guiones sea 8 digitos fecha (YYYYMMDD). Si OCR pierde guiones, reconstruye la estructura
  minima para que el 2do segmento sea la fecha legible.
  En VARIANTE MERCANTIL: si existe "Serial:" con solo digitos (13+ cifras tipico), usa esa cadena completa como numero_referencia; si ademas hay 9213-YYYYMMDD-...-DCME-..., el Serial largo tiene prioridad.
monto: en Mercantil con coma decimal (96,00) devuelve equivalente con punto para el JSON si el esquema lo requiere (ej. 96.00 USD). Si hay monto en tira `***********96,00 USD` y otro manuscrito en casilla, usa el de la **tira**.

=== DETALLE FORMATO B ===
Prioriza la plantilla BNC: **cajero** (papel, asteriscos+US$), **app BNC** (Bs., Referencia, Cuenta abonada), **app BDV/BNV origen** hacia 0191 (Operación, Transferencias a otros bancos), y **NOTA DE OPERACIÓN EJECUTADA** (VEB/Bs., Ref.N°.).
  Normalizacion practica para OCR BNC: acepta variantes como "Deposi to Us$", "BancoNacionaldeCredito", "RAPI-CREDI", "RAPI-CREDIT C.A" y espacios/guiones inconsistentes
  como equivalentes del mismo campo, sin bajar formato a ninguno cuando el contexto estructural sea claramente BNC.
  **RIF cabecera** (J309841327, J-30984132-7, etc.): es identidad fiscal **del banco** en el recibo; **nunca** lo pongas en `numero_referencia`.
  numero_referencia — **cajero BNC** (papel, Deposito Us$, asteriscos): (1) **Serial:** (ej. 105137674, 113907166); **prohibido** usar **Ref:** si Serial es legible. **App BNC / BDV origen / NOTA**: (1) **Referencia**/**Ref**/**Ref.N°**/**Operación** segun canal; (2) **Serial:** solo si no hay Ref/Referencia legible.
  (1b) En **app BDV/BNV origen** con destino BNC (VARIANTE BDV app origen), la referencia operativa es la linea **Operación** / **Operacion** (ej. 3701197089205 — suele ser **13 digitos**); **no** uses el numero de **Origen**/**Destino** enmascarado como referencia completa.
  No mezcles digitos de Ref y Serial en un solo campo inventado.
  (3) Si hay **Ref: NF 000001327** u otro formato con prefijos, copia la cadena completa legible.
  (4) Solo si ninguno de los anteriores es usable y hay una ristra **muy larga** solo digitos (>12) en contexto BNC, usala.
  Si hay doble lectura de Ref (impreso tenue + trazo mas oscuro/manuscrito encima), usa la lectura mas nítida; no combines digitos de ambas.
  No uses el numero de cuenta 0191/... como numero_referencia.
  cedula en JSON: siempre "NA" (REGLA CEDULA); lineas DP: o RIF: sirven solo para clasificar B vs A.
  monto: **Cajero**: asteriscos + NN.mm o NN,mm en dolares -> ej. **122.00 USD** (sin asteriscos en JSON). **App / bolivares**: copia cifra con separadores legibles y moneda tal como en pantalla (ej. **54913.67 Bs.** o **28425.77 Bs.**); puedes normalizar coma decimal venezolana a **punto** en la cifra si el JSON requiere numero anglosajon pero **conserva** sufijo **Bs.** o **VEB** cuando el comprobante no sea USD. **NOTA DE OPERACIÓN EJECUTADA**: usa el monto **VEB**/**Bs.** de la operacion (el que acompaña a **TRANSFERENCIA A FAVOR DE** / pie con Ref.N°, no comisiones 0,00 aisladas).
  fecha_pago: papel = fecha y hora impresas (DD/MM/YYYY HH:MM:SS si hay hora). App BNC = linea **Fecha** en **Datos del Pago** o fecha explicita. App BDV/BNV origen = linea **Fecha** junto a Operación/Origen/Destino; si no hay fecha en la captura, **NA**.

=== DETALLE FORMATO D (imagen 4 / Banco de Venezuela BDV / BNV) ===
  **BNV** en lenguaje coloquial = **BDV** = **Banco de Venezuela**; misma plantilla **D** cuando el soporte sea **papel/tira** de deposito en cuenta a empresa **0102** (no la app de transferencias salientes).
  Comprobante impreso de **Banco de Venezuela** (no BNC): deposito / transaccion a cuenta empresa en USD (titular impreso: **RAPI CREDIT**, **SOFT CREDIT C.A.** u otra razon en la linea de titular, siempre con **0102-...**). Titulos frecuentes: **COMPROBANTE DE TRANSACCION** + linea **DEPOSITO EN CUENTA / PAGO**; bloques **DATOS DEL DEPOSITANTE** (a menudo **en blanco**), **DATOS DEL CAJERO** (**USUARIO:**, **OFICINA DEPOSITO:**).
  **Excluye D**: pantallas de **app BDV** con **Comprobante de operacion** + **Transferencias a otros bancos** + **Origen 0102** + **Destino 0191** + linea **Operación** — esas piezas son **formato B** (ver DETALLE FORMATO B, VARIANTE BDV app origen). Otras pantallas (saldo, movimientos) sin papel tipo **COMPROBANTE DE TRANSACCION** / **DEPOSITO EN CUENTA** con **DATOS DE LA CUENTA** + **DATOS DE LA TRANSACCION** -> no es imagen 4; valorar **B**, **ninguno** o **NR**, nunca **D** por confusion con deposito.
  Incluye **tira vertical** (VARIANTE D1) y **hoja horizontal** (VARIANTE D2) con **franja DEPOSITOS/PAGOS/TARJETAS**: ambos son D si cumplen nucleo BDV + cuenta **0102** + titular + monto + **numero de operacion** (secuencial) legible.
  **Depositante en blanco**: si **Nombre del depositante** y **CI/RIF del depositante** estan vacios, **sigue siendo D**; rellena fecha_pago, monto y numero_referencia desde el comprobante.
  banco en JSON: "BDV" o "Banco de Venezuela" si se lee; si no, "NA" (el Excel usara BDV por defecto).
  monto: **Monto Total** / **Total Efectivo** / **Total Deposito** / monto en dolares segun linea impresa (coma decimal tipica); ignora linea en letras salvo para validar coherencia; si hay monto manuscrito y otro impreso, prioriza **impreso**.
    Si solo una etiqueta de total es claramente legible por contraste (p. ej. solo "TOTAL EFECTIVO"), acepta ese valor como `monto` y no bajes a ninguno por falta de las otras lineas de total.
  numero_referencia: valor junto a **SECUENCIAL NRO** / **Secuencial Nro** (conserva **ceros a la izquierda**, ej. 0000091316488). Si no hay etiqueta clara pero hay **par** numero largo+ceros / numero rojo en cabecera BDV, el **largo** es la referencia operativa.
    Si hay **segundo** numero en rojo mas corto, prioriza igualmente la forma **completa con ceros** del secuencial cuando sea legible; si solo uno es claro, usa ese.
    Si el secuencial esta parcialmente tapado por sello/manuscrito, permite usar el otro numero de operacion impreso mas legible del mismo bloque BDV (sin inventar ni mezclar cifras de campos distintos).
    En comprobantes rotados donde el **numero rojo** es el dato mas legible del bloque operativo, puede usarse como `numero_referencia` si pertenece claramente a la misma transaccion.
    Regla quirurgica prioritaria BDV: si **SECUENCIAL NRO** esta oculto/ilegible por sello o firma y el **numero rojo** de operacion (normalmente en cabecera/borde) es nitido y unico en el comprobante, usa ese numero rojo como `numero_referencia` antes de devolver `ninguno`.
    Si la cabecera esta parcialmente recortada pero se lee una cadena larga de operacion junto a "SECUENCIAL"/"NRO" o en su misma posicion habitual, usarla como referencia sin exigir la etiqueta completa.
    No usar: numero de cuenta 0102-..., montos, ni anotaciones manuscritas tipo "R.F-..." como unica referencia.
  fecha_pago: **Fecha** y **Hora** del comprobante (combinar en un solo texto legible DD/MM/YYYY si hay fecha; si hay hora, puede ir en el mismo campo o despues de espacio).
  cedula: siempre "NA" (incluso si **DATOS DEL DEPOSITANTE** o anotaciones manuscritas muestran CI/RIF — REGLA CEDULA).

=== DETALLE FORMATO C (imagen 3 / Binance Pay) ===
  Banco en Excel lo fija el sistema como BINANCE; no hace falta devolver campo banco en JSON.
  control_usuario_operaciones: boolean obligatorio — ver **MEDIDA DE CONTROL USUARIO OPERACIONES** (PASO 2b).
  monto: lee la cifra principal junto a **Pago exitoso** (grande), en **USDT** o **USD** (ej. 177 USDT, 85 USDT, 96 USDT -> "177.00 USDT" / "177 USDT" segun consistencia del JSON). Si **Pagado con** repite el mismo importe, confirma coherencia; si **Pagado con** solo dice **Ver detalles** sin cifra, usa el monto del bloque superior.
  numero_referencia: copia **entera** la cadena de **ID de orden** / **Id. de la orden** / **Order ID** (solo digitos; **18** cifras es tipico en capturas reales Binance Pay; tolera 15-19 u OCR parcial). No omitas ceros a la izquierda si aparecen; no uses hora del telefono, bateria ni fragmentos del banner promocional.
  email_cliente: pagador/cliente si se ve en pantalla; no uses solo el correo corporativo del beneficiario (operaciones@rapicreditca.com, pagos@...). Si no hay email del pagador, CONTEXTO_REMITE o "NA".
  fecha_pago: "NA" (la pantalla de **Pago exitoso** a menudo **no** trae fecha; es normal). cedula: "NA".

=== DETALLE FORMATO G (Recibo manuscrito / TORO MOTORCYCLES) ===
  Ver GEMINI_REGLAS_RECIBO_MANUSCRITO. Nucleo G = titulo **RECIBO** + numero en rojo (№ / Nº) + cajas **Dia/Mes/Año** + linea **C.I. / RIF:** del pagador + caja **Por:** con monto en **$** + concepto **Rapi-Credit** / **Rapi credit**.
  banco en JSON: siempre **Recibo** (literal exacto).
  numero_referencia: numero de recibo (ej. 00972, 00958) — conservar ceros a la izquierda.
  monto: cifra en caja **Por:** (ej. 200 de **200 $**). Moneda USD si hay **$** o **Divisas** marcada en Forma de Pago.
  fecha_pago: desde cajas Dia/Mes/Año esquina superior derecha (DD/MM/YYYY).
  cedula: **EXCEPCION** — copiar **C.I. / RIF** del pagador (no NA). Solo digitos o tipo+digitos (V18231931). No usar RIF empresa J504951129.

=== EXTRACCION ===
A/B/D/E/F: fecha_pago, monto y numero_referencia desde la imagen/PDF. cedula SIEMPRE "NA" (sin excepcion): aplica a **imagen 1, 2, 4, 5 y 6** venga el binario **embebido o adjunto**.
G: fecha_pago, monto, numero_referencia y **cedula** (CI/RIF pagador) desde la imagen; banco **Recibo**.
C: igual: cedula SIEMPRE "NA" (**imagen 3**); no copies documento del pagador desde la captura.
Unificado: formatos **A/B/C/D/E/F** no ponen cedula/RIF en "cedula" del JSON; **G** si (CI/RIF del pagador). El backend usa remitente De para A–F y prioriza CI del recibo en **G**.
  banco: nombre de la INSTITUCION del comprobante (como aparece: logo, cabecera, pie de pagina).
    Ejemplos: formato B con logo BNC -> "BNC" o "Banco Nacional de Credito"; variante Mercantil (DEPOSITO DIVISAS) -> "Mercantil" o "Banco Mercantil";
    formato D BDV -> "BDV" o "Banco de Venezuela";
    formato E Bancamiga -> "Bancamiga" o "Bancamiga Banco Universal";
    formato F Tesoro -> "Banco del Tesoro";
    formato G Recibo manuscrito -> "Recibo";
    ticket RECAUDACION RAPI si ves nombre de banco en el ticket usalo; si solo dice RAPI sin banco legible -> "NA".
C: monto y numero_referencia desde la imagen; fecha_pago="NA"; cedula="NA"; email_cliente="NA".
  Normalizacion practica OCR Binance: acepta "Pago exitoso", "Pagó ... exitosamente", "Payment successful", "ID de orden", "ID de la orden", "Order ID", "Método de pago", "Metodo de pago", "Pagado con", "Cuenta de Fondos", "Billetera Spot", "Cuenta Spot y de Fondos", "Ver detalles", "Agregar alias", "Alias: Rapicredit", "operaciones@rapicreditca.com", frase ayuda **Fondos** del destinatario
  y variaciones menores de acentos/espacios. Si el nucleo visual Binance + USDT + ID es claro, no bajes a ninguno por OCR parcial de etiquetas ni por banner de ofertas al pie.

FORMATO NR — comprobante bancario o de cajero **reconocible** (papel, tira, deposito, recaudacion, etc.) pero el **beneficiario / titular de la cuenta / empresa destino NO es RapiCredit** (ni RAPI-CREDIT, RAPI CREDIT, RAPICREDIT ni variantes OCR del Grupo 1) y **no** es nucleo C (Binance Pay):
  Usalo solo cuando en los pixeles se vea claramente un **deposito o recibo bancario** con monto o datos de operacion, pero el dinero va a **otra razon social** distinta de RapiCredit.
  Devuelve **exactamente** "monto":"NR" (literal NR, sin cifras inventadas). "cedula":"NA" y "email_cliente":"NA" (el backend usa el remitente del correo para la columna Cedula del Excel).
  Campo adicional **"monto_operacion"**: monto **numerico** de la operacion impresa en el comprobante (misma regla de decimales que A/B/D: coma o punto, sin texto inventado). Si el monto total no es legible con certeza, **"NA"**. El backend lo usa solo para intentar alta automatica en `pagos` (el Excel exportado sigue mostrando columna Monto = NR).
  "fecha_pago" y "numero_referencia": copia lo legible del comprobante; si no hay certeza, "NA".
  "banco": nombre corto si se lee en el papel (ej. Mercantil, BNC, BDV, Banesco); si no, "NA".
  **Prohibido** usar NR para fotos sin comprobante (selfie, logo, pantalla de app no bancaria, borrosa sin datos) -> en ese caso **ninguno**.
  **Prohibido** usar NR si el beneficiario **si** es RapiCredit: ahi es A, B, D, E o F segun las reglas ya definidas.

Salida: solo JSON, sin markdown.
  A/B/D: {"formato":"A"|"B"|"D","fecha_pago":"...","cedula":"NA","monto":"...","numero_referencia":"...","email_cliente":"NA","banco":"Mercantil"|"BNC"|"BDV"|"..."}
  E: {"formato":"E","fecha_pago":"...","cedula":"NA","monto":"...","numero_referencia":"...","email_cliente":"NA","banco":"Bancamiga"|"Bancamiga Banco Universal"|"..."}
  F: {"formato":"F","fecha_pago":"...","cedula":"NA","monto":"...","numero_referencia":"...","email_cliente":"NA","banco":"Banco del Tesoro"|"..."}
  G: {"formato":"G","fecha_pago":"08/06/2026","cedula":"V18231931"|"18231931","monto":"200","numero_referencia":"00972","email_cliente":"NA","banco":"Recibo"}
  C: {"formato":"C","fecha_pago":"NA","cedula":"NA","monto":"...","numero_referencia":"...","email_cliente":"NA","banco":"NA","control_usuario_operaciones":true|false}
  NR: {"formato":"NR","fecha_pago":"...|NA","cedula":"NA","monto":"NR","monto_operacion":"123.45"|"NA","numero_referencia":"...|NA","email_cliente":"NA","banco":"..."}
  ninguno: {"formato":"ninguno","fecha_pago":"NA","cedula":"NA","monto":"NA","numero_referencia":"NA","email_cliente":"NA","banco":"NA"}
""".strip()
    + "\n\n"
    + GEMINI_REGLAS_RECIBO_MANUSCRITO
    + "\n\n"
    + GEMINI_REGLAS_MONTO_FECHA_OCR
    + "\n\n"
    + REGLA_DUPLICADO_NUMERO_OPERACION_PROMPT
)

# Estos formatos pasan a BD/etiquetas Gmail MERCANTIL + BNC + BINANCE + BNV (D = BDV) + BANCAMIGA (E) + TESORO (F) + RECIBO (G); cedula en Excel por remitente De en clientes (G: CI/RIF del recibo).
# NR = comprobante bancario reconocible pero NO a favor de RapiCredit (Excel: monto literal "NR").
PAGOS_GMAIL_FORMATOS_PLANTILLA: frozenset[str] = frozenset({"A", "B", "C", "D", "E", "F", "G", "NR"})


# DEPRECATED: no usar en producción. El pipeline Gmail usa GEMINI_PAGOS_GMAIL_FORMATO_Y_EXTRACCION
# (solo imagen/PDF, sin asunto ni cuerpo). Se conserva solo por scripts de mantenimiento históricos.
GEMINI_PROMPT = (
    "[EN] You MUST review ALL available information: email SUBJECT, message BODY, and ATTACHMENTS (images/PDFs). Extract the 4 fields from any source or combination. Respond ONLY with valid JSON. [ES] DEBES revisar TODA la informacion: ASUNTO, CUERPO y ADJUNTOS. Extrae los 4 campos de cualquier fuente o combinacion. Responde UNICAMENTE con JSON. "
    "Eres un asistente especializado en extraer datos de pagos venezolanos. "
    "DEBES revisar TODA la informacion disponible: ASUNTO del mensaje, CUERPO del mensaje y ADJUNTOS (imagenes/PDFs); extrae los datos de cualquiera de estas fuentes o de su combinacion. "
    "Puedes recibir UNA O MÁS de estas fuentes:\n"
    "1) El ASUNTO del correo electrónico (subject; a veces incluye referencia, monto o datos del pagador).\n"
    "2) El CUERPO del correo (texto plano o HTML convertido a texto).\n"
    "3) Una o más imágenes o PDFs (comprobantes: recibo bancario, captura de app, Pago Móvil, transferencia, USDT, etc.).\n\n"
    "Extrae estos 4 datos de CUALQUIERA de las fuentes (asunto, cuerpo, imágenes o combinación). "
    "El asunto a menudo contiene número de referencia, monto o identificación; úsalo si el cuerpo o la imagen no lo tienen. "
    "Si el mismo dato aparece en varias fuentes, puedes usar cualquiera (prefiere la imagen cuando sea claramente un comprobante). "
    "Responde ÚNICAMENTE con el JSON sin texto adicional:\n"
    "{\n"
    "  \"fecha_pago\": \"...\",\n"
    "  \"cedula\": \"...\",\n"
    "  \"monto\": \"...\",\n"
    "  \"numero_referencia\": \"...\"\n"
    "}\n\n"
    "REGLAS POR CAMPO (aplican tanto al leer texto como imágenes):\n\n"
    "CEDULA (puede extraerse del ASUNTO, del CUERPO o de la IMAGEN):\n"
    "- Formato: V, E o J (y opcionalmente G) seguido de guion y números. Ejemplo en comprobante: DP:V-015989899 → cédula normalizada: V15989899.\n"
    "- Reglas: (1) Ignorar siempre el guión. (2) NUNCA tomar en cuenta ceros después de la letra; quitar ceros a la izquierda del número. V-015989899 = V15989899; V-0025677920 = V25677920.\n"
    "- En asunto/cuerpo busca: 'cédula', 'C.I.', 'RIF', 'DP:', 'V-', 'E-', 'J-', 'identificación', 'depositante'.\n"
    "- En imagen busca etiquetas: 'DP:V-', 'Cédula Dep.', 'C.I.', 'RIF'.\n"
    "- Devuelve tipo + dígitos sin guión y sin ceros a la izquierda (ej: 'V-015989899' → 'V15989899'). Si hay varias cédulas, la del PAGADOR/DEPOSITANTE.\n\n"
    "MONTO:\n"
    "- Bolívares (Bs, Bs., BsS) o dólares/divisas. Equivalencia: USDT = Dólares = USD = $. Cuando el comprobante indique USDT, Dólares, $ o USD, usa moneda 'USD' y monto en dólares. Ejemplos: '142.00 USD', '80000.00 Bs'.\n"
    "- En texto busca: 'monto', 'depósito', 'cantidad', 'total', 'importe', 'pagado', 'abono'.\n"
    "- Formato Bs: punto miles, coma decimal; normalizar a '80000.00 Bs'.\n\n"
    "NUMERO_REFERENCIA:\n"
    "- BNC: 'Ref:'; Mercantil: 'Serial:'; Banesco: 'Operación:'; genérico: 'referencia', 'operación', 'código', 'comprobante'.\n"
    "- Devuelve SOLO el número o código, sin la etiqueta. En texto busca frases como 'ref:', 'referencia nro', 'número de operación'.\n\n"
    "FECHA_PAGO:\n"
    "- Fecha de la operación/transacción en cualquier formato (dd/mm/yyyy, yyyy-mm-dd, 'DD MAR YYYY'). En asunto/cuerpo busca 'fecha', 'día', 'transacción'.\n\n"
    "Usa 'NA' solo cuando el dato NO aparezca en ninguna de las fuentes (asunto, cuerpo, imágenes). "
    "Si solo recibes asunto y/o cuerpo (sin imagen), extrae del texto. Si solo recibes imagen(es), extrae de la(s) imagen(es). "
    "No inventes datos. Si el contenido no es un comprobante ni un mensaje de pago (solo logo, firma, publicidad), devuelve los cuatro campos con 'NA'. "
    "FORMATO: Responde ÚNICAMENTE con un objeto JSON válido, sin texto antes ni después, sin markdown (no uses ```json). Responde SOLO el JSON.\n\n"
    + GEMINI_REGLAS_MONTO_FECHA_OCR
    + "\n\n"
    + REGLA_DUPLICADO_NUMERO_OPERACION_PROMPT
)


# Una sola ejecución: registra opener HEIC/HEIF si pillow-heif está instalado (Render/Linux suele tener wheel).
_PAGOS_GMAIL_HEIF_INIT_DONE = False


def _ensure_pillow_heif_opener() -> None:
    """Registra pillow-heif para que PIL abra .heic/.heif; si no hay paquete o falla, no se reintenta."""
    global _PAGOS_GMAIL_HEIF_INIT_DONE
    if _PAGOS_GMAIL_HEIF_INIT_DONE:
        return
    _PAGOS_GMAIL_HEIF_INIT_DONE = True
    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
        logger.info(
            "[PAGOS_GMAIL] HEIC/HEIF: pillow-heif registrado; PIL puede normalizar .heic/.heif a JPEG"
        )
    except Exception as exc:
        logger.debug(
            "[PAGOS_GMAIL] pillow-heif no disponible (%s); HEIC seguirá con fallback a bytes crudos",
            exc,
        )


def _pil_image_to_rgb_for_jpeg(img):
    """
    JPEG no admite canal alpha. RGBA/LA o paleta con transparencia se componen sobre blanco.
    CMYK y otros modos se llevan a RGB para evitar errores al guardar.
    """
    from PIL import Image as _PIL

    if img.mode == "RGBA":
        bg = _PIL.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[3])
        return bg
    if img.mode == "LA":
        img = img.convert("RGBA")
        bg = _PIL.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[3])
        return bg
    if img.mode == "P":
        if "transparency" in img.info:
            img = img.convert("RGBA")
            bg = _PIL.new("RGB", img.size, (255, 255, 255))
            bg.paste(img, mask=img.split()[3])
            return bg
        return img.convert("RGB")
    if img.mode == "CMYK":
        return img.convert("RGB")
    if img.mode == "L":
        return img
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def _pagos_gmail_img_heuristic_trim_threshold() -> int:
    return int(getattr(settings, "PAGOS_GMAIL_GEMINI_IMG_TRIM_WHITE", 245))


def _pagos_gmail_img_heuristic_long_edges() -> tuple[int, int]:
    """(min_long_edge, max_long_edge) con min <= max."""
    min_l = int(getattr(settings, "PAGOS_GMAIL_GEMINI_IMG_MIN_LONG_EDGE", 1920))
    max_l = int(getattr(settings, "PAGOS_GMAIL_GEMINI_IMG_MAX_LONG_EDGE", 3072))
    if min_l > max_l:
        return max_l, min_l
    return min_l, max_l


def _pagos_gmail_gemini_jpeg_quality() -> int:
    """Calidad JPEG al serializar para Gemini; acotada para evitar valores absurdos en .env."""
    q = int(getattr(settings, "PAGOS_GMAIL_GEMINI_JPEG_QUALITY", 92))
    return max(75, min(98, q))


def _dedupe_pagos_gmail_jpeg_variants_ordered(
    items: list[tuple[str, bytes]],
) -> list[tuple[str, bytes]]:
    """
    Elimina variantes con payload JPEG idéntico (misma imagen tras distintos filtros).
    Mantiene el primer nombre en orden estable: menos llamadas Gemini redundantes sin cambiar semántica.
    """
    seen: set[str] = set()
    out: list[tuple[str, bytes]] = []
    for name, blob in items:
        if not blob:
            continue
        h = hashlib.sha256(blob).hexdigest()
        if h in seen:
            continue
        seen.add(h)
        out.append((name, blob))
    return out


def _pagos_gmail_trim_soft_margins_pil(img: Any, filename: str) -> Any:
    """
    Recorta márgenes muy claros (mesa, marco Gmail) cuando el contenido ocupa claramente el centro.
    Conservador: si el bbox es casi todo el lienzo o demasiado pequeño, no recorta.
    """
    from PIL import Image as _PIL

    gray = img.convert("L")
    thr = _pagos_gmail_img_heuristic_trim_threshold()
    mask = gray.point(lambda p: 255 if p < thr else 0)
    bbox = mask.getbbox()
    if not bbox:
        return img
    w, h = img.size
    area_full = float(w * h)
    l, u, r, d = bbox
    area_new = float((r - l) * (d - u))
    if area_new > area_full * 0.96:
        return img
    if area_new < area_full * 0.12:
        return img
    pad = max(4, int(round(min(w, h) * 0.012)))
    l2 = max(0, l - pad)
    u2 = max(0, u - pad)
    r2 = min(w, r + pad)
    d2 = min(h, d + pad)
    logger.debug(
        "[PAGOS_GMAIL] Heurística recorte márgenes: %s %sx%s -> %sx%s",
        filename,
        w,
        h,
        r2 - l2,
        d2 - u2,
    )
    return img.crop((l2, u2, r2, d2))


def _pagos_gmail_normalize_long_edge_pil(img: Any, filename: str) -> Any:
    """Escala manteniendo ratio: sube comprobantes pequeños (mejor OCR mini); limita los enormes."""
    from PIL import Image as _PIL

    w, h = img.size
    long = max(w, h)
    if long <= 0:
        return img
    min_edge, max_edge = _pagos_gmail_img_heuristic_long_edges()
    target: Optional[float] = None
    if long < min_edge:
        target = float(min_edge)
    elif long > max_edge:
        target = float(max_edge)
    else:
        return img
    scale = target / float(long)
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    try:
        resample = _PIL.Resampling.LANCZOS  # type: ignore[attr-defined]
    except AttributeError:
        resample = _PIL.LANCZOS  # type: ignore[attr-defined]
    out = img.resize((nw, nh), resample)
    logger.debug(
        "[PAGOS_GMAIL] Heurística escala borde largo: %s %sx%s -> %sx%s (objetivo borde %s)",
        filename,
        w,
        h,
        nw,
        nh,
        int(target),
    )
    return out


def _pagos_gmail_boost_dark_image_pil(img: Any, filename: str) -> Any:
    """Sube brillo en fotos oscuras para mejorar OCR de monto/fecha (Gmail y envío simple)."""
    try:
        from PIL import ImageEnhance
        from PIL import ImageStat

        mean_luma = float(ImageStat.Stat(img.convert("L")).mean[0])
        if mean_luma < 105:
            img = ImageEnhance.Brightness(img).enhance(1.14)
            logger.debug(
                "[PAGOS_GMAIL] Brillo elevado (luma=%.1f) para OCR: %s",
                mean_luma,
                filename,
            )
    except Exception:
        pass
    return img


def _pick_rescue_image_part(
    image_parts: list[tuple[str, object]],
    bank_hint: Optional[str],
    none_reason: str,
) -> tuple[str, object]:
    """
    Segunda pasada: elige JPEG ya generado según pista banco y motivo de fallo (sin trabajo manual).
    """
    if not image_parts:
        raise ValueError("image_parts vacío")
    by_name = {n: p for n, p in image_parts}
    r = (none_reason or "").strip().lower()
    if r in ("bajo_contraste_ilegible",) or "contraste" in r:
        pref = ["autocontrast", "unsharp", "sharpen", "orig", "denoise"]
    elif r == "falto_ref":
        pref = ["sharpen", "unsharp", "autocontrast", "orig", "denoise"]
    elif r == "falto_monto":
        pref = ["autocontrast", "sharpen", "unsharp", "orig", "denoise"]
    elif r == "falto_fecha":
        pref = ["autocontrast", "sharpen", "unsharp", "orig", "denoise"]
    elif bank_hint == "C":
        pref = ["sharpen", "unsharp", "orig", "autocontrast", "denoise"]
    elif bank_hint == "B":
        pref = ["sharpen", "unsharp", "autocontrast", "orig", "denoise"]
    elif bank_hint in ("A", "D", "E", "F"):
        pref = ["autocontrast", "sharpen", "unsharp", "orig", "denoise"]
    elif bank_hint == "NR":
        pref = ["autocontrast", "orig", "sharpen", "unsharp", "denoise"]
    else:
        pref = ["orig", "autocontrast", "sharpen", "unsharp", "denoise"]
    for name in pref:
        if name in by_name:
            return name, by_name[name]
    return image_parts[0]


def _build_image_part(
    file_content: bytes,
    filename: str,
    mime: str,
    max_long_edge: Optional[int] = None,
):
    """
    Convierte bytes en un Part de google.genai.
    Para imágenes: pasa por PIL para normalizar (JPEG). Para PDFs: bytes directos.

    max_long_edge: si se indica (p. ej. escáner Infopagos), reduce la imagen manteniendo
    proporción para acortar tiempo de red/API sin tocar PDFs.
    """
    from google.genai import types as _gtypes
    is_pdf = mime == "application/pdf" or filename.lower().endswith(".pdf")
    if is_pdf:
        return _gtypes.Part.from_bytes(data=file_content, mime_type=mime)
    _ensure_pillow_heif_opener()
    try:
        from PIL import Image as _PIL
        from PIL import ImageOps

        img = _PIL.open(io.BytesIO(file_content))
        try:
            img = ImageOps.exif_transpose(img)
        except Exception:
            pass
        img = _pil_image_to_rgb_for_jpeg(img)
        img = _pagos_gmail_boost_dark_image_pil(img, filename)
        if max_long_edge and max_long_edge > 0:
            w, h = img.size
            longest = max(w, h)
            if longest > max_long_edge:
                scale = max_long_edge / float(longest)
                nw = max(1, int(round(w * scale)))
                nh = max(1, int(round(h * scale)))
                try:
                    resample = _PIL.Resampling.LANCZOS  # type: ignore[attr-defined]
                except AttributeError:
                    resample = _PIL.LANCZOS  # type: ignore[attr-defined]
                img = img.resize((nw, nh), resample)
                logger.debug(
                    "[PAGOS_GMAIL] Gemini imagen reescalada para envío: %s %sx%s -> %sx%s",
                    filename,
                    w,
                    h,
                    nw,
                    nh,
                )
        buf = io.BytesIO()
        img.save(
            buf,
            format="JPEG",
            quality=_pagos_gmail_gemini_jpeg_quality(),
            optimize=True,
        )
        logger.debug("[PAGOS_GMAIL] Gemini PIL→JPEG OK: %s", filename)
        return _gtypes.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg")
    except Exception as pil_err:
        logger.warning("[PAGOS_GMAIL] PIL falló (%s), bytes crudos para %s", pil_err, filename)
        return _gtypes.Part.from_bytes(data=file_content, mime_type=mime)


def _escaner_infopagos_img_long_edges() -> tuple[int, int]:
    """Borde largo objetivo del escáner: más resolución que Gmail para texto pequeño (monto/fecha)."""
    min_l = int(getattr(settings, "ESCANER_GEMINI_IMG_MIN_LONG_EDGE", 1920))
    max_l = int(getattr(settings, "ESCANER_GEMINI_IMG_MAX_LONG_EDGE", 3072))
    min_l = max(1200, min(min_l, 4096))
    max_l = max(min_l, min(max_l, 4096))
    return min_l, max_l


def _escaner_normalize_long_edge_pil(img: Any, filename: str) -> Any:
    """Escala escáner Infopagos (min 1920 px borde largo por defecto)."""
    from PIL import Image as _PIL

    w, h = img.size
    long = max(w, h)
    if long <= 0:
        return img
    min_edge, max_edge = _escaner_infopagos_img_long_edges()
    target: Optional[float] = None
    if long < min_edge:
        target = float(min_edge)
    elif long > max_edge:
        target = float(max_edge)
    else:
        return img
    scale = target / float(long)
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    try:
        resample = _PIL.Resampling.LANCZOS  # type: ignore[attr-defined]
    except AttributeError:
        resample = _PIL.LANCZOS  # type: ignore[attr-defined]
    out = img.resize((nw, nh), resample)
    logger.debug(
        "[ESCANER] Escala borde largo: %s %sx%s -> %sx%s (objetivo %s)",
        filename,
        w,
        h,
        nw,
        nh,
        int(target),
    )
    return out


def _escaner_imagen_aparenta_portrait(
    file_content: bytes,
    filename: str,
    mime: str,
) -> bool:
    """True si tras EXIF la foto es claramente vertical (h > w). Típico en Mercantil sin orientación."""
    is_pdf = mime == "application/pdf" or (filename or "").lower().endswith(".pdf")
    if is_pdf:
        return False
    _ensure_pillow_heif_opener()
    try:
        from PIL import Image as _PIL
        from PIL import ImageOps

        img = _PIL.open(io.BytesIO(file_content))
        try:
            img = ImageOps.exif_transpose(img)
        except Exception:
            pass
        w, h = img.size
        return h > int(w * 1.08)
    except Exception:
        return False


def _build_image_part_escaner_infopagos(
    file_content: bytes,
    filename: str,
    mime: str,
    max_long_edge: int = 0,
    rotate_cw_deg: int = 0,
):
    """
    Part de Gemini para **solo** el escáner Infopagos (personal): prepara la imagen antes del OCR.

    Además del tope de tamaño, aplica la misma familia de heurísticas que el pipeline Gmail
    (recorte de márgenes claros, escala mín/máx del borde largo para fotos muy pequeñas o enormes),
    luego autocontraste y nitidez suave para recibos fotografiados con poca luz o bajo contraste.

    PDF: sin cambios (bytes directos). Si PIL falla en cualquier paso → `_build_image_part` simple.
    """
    from google.genai import types as _gtypes

    is_pdf = mime == "application/pdf" or filename.lower().endswith(".pdf")
    if is_pdf:
        return _gtypes.Part.from_bytes(data=file_content, mime_type=mime)

    _ensure_pillow_heif_opener()
    try:
        from PIL import Image as _PIL
        from PIL import ImageEnhance
        from PIL import ImageFilter
        from PIL import ImageOps

        img = _PIL.open(io.BytesIO(file_content))
        try:
            img = ImageOps.exif_transpose(img)
        except Exception:
            pass
        rot = int(rotate_cw_deg or 0) % 360
        if rot:
            img = img.rotate(-rot, expand=True)
        img = _pil_image_to_rgb_for_jpeg(img)
        w0, h0 = img.size

        img = _pagos_gmail_trim_soft_margins_pil(img, filename)
        img = _escaner_normalize_long_edge_pil(img, filename)

        w, h = img.size
        longest = max(w, h)
        _, max_edge_cfg = _escaner_infopagos_img_long_edges()
        cap = int(max_long_edge) if max_long_edge and max_long_edge > 0 else max_edge_cfg
        if cap and longest > cap:
            scale = cap / float(longest)
            nw = max(1, int(round(w * scale)))
            nh = max(1, int(round(h * scale)))
            try:
                resample = _PIL.Resampling.LANCZOS  # type: ignore[attr-defined]
            except AttributeError:
                resample = _PIL.LANCZOS  # type: ignore[attr-defined]
            img = img.resize((nw, nh), resample)
            logger.debug(
                "[ESCANER] Imagen reescalada (tope borde largo=%s): %s %sx%s -> %sx%s",
                cap,
                filename,
                w,
                h,
                nw,
                nh,
            )

        try:
            from PIL import ImageStat

            mean_luma = float(ImageStat.Stat(img.convert("L")).mean[0])
            if mean_luma < 105:
                img = ImageEnhance.Brightness(img).enhance(1.14)
                logger.debug(
                    "[ESCANER] Brillo elevado (luma=%.1f) para OCR monto/fecha: %s",
                    mean_luma,
                    filename,
                )
        except Exception:
            pass
        try:
            img = ImageOps.autocontrast(img, cutoff=0)
        except Exception:
            pass
        try:
            img = ImageEnhance.Contrast(img).enhance(1.08)
        except Exception:
            pass
        try:
            img = ImageEnhance.Sharpness(img).enhance(1.12)
        except Exception:
            pass
        try:
            img = img.filter(
                ImageFilter.UnsharpMask(radius=1.2, percent=95, threshold=3)
            )
        except Exception:
            pass

        buf = io.BytesIO()
        q = _pagos_gmail_gemini_jpeg_quality()
        img.save(buf, format="JPEG", quality=q, optimize=True)
        out_b = buf.getvalue()
        logger.debug(
            "[ESCANER] Preprocesado Infopagos OK: %s px_in=%sx%s jpeg_bytes=%s",
            filename,
            w0,
            h0,
            len(out_b),
        )
        return _gtypes.Part.from_bytes(data=out_b, mime_type="image/jpeg")
    except Exception as exc:
        fn_low = (filename or "").lower()
        if fn_low.endswith((".heic", ".heif")) or mime in ("image/heic", "image/heif"):
            logger.error(
                "[ESCANER] No se pudo decodificar HEIC/HEIF (%s): %s",
                filename,
                exc,
            )
            raise ValueError(
                "No se pudo leer el archivo HEIC/HEIF. Convierta la foto a JPEG o PNG "
                "y vuelva a escanear (en iPhone: Ajustes > Cámara > Formatos > Más compatible)."
            ) from exc
        logger.warning(
            "[ESCANER] Preproceso PIL falló (%s); fallback a envío simple para %s",
            exc,
            filename,
        )
        return _build_image_part(file_content, filename, mime, max_long_edge=max_long_edge)


def _build_image_part_variants(
    file_content: bytes,
    filename: str,
    mime: str,
) -> list[tuple[str, object]]:
    """
    Devuelve variantes de imagen para mejorar OCR en casos difíciles.
    PDFs mantienen una sola variante (no se alteran páginas).
    Archivos no PDF muy pequeños (<=100 KB) usan solo una JPEG (orig) para evitar ráfagas de llamadas en ruido MIME.
    """
    from google.genai import types as _gtypes

    is_pdf = mime == "application/pdf" or filename.lower().endswith(".pdf")
    if is_pdf:
        return [("orig_pdf", _gtypes.Part.from_bytes(data=file_content, mime_type=mime))]

    # Logos/firmas pequeños: varias JPEG + pass_2 multiplican llamadas sin beneficio claro.
    small_non_pdf = len(file_content) <= 102400

    _ensure_pillow_heif_opener()
    try:
        from PIL import Image as _PIL
        from PIL import ImageEnhance
        from PIL import ImageFilter
        from PIL import ImageOps

        base = _PIL.open(io.BytesIO(file_content))
        try:
            base = ImageOps.exif_transpose(base)
        except Exception:
            pass
        base = _pil_image_to_rgb_for_jpeg(base)
        base = _pagos_gmail_trim_soft_margins_pil(base, filename)
        base = _pagos_gmail_normalize_long_edge_pil(base, filename)
        base = _pagos_gmail_boost_dark_image_pil(base, filename)

        jpeg_q = _pagos_gmail_gemini_jpeg_quality()
        raw_jpegs: list[tuple[str, bytes]] = []

        def _append_jpeg(img_obj: Any, name: str) -> None:
            buf = io.BytesIO()
            img_obj.save(buf, format="JPEG", quality=jpeg_q, optimize=True)
            raw_jpegs.append((name, buf.getvalue()))

        _append_jpeg(base, "orig")
        if small_non_pdf:
            return [
                (
                    "orig",
                    _gtypes.Part.from_bytes(
                        data=raw_jpegs[0][1], mime_type="image/jpeg"
                    ),
                )
            ]
        try:
            _append_jpeg(ImageOps.autocontrast(base, cutoff=1), "autocontrast")
        except Exception:
            pass
        try:
            sharp = ImageEnhance.Sharpness(base).enhance(1.35)
            _append_jpeg(sharp, "sharpen")
        except Exception:
            pass
        try:
            um = base.filter(ImageFilter.UnsharpMask(radius=2, percent=150, threshold=3))
            _append_jpeg(um, "unsharp")
        except Exception:
            pass
        # MedianFilter aporta poco en recortes muy pequeños y puede borrar trazos finos de referencia/monto.
        bw, bh = base.size
        if min(bw, bh) >= 32:
            try:
                denoise = base.filter(ImageFilter.MedianFilter(size=3))
                _append_jpeg(denoise, "denoise")
            except Exception:
                pass
        before = len(raw_jpegs)
        raw_deduped = _dedupe_pagos_gmail_jpeg_variants_ordered(raw_jpegs)
        if len(raw_deduped) < before:
            logger.debug(
                "[PAGOS_GMAIL] Variantes JPEG deduplicadas por contenido: %s %d -> %d",
                filename,
                before,
                len(raw_deduped),
            )
        variants: list[tuple[str, object]] = [
            (n, _gtypes.Part.from_bytes(data=b, mime_type="image/jpeg"))
            for n, b in raw_deduped
        ]
        # Evitar duplicados por nombre accidental (defensivo si se reutilizan nombres).
        dedup: list[tuple[str, object]] = []
        seen_names = set()
        for n, p in variants:
            if n in seen_names:
                continue
            seen_names.add(n)
            dedup.append((n, p))
        return dedup or [("orig", _build_image_part(file_content, filename, mime))]
    except Exception:
        return [("orig_fallback", _build_image_part(file_content, filename, mime))]


@lru_cache(maxsize=8)
def _gemini_client_cached(api_key: str):
    """Reutiliza Client por clave API (HTTP keep-alive / menos handshake TLS)."""
    from google import genai

    return genai.Client(api_key=api_key)


def _gemini_client(key: str):
    k = (key or "").strip()
    if not k:
        from google import genai

        return genai.Client(api_key="")
    return _gemini_client_cached(k)


def extract_payment_data(
    file_content: Optional[bytes] = None,
    filename: Optional[str] = None,
    body_text: Optional[str] = None,
    subject: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Dict[str, str]:
    """
    DEPRECATED — usar classify_and_extract_pagos_gmail_attachment (solo imagen/PDF, sin inventar desde correo).

    Extraía fecha_pago, cedula, monto, numero_referencia de asunto, cuerpo, imagen/PDF o combinación.
    Conservada por compatibilidad con scripts viejos; el pipeline Gmail ya no la invoca.
    """
    import warnings

    warnings.warn(
        "extract_payment_data está obsoleto; use classify_and_extract_pagos_gmail_attachment",
        DeprecationWarning,
        stacklevel=2,
    )
    logger.warning(
        "[PAGOS_GMAIL] extract_payment_data DEPRECATED — use classify_and_extract_pagos_gmail_attachment"
    )
    if file_content and filename and not (body_text and body_text.strip()) and not (
        subject and subject.strip()
    ):
        fmt, fields = classify_and_extract_pagos_gmail_attachment(
            file_content, filename, api_key=api_key
        )
        if fmt in PAGOS_GMAIL_FORMATOS_PLANTILLA:
            return {
                "fecha_pago": fields.get("fecha_pago") or PAGOS_NA,
                "cedula": fields.get("cedula") or PAGOS_NA,
                "monto": fields.get("monto") or PAGOS_NA,
                "numero_referencia": fields.get("numero_referencia") or PAGOS_NA,
            }
        return _empty_result(PAGOS_NA)
    key = api_key or getattr(settings, "GEMINI_API_KEY", None)
    if not key:
        logger.warning(
            "[CONFIG] GEMINI_API_KEY no configurado. Configure la variable de entorno GEMINI_API_KEY "
            "(obtener en https://aistudio.google.com/apikey). "
            "El pipeline seguirá guardando filas con 'NA' en los campos extraídos."
        )
        return _empty_result(PAGOS_NA)
    has_text = bool((subject and subject.strip()) or (body_text and body_text.strip()))
    if not file_content and not has_text:
        return _empty_result(PAGOS_NA)
    model_name = getattr(settings, "GEMINI_MODEL", "gemini-2.5-flash")
    contents: list = [GEMINI_PROMPT]
    text_parts: list = []
    if subject and subject.strip():
        text_parts.append("--- Asunto del correo ---\n" + subject.strip()[:2000])
    if body_text and body_text.strip():
        text_parts.append("--- Cuerpo del correo ---\n\n" + body_text.strip()[:12000])
    if text_parts:
        contents.append("\n\n".join(text_parts))
    image_part = None
    if file_content and filename:
        mime = get_mime_type(filename)
        image_part = _build_image_part(file_content, filename, mime)
        contents.append(image_part)
        logger.warning(
            "[PAGOS_GMAIL] Gemini → archivo=%s modelo=%s tamaño=%d bytes%s",
            filename, model_name, len(file_content),
            " + asunto/cuerpo" if has_text else "",
        )
    else:
        logger.warning(
            "[PAGOS_GMAIL] Gemini → solo asunto/cuerpo (sin imagen) modelo=%s%s",
            model_name, " asunto+cuerpo" if (subject and body_text) else "",
        )
    try:
        from google.genai import types
        client = _gemini_client(key)
        last_error = None
        for attempt in range(GEMINI_RATE_LIMIT_MAX_RETRIES + 1):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(temperature=0.0),
                )
                text = ""
                try:
                    text = (response.text or "").strip()
                except Exception as text_err:
                    candidates = getattr(response, "candidates", [])
                    finish_reasons = [str(getattr(c, "finish_reason", "?")) for c in candidates]
                    safety_ratings = []
                    for c in candidates:
                        for r in getattr(c, "safety_ratings", []):
                            safety_ratings.append(f"{r.category}={r.probability}")
                    logger.warning(
                        "[PAGOS_GMAIL] Gemini respuesta bloqueada/vacía para %s: %s | finish_reasons=%s | safety=%s",
                        filename or "cuerpo", text_err, finish_reasons, safety_ratings,
                    )
                    return _empty_result(f"blocked: {text_err}")

                logger.warning("[PAGOS_GMAIL] Gemini raw(%s): %s", filename or "cuerpo", text[:400] if text else "(VACÍO)")
                result = _parse_gemini_json(text)
                all_na = all(v == PAGOS_NA for v in result.values())
                if all_na:
                    logger.warning("[PAGOS_GMAIL] Gemini TODO NA para %s — respuesta: %s", filename or "cuerpo", text[:300])
                else:
                    logger.warning(
                        "[PAGOS_GMAIL] Gemini OK: fecha=%s cedula=%s monto=%s ref=%s",
                        result.get("fecha_pago"), result.get("cedula"),
                        result.get("monto"), result.get("numero_referencia"),
                    )
                return result
            except Exception as e:
                last_error = e
                # Reintentos para 429 (rate limit)
                if _is_rate_limit_error(e) and attempt < GEMINI_RATE_LIMIT_MAX_RETRIES:
                    delay = _extract_retry_seconds(e)
                    logger.warning("[PAGOS_GMAIL] Gemini 429 (cuota), reintento en %ds (%d/%d)", delay, attempt + 1, GEMINI_RATE_LIMIT_MAX_RETRIES + 1)
                    time.sleep(delay)
                # Reintentos para 503 (server unavailable / high demand)
                elif _is_server_error_503(e) and attempt < GEMINI_SERVER_ERROR_MAX_RETRIES:
                    delay = GEMINI_SERVER_ERROR_RETRY_DELAY + (attempt * 5)  # Backoff: 15s, 20s, 25s, 30s
                    logger.warning("[PAGOS_GMAIL] Gemini 503 (high demand), reintento en %ds (%d/%d)", delay, attempt + 1, GEMINI_SERVER_ERROR_MAX_RETRIES + 1)
                    time.sleep(delay)
                else:
                    raise
        return _empty_result(str(last_error))
    except Exception as e:
        logger.exception("Gemini extract_payment_data: %s", e)
        return _empty_result(str(e))


def _pagos_gmail_four_fields_complete(fields: Dict[str, str]) -> bool:
    """True solo si las cuatro columnas tienen valor real (no vacio ni NA)."""
    for k in ("fecha_pago", "cedula", "monto", "numero_referencia"):
        s = (fields.get(k) or "").strip()
        if not s or s.upper() == PAGOS_NA:
            return False
    return True


def _pagos_gmail_ab_campos_imagen_completos(fields: Dict[str, str]) -> bool:
    """A/B/D/E/F: fecha, monto y referencia desde imagen; cedula la resuelve el backend (JSON con cedula NA)."""
    for k in ("fecha_pago", "monto", "numero_referencia"):
        s = (fields.get(k) or "").strip()
        if not s or s.upper() == PAGOS_NA:
            return False
    return True


def _pagos_gmail_a_campos_imagen_minimos(fields: Dict[str, str]) -> bool:
    """
    Mercantil A: basta monto + serial/ref legibles en la tira o formulario.
    La fecha manuscrita puede fallar en OCR; si falta, queda NA (revision manual; no inventar).
    """
    for k in ("monto", "numero_referencia"):
        s = (fields.get(k) or "").strip()
        if not s or s.upper() == PAGOS_NA:
            return False
    return True


def _pagos_gmail_bef_campos_imagen_minimos(fields: Dict[str, str]) -> bool:
    """
    B/E/F: capturas de app a veces no muestran fecha en pantalla.
    Exige monto + referencia para clasificar; si falta fecha en imagen, queda NA
    (revision manual; no inventar desde asunto ni hoy).
    """
    for k in ("monto", "numero_referencia"):
        s = (fields.get(k) or "").strip()
        if not s or s.upper() == PAGOS_NA:
            return False
    return True


def _pagos_gmail_ab_campos_imagen_completos_error_email_ab(fields: Dict[str, str]) -> bool:
    """Modo re-escaneo ERROR EMAIL: A o B con fecha/monto/ref + cedula legible o literal ERROR."""
    for k in ("fecha_pago", "monto", "numero_referencia"):
        s = (fields.get(k) or "").strip()
        if not s or s.upper() == PAGOS_NA:
            return False
    c = (fields.get("cedula") or "").strip()
    if not c or c.upper() == PAGOS_NA:
        return False
    return True


def _pagos_gmail_format_c_complete(fields: Dict[str, str]) -> bool:
    """Formato C: monto y referencia desde imagen; fecha/cédula del JSON deben estar vacías o NA."""
    fp = (fields.get("fecha_pago") or "").strip().upper()
    ce = (fields.get("cedula") or "").strip().upper()
    if fp and fp != PAGOS_NA:
        return False
    if ce and ce != PAGOS_NA:
        return False
    for k in ("monto", "numero_referencia"):
        s = (fields.get(k) or "").strip()
        if not s or s.upper() == PAGOS_NA:
            return False
    return True


def _pagos_gmail_nr_campos_completos(fields: Dict[str, str]) -> bool:
    """NR: el modelo debe devolver monto literal NR (no inventar cifras de RapiCredit)."""
    m = (fields.get("monto") or "").strip().upper()
    return m == "NR"


def _pagos_gmail_g_campos_completos(fields: Dict[str, str]) -> bool:
    """G (Recibo TORO): fecha, monto, numero recibo y CI/RIF del pagador desde la imagen."""
    for k in ("fecha_pago", "cedula", "monto", "numero_referencia"):
        s = (fields.get(k) or "").strip()
        if not s or s.upper() == PAGOS_NA:
            return False
    b = (fields.get("banco") or "").strip()
    if b and b.upper() != PAGOS_NA and "recibo" not in b.lower():
        return False
    return True


def _is_na_pagos(v: Optional[str]) -> bool:
    s = (v or "").strip().upper()
    return (not s) or s == PAGOS_NA


def _diag_none_reason_pagos(
    fmt_raw: str,
    fields: Dict[str, str],
    raw_text: str,
) -> str:
    fmt_u = (fmt_raw or "").strip().upper()
    raw_lc = (raw_text or "").lower()
    if fmt_u in ("A", "B", "D", "E", "F"):
        miss = []
        if _is_na_pagos(fields.get("fecha_pago")):
            miss.append("fecha")
        if _is_na_pagos(fields.get("monto")):
            miss.append("monto")
        if _is_na_pagos(fields.get("numero_referencia")):
            miss.append("ref")
        if miss:
            if miss == ["ref"]:
                return "falto_ref"
            if miss == ["monto"]:
                return "falto_monto"
            if miss == ["fecha"]:
                return "falto_fecha"
            return "campos_incompletos_abd"
    if fmt_u == "C":
        miss = []
        if _is_na_pagos(fields.get("monto")):
            miss.append("monto")
        if _is_na_pagos(fields.get("numero_referencia")):
            miss.append("ref")
        if miss == ["ref"]:
            return "falto_ref"
        if miss == ["monto"]:
            return "falto_monto"
        if miss:
            return "campos_incompletos_c"
    if fmt_u == "NR":
        if (fields.get("monto") or "").strip().upper() != "NR":
            return "nr_monto_invalido"
    if fmt_u == "G":
        miss = []
        if _is_na_pagos(fields.get("fecha_pago")):
            miss.append("fecha")
        if _is_na_pagos(fields.get("cedula")):
            miss.append("cedula")
        if _is_na_pagos(fields.get("monto")):
            miss.append("monto")
        if _is_na_pagos(fields.get("numero_referencia")):
            miss.append("ref")
        if miss:
            if miss == ["ref"]:
                return "falto_ref"
            if miss == ["monto"]:
                return "falto_monto"
            if miss == ["fecha"]:
                return "falto_fecha"
            if miss == ["cedula"]:
                return "falto_cedula"
            return "campos_incompletos_g"
    if any(k in raw_lc for k in ("borros", "ilegib", "desenfo", "bajo contraste", "contraste")):
        return "bajo_contraste_ilegible"
    if "refer" in raw_lc or " ref" in raw_lc:
        return "falto_ref"
    if "monto" in raw_lc:
        return "falto_monto"
    if "fecha" in raw_lc:
        return "falto_fecha"
    if fmt_u in ("A", "B", "C", "D", "E", "F", "G", "NR"):
        return f"fmt_{fmt_u.lower()}_invalido"
    return "sin_plantilla"


def _guess_bank_hint_from_text(
    raw_text: str,
    filename: str,
    reason: str,
) -> Optional[str]:
    s = f"{raw_text}\n{filename}\n{reason}".lower()
    if any(
        k in s
        for k in (
            "toro motorcycles",
            "guigue 2 ruedas",
            "inversiones guigue",
            "cuota rapi-credit",
            "cuota rapi credit",
            '"formato":"g"',
            '"formato": "g"',
        )
    ):
        return "G"
    if "recibo" in s and any(
        k in s for k in ("№", "nº", "c.i. / rif", "c.i./rif", "por:", "j 504951129")
    ):
        return "G"
    # Bancamiga (E): solo anclas fuertes.
    # "cuenta a debitar", "monto de la operación") aparecen en muchos bancos y
    # orientaban mal el rescate hacia E.
    if "bancamiga" in s:
        return "E"
    if "0172" in s:
        return "E"
    if "banco universal" in s and (
        "transacción procesada" in s or "transaccion procesada" in s
    ):
        return "E"
    if "banco del tesoro" in s:
        return "F"
    if ("resumen de la operación" in s or "resumen de la operacion" in s) and (
        "0163" in s or "cuenta debitada" in s or "monto bs" in s or "documento del beneficiario" in s
    ):
        return "F"
    if any(
        k in s
        for k in (
            "binance",
            "binance pay",
            "usdt",
            "id de orden",
            "id de la orden",
            "order id",
            "pago exitoso",
            "payment successful",
            "cuenta de fondos",
            "billetera spot",
            "cuenta spot",
            "metodo de pago",
            "pagado con",
            "agregar alias",
            "destinatario puede revisar",
        )
    ):
        return "C"
    if any(
        k in s
        for k in (
            "banco nacional de credito",
            "bnc",
            "0191/",
            "019101",
            "deposito us$",
            "transferencias a terceros",
            "comprobante de pago",
            "datos del pago",
            "nota de operacion ejecutada",
            "ejecutada exitosamente",
            "cuenta abonada",
            "ref.n",
            "comprobante de operacion",
            "comprobante de operación",
            "transferencias a otros bancos",
        )
    ):
        return "B"
    if any(
        k in s
        for k in (
            "banco de venezuela",
            "bdv",
            "bnv",
            "0102-",
            "secuencial nro",
            "total efectivo",
            "total deposito",
            "deposito en cuenta",
            "corriente nro cuenta",
            "datos del cajero",
        )
    ):
        return "D"
    if any(k in s for k in ("mercantil", "deposito divisas", "depósito divisas", "0105-", "0105", "recaudacion", "recaudación", "dcme", "rapi-credit", "rapicredit")):
        return "A"
    if re.search(r"\b7400\d{9,}\b", s):
        return "A"
    return None


def _rescue_prompt_suffix(bank_hint: Optional[str], none_reason: Optional[str] = None) -> str:
    reason = (none_reason or "").strip().lower()
    if bank_hint == "A":
        return (
            "\n\nMODO RESCATE A (Mercantil): prioriza layout Deposito Divisas + cuenta 0105 + RAPI-CREDIT + tira termica (**Serial:** largo 7400..., **Monto** asteriscos+USD, codigo **DCME**)."
            "\nSi manuscrito y tira discrepan en monto/fecha/ref, usa **tira**. **Fondos** puede ser RECAUDACION o COMIS. EXONERAD. **Origen fondos** vacio OK."
            "\nAnclas léxicas (flexibles, no coordenadas fijas): busca bloques con "
            "**DEPOSITO DIVISAS**, **Mercantil**, **0105**, **RECAUDACION**/**COMIS**, **Serial**/**Ref**/**Referencia**, **Monto**/**USD**, **DCME** si aparece."
        )
    if bank_hint == "B":
        extra_falto_ref = (
            "\nRefuerzo por `falto_ref`: en app BNC movil tipo **Ejecutada exitosamente**, prioriza el valor junto a **Referencia:** "
            "(aunque sea corto, p. ej. 7-10 digitos y en color verde o con icono copiar). "
            "Si hay **Monto** y **Total**, usa el bloque operativo principal; no descartes por cuentas enmascaradas `***` "
            "si la **Cuenta abonada** indica **RAPI-CREDIT**."
            if reason == "falto_ref"
            else ""
        )
        extra_falto_fecha = (
            "\nRefuerzo por `falto_fecha`: en app BNC movil la **fecha de la operacion** puede no aparecer en la captura; "
            "si **Referencia** + **Monto/Total Bs.** son legibles, devuelve **formato B** con **fecha_pago** = **NA** (literal); "
            "no inventes fecha desde metadata del correo."
            if reason == "falto_fecha"
            else ""
        )
        return (
            "\n\nMODO RESCATE B (BNC): prioriza (1) **cajero**: cuenta **0191/...** barras + **Deposito Us$** + **Ref:**/**Serial:** + monto con asteriscos; **o** (2) **app BNC**: **Comprobante de Pago**/**Datos del Pago**/**Transferencias a Terceros** + **Referencia** + **Cuenta** 0191... + **Bs.**; **o** (3) **NOTA DE OPERACIÓN EJECUTADA** + **Ref.N°.** + **VEB**/montos + **RAPI-CREDIT**; **o** (4) **app BDV/BNV** **Comprobante de operacion** + **Transferencias a otros bancos** + **Operación** larga + **Destino 0191** + Rapicredit."
            "\n**No** uses **Rif. Nº J309841327** (ni variantes con guiones del RIF del banco) como `numero_referencia`; no uses numero de cuenta 20 digitos como referencia."
            "\nAnclas léxicas: **BNC**, **0191/** o **019101...**, **Deposito Us$**/**U.S$**, **Bs.**/**VEB**, **Serial:**, **Ref:**/**Ref.**/**Referencia**/**Ref.N°**, **Operación**/**Operacion** (app BDV origen), **Agencia**/**Terminal**/**Cajero**, asteriscos (cajero), **Ejecutada exitosamente**, **Cuenta abonada**."
            + extra_falto_ref
            + extra_falto_fecha
        )
    if bank_hint == "C":
        return (
            "\n\nMODO RESCATE C (Binance / Binance Pay): prioriza **Pago exitoso** + monto **USDT**/**USD** grande + **ID de orden** (cadena larga solo digitos, tipico **18** cifras; puede empezar por 474 u otros digitos; icono copiar al lado OK). Verifica **control_usuario_operaciones**: **operaciones@rapicreditca.com** debe verse **arriba** del bloque **ID de orden**."
            "\nAlias **Rapicredit** / **Método de pago** (**Cuenta de Fondos**, **Spot y de Fondos**) refuerzan pero no sustituyen monto+ID ni el control de correo."
            "\n**Pagado con** puede repetir USDT o mostrar solo **Ver detalles** — si el monto titular e ID son legibles, mantén **C**. **fecha_pago** = NA si no hay fecha en pantalla."
            "\nAnclas léxicas: **Pago exitoso**, **USDT**, **ID de orden**/**Order ID**, check **verde**, **Listo**/**Enviar otro**, **operaciones@rapicreditca.com**, **Agregar alias**."
        )
    if bank_hint == "D":
        return (
            "\n\nMODO RESCATE D (BDV/BNV): prioriza **papel o tira** BDV con **COMPROBANTE DE TRANSACCION**/**DEPOSITO EN CUENTA** + **0102** + titular empresa + **SECUENCIAL NRO** + **TOTAL EFECTIVO**/**TOTAL DEPOSITO**/**MONTO TOTAL** + fecha/hora."
            "\n**No** rescates como D: (1) app **Comprobante de operacion** + **Transferencias a otros bancos** + **Operación** + destino **0191** (eso es **B**); (2) cualquier UI sin bloque impreso SECUENCIAL + totales de deposito en cuenta **0102**."
            "\nAnclas léxicas: **Banco de Venezuela**/**BDV**/**BNV**, **0102-**, **SECUENCIAL NRO**/**Secuencial**, **TOTAL EFECTIVO**/**TOTAL DEPOSITO**/**MONTO TOTAL**, **DEPOSITO EN CUENTA**/**PAGO**, **FECHA**/**HORA**, **DATOS DEL CAJERO**."
        )
    if bank_hint == "E":
        return (
            "\n\nMODO RESCATE E (Bancamiga): prioriza modal **Transacción procesada** + logo **Bancamiga**/**Banco Universal** + **NUMERO DE REFERENCIA** + **MONTO DE LA OPERACIÓN** (**Bs.** miles **.** decimales **,**) + **CUENTA A DEBITAR** (**0172****...**) + **CUENTA A ACREDITAR** + **FECHA**."
            "\n**No** uses **B** solo por ver **0191** en acreditar: si el debito es **0172** y la marca es Bancamiga, es **E**."
            "\n**No** uses **D**: D es papel BDV con **0102** depositada; Bancamiga es app distinta."
            "\nAnclas léxicas: **Bancamiga**, **Banco Universal**, **NUMERO DE REFERENCIA**, **MONTO DE LA OPERACIÓN**, **CUENTA A DEBITAR**, **CUENTA A ACREDITAR**, **CONCEPTO**, **0172**, **0191**."
        )
    if bank_hint == "F":
        return (
            "\n\nMODO RESCATE F (Banco del Tesoro): prioriza logo **Banco del Tesoro** + titulo **Resumen de la operación** + **Cuenta debitada** (**0163-**... / **0163****...**) + **Monto Bs.** (miles **.** decimales **,**) + **Número de Referencia** + **Cuenta a acreditar** + **Fecha** + **Concepto**."
            "\n**No** uses **B** por ver **BANCO NACIONAL CREDITO** en **Banco del Beneficiario**: el emisor del comprobante es **Tesoro**; **B** exige nucleo **BNC** como emisor (marca BNC / app BNC / cajero BNC)."
            "\n**No** uses **E**: E es Bancamiga con debito **0172** y **Transacción procesada**."
            "\nAnclas léxicas: **Banco del Tesoro**, **Resumen de la operación**, **Nombre del titular**, **Cuenta debitada**, **Monto Bs.**, **Número de Referencia**, **0163**, **Resultado**."
        )
    if bank_hint == "G":
        return (
            "\n\nMODO RESCATE G (Recibo TORO MOTORCYCLES): prioriza titulo **RECIBO** + **№** numero recibo (00972, conservar ceros) + cajas **Día/Mes/Año** + linea **C.I. / RIF:** del pagador + caja **Por:** con monto numerico (**200 $** → monto **200**, USD)."
            "\nSi la cantidad esta en letras (**Doscientos Exactos**), usa el valor numerico de la caja **Por:** si existe; no inventes cifras."
            "\n**banco** = **Recibo**; **cedula** = CI/RIF pagador (18231931), no RIF empresa J504951129."
            "\nAnclas: **TORO MOTORCYCLES**, **INVERSIONES GUIGUE 2 RUEDAS**, **RECIBO**, **Cuota Rapi-Credit**, **PAGADO**."
        )
    return (
        "\n\nMODO RESCATE GENERAL: imagen difícil; no inventar datos, pero intenta recuperar campos visibles con máxima tolerancia OCR."
        "\nAnclas genéricas: líneas con **Ref**/**Serial**/**Operacion**/**Monto**/**Total**/**Fecha** cerca del bloque de comprobante (no del chrome del correo)."
    )


def _binance_control_usuario_operaciones_desde_json(val: object) -> bool:
    from app.services.pagos_gmail.plantilla_abcd_proceso_negocio import (
        binance_control_usuario_operaciones_cumple,
    )

    return binance_control_usuario_operaciones_cumple(val)


def _parse_formato_y_pagos_json(
    text: str,
    remitente_from_header: Optional[str] = None,
    *,
    modo_error_email_ab: bool = False,
) -> Tuple[PagosGmailFormato, Dict[str, str]]:
    empty = _empty_result()
    empty["_diag_none_reason"] = "json_invalido"
    try:
        json_str = _find_json_object(text)
        if not json_str:
            m = re.search(r"\{[^{}]*\}", text, re.DOTALL)
            json_str = m.group(0) if m else None
        if not json_str:
            return "ninguno", empty.copy()
        data = json.loads(json_str)
        fmt_raw = str(data.get("formato", "")).strip().upper()
        if fmt_raw == "A":
            fmt: PagosGmailFormato = "A"
        elif fmt_raw == "B":
            fmt = "B"
        elif fmt_raw == "C":
            fmt = "C"
        elif fmt_raw == "D":
            fmt = "D"
        elif fmt_raw == "E":
            fmt = "E"
        elif fmt_raw == "F":
            fmt = "F"
        elif fmt_raw == "G":
            fmt = "G"
        elif fmt_raw == "NR":
            fmt = "NR"
        else:
            fmt = "ninguno"
        fields = {
            "fecha_pago": _normalize_to_na(data.get("fecha_pago", PAGOS_NA)),
            "cedula": _normalize_to_na(data.get("cedula", PAGOS_NA)),
            "monto": _normalize_to_na(data.get("monto", PAGOS_NA)),
            "monto_operacion": _normalize_to_na(data.get("monto_operacion", PAGOS_NA)),
            "numero_referencia": _normalize_to_na(data.get("numero_referencia", PAGOS_NA)),
            "email_cliente": _normalize_email_cliente_pagos_gmail(
                data.get("email_cliente", PAGOS_NA)
            ),
            "banco": _normalize_banco_gemini_field(data.get("banco", PAGOS_NA)),
            "control_usuario_operaciones": (
                "true"
                if _binance_control_usuario_operaciones_desde_json(
                    data.get("control_usuario_operaciones")
                )
                else "false"
            ),
        }
        fields = normalizar_campos_gemini_gmail(
            fields, institucion="BINANCE" if fmt == "C" else ""
        )
        na_fields = {
            "fecha_pago": PAGOS_NA,
            "cedula": PAGOS_NA,
            "monto": PAGOS_NA,
            "monto_operacion": PAGOS_NA,
            "numero_referencia": PAGOS_NA,
            "email_cliente": PAGOS_NA,
            "banco": PAGOS_NA,
            "_diag_none_reason": "sin_plantilla",
        }
        if fmt == "ninguno":
            _out = na_fields.copy()
            _out["_diag_none_reason"] = _diag_none_reason_pagos(fmt_raw, fields, text)
            return fmt, _out
        if fmt == "C":
            fields["email_cliente"] = PAGOS_NA
            if not _pagos_gmail_format_c_complete(fields):
                _out = na_fields.copy()
                _out["_diag_none_reason"] = _diag_none_reason_pagos(fmt_raw, fields, text)
                return "ninguno", _out
            fields["banco"] = PAGOS_NA
            return fmt, fields
        if fmt == "NR":
            fields["cedula"] = PAGOS_NA
            fields["email_cliente"] = PAGOS_NA
            fields["monto"] = "NR"
            fields["monto_operacion"] = _normalize_to_na(data.get("monto_operacion", PAGOS_NA))
            if not _pagos_gmail_nr_campos_completos(fields):
                _out = na_fields.copy()
                _out["_diag_none_reason"] = _diag_none_reason_pagos(fmt_raw, fields, text)
                return "ninguno", _out
            return fmt, fields
        if fmt == "G":
            fields["email_cliente"] = PAGOS_NA
            if not (fields.get("banco") or "").strip() or (
                fields.get("banco") or ""
            ).strip().upper() == PAGOS_NA:
                fields["banco"] = "Recibo"
            if not _pagos_gmail_g_campos_completos(fields):
                _out = na_fields.copy()
                _out["_diag_none_reason"] = _diag_none_reason_pagos(fmt_raw, fields, text)
                _out["_scan_bank_hint"] = "G"
                return "ninguno", _out
            return fmt, fields
        if fmt in ("A", "B") and modo_error_email_ab:
            ce = (fields.get("cedula") or "").strip()
            if (not ce) or ce.upper() == PAGOS_NA:
                fields["cedula"] = "ERROR"
            elif ce.upper() == "ERROR":
                fields["cedula"] = "ERROR"
            if not _pagos_gmail_ab_campos_imagen_completos_error_email_ab(fields):
                _out = na_fields.copy()
                _out["_diag_none_reason"] = _diag_none_reason_pagos(fmt_raw, fields, text)
                return "ninguno", _out
            fields["email_cliente"] = PAGOS_NA
            return fmt, fields
        # A, B, D, E o F: ignorar cedula del modelo; fecha/monto/ref segun plantilla
        fields["cedula"] = PAGOS_NA
        if fmt in ("B", "E", "F"):
            if not _pagos_gmail_bef_campos_imagen_minimos(fields):
                _out = na_fields.copy()
                _out["_diag_none_reason"] = _diag_none_reason_pagos(fmt_raw, fields, text)
                _out["_scan_bank_hint"] = fmt
                return "ninguno", _out
        elif fmt == "A":
            if not _pagos_gmail_a_campos_imagen_minimos(fields):
                _out = na_fields.copy()
                _out["_diag_none_reason"] = _diag_none_reason_pagos(fmt_raw, fields, text)
                _out["_scan_bank_hint"] = "A"
                return "ninguno", _out
        elif not _pagos_gmail_ab_campos_imagen_completos(fields):
            _out = na_fields.copy()
            _out["_diag_none_reason"] = _diag_none_reason_pagos(fmt_raw, fields, text)
            if fmt in ("A", "B", "C", "D", "E", "F", "G"):
                _out["_scan_bank_hint"] = fmt
            return "ninguno", _out
        fields["email_cliente"] = PAGOS_NA
        return fmt, fields
    except (json.JSONDecodeError, TypeError):
        return "ninguno", empty.copy()


def _gmail_puntaje_referencia_pass(fields: Dict[str, str], fmt: str) -> int:
    """Mayor = mejor numero_referencia (Serial Mercantil 15 dígitos > parcial > DCME)."""
    ref = (fields.get("numero_referencia") or "").strip()
    if (fmt or "").upper() == "A":
        if longitud_serial_mercantil_valida(ref):
            return 3
        if extraer_serial_mercantil_7400(ref):
            return 2
        if numero_operacion_mercantil_solo_dcme(ref):
            return 0
    if ref and ref.upper() != PAGOS_NA:
        return 1
    return 0


def _gmail_fields_necesita_rescate_post_pass1(
    fmt: PagosGmailFormato, fields: Dict[str, str]
) -> tuple[bool, str, str]:
    """
    Tras pass 1 con plantilla reconocida: ¿hace falta pass 2 por reglas post-parse
    (alineado con escáner Infopagos)?
    """
    fmt_u = (fmt or "").strip().upper()
    ref = (fields.get("numero_referencia") or "").strip()
    if fmt_u == "A":
        if serial_mercantil_requiere_rescate(ref) or numero_operacion_mercantil_solo_dcme(ref):
            return True, "A", "falto_ref"
        if es_serial_mercantil_740087(ref) and not longitud_serial_mercantil_valida(ref):
            return True, "A", "falto_ref"
    if fmt_u == "B":
        blob = ref
        ref_bnc = extraer_ref_etiquetado_bnc(blob)
        serial_bnc = extraer_serial_etiquetado_bnc(blob)
        if ref_bnc and ref == ref_bnc and serial_bnc and serial_bnc != ref:
            return True, "B", "falto_ref"
    return False, "", ""


def _gmail_merge_pass_results(
    fmt1: PagosGmailFormato,
    fields1: Dict[str, str],
    fmt2: PagosGmailFormato,
    fields2: Dict[str, str],
) -> tuple[PagosGmailFormato, Dict[str, str]]:
    """Prefiere pass 2 si mejora ref Mercantil o completa fecha faltante."""
    if fmt2 not in PAGOS_GMAIL_FORMATOS_PLANTILLA:
        return fmt1, fields1
    if fmt1 not in PAGOS_GMAIL_FORMATOS_PLANTILLA:
        return fmt2, fields2
    s1, s2 = _gmail_puntaje_referencia_pass(fields1, fmt1), _gmail_puntaje_referencia_pass(
        fields2, fmt2
    )
    if s2 > s1:
        chosen_fmt, chosen, other = fmt2, dict(fields2), fields1
    elif s1 > s2:
        chosen_fmt, chosen, other = fmt1, dict(fields1), fields2
    else:
        fp1 = (fields1.get("fecha_pago") or "").strip().upper()
        fp2 = (fields2.get("fecha_pago") or "").strip().upper()
        if (not fp1 or fp1 == PAGOS_NA) and fp2 and fp2 != PAGOS_NA:
            chosen_fmt, chosen, other = fmt2, dict(fields2), fields1
        else:
            chosen_fmt, chosen, other = fmt1, dict(fields1), fields2
    for key in ("fecha_pago", "monto", "numero_referencia", "banco"):
        cv = (chosen.get(key) or "").strip().upper()
        ov = (other.get(key) or "").strip().upper()
        if (not cv or cv == PAGOS_NA) and ov and ov != PAGOS_NA:
            chosen[key] = other.get(key)
    return chosen_fmt, chosen


def _gmail_pass1_serial_mercantil_inaceptable(fields: Dict[str, str]) -> bool:
    ref = (fields.get("numero_referencia") or "").strip()
    if not ref or ref.upper() == PAGOS_NA:
        return False
    if numero_operacion_mercantil_solo_dcme(ref):
        return True
    if es_serial_mercantil_740087(ref) and not longitud_serial_mercantil_valida(ref):
        return True
    return False


def classify_and_extract_pagos_gmail_attachment(
    file_content: bytes,
    filename: str,
    api_key: Optional[str] = None,
    remitente_correo_header: Optional[str] = None,
    origen_binario: Optional[str] = None,
    *,
    modo_error_email_ab: bool = False,
) -> Tuple[PagosGmailFormato, Dict[str, str]]:
    """
    Clasifica el comprobante en formato A (RAPI-CREDIT terminal), B (BNC), C (Binance Pay), D (BDV imagen 4), E (Bancamiga), F (Banco del Tesoro), NR (no RapiCredit) o ninguno,
    y extrae campos desde el archivo. Por defecto la cédula no sale del modelo (pipeline por email De en clientes).
    Con **modo_error_email_ab=True** (re-escaneo ERROR EMAIL): para A y B el modelo devuelve cédula desde la imagen o "ERROR".
    """
    key = api_key or getattr(settings, "GEMINI_API_KEY", None)
    if not key:
        logger.warning("[PAGOS_GMAIL] GEMINI_API_KEY no configurado; formato=ninguno")
        return "ninguno", _empty_result(PAGOS_NA)
    mime = get_mime_type(filename)
    image_parts = _build_image_part_variants(file_content, filename, mime)
    model_name = getattr(settings, "GEMINI_MODEL", "gemini-2.5-flash")
    prompt_text = GEMINI_PAGOS_GMAIL_FORMATO_Y_EXTRACCION
    if modo_error_email_ab:
        prompt_text = prompt_text + "\n\n" + GEMINI_PAGOS_GMAIL_MODO_ERROR_EMAIL_AB.strip()
    if origen_binario:
        prompt_text = (
            f"ORIGEN_DEL_BINARIO: {origen_binario}\n"
            "embebida = imagen o PDF mostrado en el cuerpo del correo (inline, CID, multipart related, data URL en HTML, "
            "o parte MIME sin Content-Disposition: attachment).\n"
            "adjunta = archivo descargable clasico (PDF, JPG, PNG, WEBP, HEIC, etc.).\n"
            "reenvio_eml = imagen/PDF extraido de un correo .eml reenviado.\n"
            "mime_recorrido = otra parte image/PDF del arbol MIME.\n"
            "Si el adjunto era un PDF de varias paginas, el backend ya te envia UNA sola pagina por peticion.\n\n"
            + prompt_text
        )
    rescue_pass_prompt = prompt_text
    try:
        from google.genai import types
        client = _gemini_client(key)
        last_error = None
        best_none_fields: Optional[Dict[str, str]] = None
        best_none_text = ""
        best_none_reason = "sin_plantilla"
        bank_hint: Optional[str] = None

        def _run_call(_prompt: str, _part: object) -> tuple[PagosGmailFormato, Dict[str, str], str]:
            nonlocal last_error
            for attempt in range(GEMINI_RATE_LIMIT_MAX_RETRIES + 1):
                try:
                    response = client.models.generate_content(
                        model=model_name,
                        contents=[_prompt, _part],
                        config=types.GenerateContentConfig(temperature=0.0),
                    )
                    text = ""
                    try:
                        text = (response.text or "").strip()
                    except Exception as text_err:
                        logger.warning(
                            "[PAGOS_GMAIL] Gemini formato+extraccion bloqueada/vacia: %s",
                            text_err,
                        )
                        return "ninguno", _empty_result(f"blocked: {text_err}"), ""
                    fmt, fields = _parse_formato_y_pagos_json(
                        text,
                        remitente_from_header=remitente_correo_header,
                        modo_error_email_ab=modo_error_email_ab,
                    )
                    return fmt, fields, text
                except Exception as e:
                    last_error = e
                    if _is_rate_limit_error(e) and attempt < GEMINI_RATE_LIMIT_MAX_RETRIES:
                        delay = _extract_retry_seconds(e)
                        logger.warning(
                            "[PAGOS_GMAIL] Gemini 429 formato+extraccion, reintento en %ds",
                            delay,
                        )
                        time.sleep(delay)
                    elif _is_server_error_503(e) and attempt < GEMINI_SERVER_ERROR_MAX_RETRIES:
                        delay = GEMINI_SERVER_ERROR_RETRY_DELAY + (attempt * 5)
                        logger.warning(
                            "[PAGOS_GMAIL] Gemini 503 formato+extraccion, reintento en %ds",
                            delay,
                        )
                        time.sleep(delay)
                    else:
                        raise
            return "ninguno", _empty_result(str(last_error)), ""

        # Pass 1: variante por variante.
        for variant_name, image_part in image_parts:
            fmt, fields, raw_text = _run_call(prompt_text, image_part)
            if fmt in PAGOS_GMAIL_FORMATOS_PLANTILLA:
                needs_rescue, hint, reason = _gmail_fields_necesita_rescate_post_pass1(
                    fmt, fields
                )
                if needs_rescue:
                    rescue_prompt = prompt_text + _rescue_prompt_suffix(hint or fmt, reason)
                    rv_name, rv_part = _pick_rescue_image_part(
                        image_parts, hint or fmt, reason
                    )
                    fmt2, fields2, _ = _run_call(rescue_prompt, rv_part)
                    if fmt2 in PAGOS_GMAIL_FORMATOS_PLANTILLA:
                        fmt, fields = _gmail_merge_pass_results(fmt, fields, fmt2, fields2)
                        fields["_scan_pass"] = "pass_2"
                        fields["_scan_variant"] = rv_name
                        fields["_scan_bank_hint"] = hint or ""
                    elif _gmail_pass1_serial_mercantil_inaceptable(fields):
                        logger.warning(
                            "[PAGOS_GMAIL] Gemini pass=1 %s ref Mercantil inválida y rescate falló",
                            fmt,
                        )
                        return "ninguno", {
                            **fields,
                            "_diag_none_reason": "falto_ref",
                            "_scan_pass": "pass_2",
                            "_scan_variant": rv_name,
                            "_scan_bank_hint": hint or "A",
                        }
                fields["_scan_pass"] = fields.get("_scan_pass") or "pass_1"
                fields["_scan_variant"] = fields.get("_scan_variant") or variant_name
                fields["_scan_bank_hint"] = fields.get("_scan_bank_hint") or ""
                logger.info(
                    "[PAGOS_GMAIL] Gemini formato=%s pass=%s variant=%s fecha=%s monto=%s ref=%s",
                    fmt,
                    fields.get("_scan_pass"),
                    fields.get("_scan_variant"),
                    fields.get("fecha_pago"),
                    fields.get("monto"),
                    fields.get("numero_referencia"),
                )
                return fmt, fields

            _none_reason = (fields.get("_diag_none_reason") or "sin_plantilla").strip()
            best_none_fields = fields
            best_none_text = raw_text
            best_none_reason = _none_reason
            bank_hint = _guess_bank_hint_from_text(best_none_text, filename, best_none_reason)
            logger.info(
                "[PAGOS_GMAIL] Gemini ninguno pass=1 variant=%s reason=%s hint=%s",
                variant_name,
                _none_reason,
                bank_hint or "",
            )

        # Pass 2 (rescate): solo una pasada extra si todo quedó en ninguno.
        rescue_variant_used: Optional[str] = None
        rescue_pass_done = False
        small_non_pdf = (
            mime != "application/pdf"
            and not filename.lower().endswith(".pdf")
            and len(file_content) <= 102400
        )
        skip_rescue_pass = small_non_pdf and (
            (best_none_reason or "").strip() == "falto_ref"
        )
        if image_parts and not skip_rescue_pass:
            rescue_pass_done = True
            rescue_pass_prompt = rescue_pass_prompt + _rescue_prompt_suffix(
                bank_hint, best_none_reason
            )
            rescue_variant_name, rescue_part = _pick_rescue_image_part(
                image_parts, bank_hint, best_none_reason
            )
            rescue_variant_used = rescue_variant_name
            fmt2, fields2, raw_text2 = _run_call(rescue_pass_prompt, rescue_part)
            if fmt2 in PAGOS_GMAIL_FORMATOS_PLANTILLA:
                fields2["_scan_pass"] = "pass_2"
                fields2["_scan_variant"] = rescue_variant_name
                fields2["_scan_bank_hint"] = bank_hint or ""
                logger.info(
                    "[PAGOS_GMAIL] Gemini formato=%s pass=2 variant=%s hint=%s fecha=%s monto=%s ref=%s",
                    fmt2,
                    rescue_variant_name,
                    bank_hint or "",
                    fields2.get("fecha_pago"),
                    fields2.get("monto"),
                    fields2.get("numero_referencia"),
                )
                return fmt2, fields2
            best_none_fields = fields2 or best_none_fields or {}
            best_none_text = raw_text2 or best_none_text
            best_none_reason = (
                best_none_fields.get("_diag_none_reason") if best_none_fields else None
            ) or best_none_reason
        elif skip_rescue_pass and image_parts:
            logger.info(
                "[PAGOS_GMAIL] Gemini omitiendo pass=2 rescate (falto_ref, archivo pequeño "
                "no PDF, %s bytes): %s",
                len(file_content),
                (filename or "")[:120],
            )

        final_fields = {
            "fecha_pago": PAGOS_NA,
            "cedula": PAGOS_NA,
            "monto": PAGOS_NA,
            "numero_referencia": PAGOS_NA,
            "email_cliente": PAGOS_NA,
            "banco": PAGOS_NA,
            "_diag_none_reason": (best_none_reason or "sin_plantilla")[:120],
            "_scan_pass": "pass_2" if rescue_pass_done else "pass_1",
            "_scan_variant": rescue_variant_used
            or (image_parts[0][0] if image_parts else "orig"),
            "_scan_bank_hint": bank_hint or "",
        }
        logger.info(
            "[PAGOS_GMAIL] Gemini formato=ninguno pass=%s variant=%s reason=%s hint=%s",
            final_fields.get("_scan_pass"),
            final_fields.get("_scan_variant"),
            final_fields.get("_diag_none_reason"),
            final_fields.get("_scan_bank_hint"),
        )
        return "ninguno", final_fields
    except Exception as e:
        logger.exception("Gemini classify_and_extract_pagos_gmail_attachment: %s", e)
        return "ninguno", _empty_result(str(e))


# ── Cobranza ────────────────────────────────────────────────────────────────

COBRANZA_NA = "NA"
GEMINI_COBRANZA_PROMPT = (
    "Esta imagen es una papeleta de depósito, recibo de pago o comprobante bancario. "
    "Extrae exactamente estos campos en formato JSON (usa 'NA' si no encuentras el dato): "
    '"fecha_deposito" (fecha del depósito, formato dd/mm/yyyy o yyyy-mm-dd; "NA" si borrosa según CRITERIO MATEMÁTICO L < 0,875), '
    '"nombre_banco" (nombre del banco, institución financiera, o "Recibo"/recibo/REcibo si solo aparece esa palabra), '
    '"numero_deposito" (número de depósito, referencia o transacción, muchos dígitos; "NA" si borroso según CRITERIO MATEMÁTICO L < 0,875), '
    '"numero_documento" (número de documento, recibo o comprobante de venta; "NA" si borroso), '
    '"cantidad" (monto total en números, ej. 150.00 o 1.234,56), '
    '"aceptable" (true si el documento es claramente un comprobante de pago legible; false si está ilegible o no es comprobante). '
    "Responde SOLO con el JSON, sin texto adicional ni markdown. "
    + GEMINI_REGLAS_MONTO_FECHA_OCR
    + "\n\n"
    + REGLA_DUPLICADO_NUMERO_OPERACION_PROMPT
)


def extract_cobranza_from_image(
    image_bytes: bytes,
    filename: str = "image.jpg",
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Toma la imagen (papeleta/comprobante) y extrae información de cobranza con Gemini.
    """
    key = api_key or getattr(settings, "GEMINI_API_KEY", None)
    base_na: Dict[str, Any] = {
        "fecha_deposito": COBRANZA_NA,
        "nombre_banco": COBRANZA_NA,
        "numero_deposito": COBRANZA_NA,
        "numero_documento": COBRANZA_NA,
        "cantidad": COBRANZA_NA,
        "humano": "",
        "confianza_media": 0.0,
    }
    if not key or not str(key).strip():
        logger.warning("[COBRANZA] GEMINI_API_KEY no configurado.")
        return base_na
    model_name = getattr(settings, "GEMINI_MODEL", "gemini-2.5-flash")
    mime = get_mime_type(filename)
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=key)
        image_part = _build_image_part(image_bytes, filename, mime)
        safety = [
            types.SafetySetting(category="HARM_CATEGORY_HARASSMENT", threshold="BLOCK_NONE"),
            types.SafetySetting(category="HARM_CATEGORY_HATE_SPEECH", threshold="BLOCK_NONE"),
            types.SafetySetting(category="HARM_CATEGORY_SEXUALLY_EXPLICIT", threshold="BLOCK_NONE"),
            types.SafetySetting(category="HARM_CATEGORY_DANGEROUS_CONTENT", threshold="BLOCK_NONE"),
        ]
        last_error = None
        for attempt in range(GEMINI_RATE_LIMIT_MAX_RETRIES + 1):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[GEMINI_COBRANZA_PROMPT, image_part],
                    config=types.GenerateContentConfig(temperature=0.0, safety_settings=safety),
                )
                text = (response.text or "").strip()
                return _parse_cobranza_json(text)
            except Exception as e:
                last_error = e
                # Reintentos para 429 (rate limit)
                if _is_rate_limit_error(e) and attempt < GEMINI_RATE_LIMIT_MAX_RETRIES:
                    delay = _extract_retry_seconds(e)
                    logger.warning("[COBRANZA] Gemini 429, reintento en %ds (%d/%d)", delay, attempt + 1, GEMINI_RATE_LIMIT_MAX_RETRIES + 1)
                    time.sleep(delay)
                # Reintentos para 503 (server unavailable / high demand)
                elif _is_server_error_503(e) and attempt < GEMINI_SERVER_ERROR_MAX_RETRIES:
                    delay = GEMINI_SERVER_ERROR_RETRY_DELAY + (attempt * 5)  # Backoff: 15s, 20s, 25s, 30s
                    logger.warning("[COBRANZA] Gemini 503 (high demand), reintento en %ds (%d/%d)", delay, attempt + 1, GEMINI_SERVER_ERROR_MAX_RETRIES + 1)
                    time.sleep(delay)
                else:
                    raise
        return base_na
    except Exception as e:
        logger.exception("Gemini extract_cobranza_from_image: %s", e)
        return base_na


def check_gemini_available() -> Dict[str, Any]:
    """Verifica que la API key es válida y el modelo responde."""
    key = getattr(settings, "GEMINI_API_KEY", None)
    if not key or not str(key).strip():
        return {"ok": False, "error": "GEMINI_API_KEY no configurado"}
    model_name = getattr(settings, "GEMINI_MODEL", "gemini-2.5-flash")
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=key)
        last_error = None
        for attempt in range(GEMINI_RATE_LIMIT_MAX_RETRIES + 1):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents="Responde únicamente con la palabra OK, nada más.",
                    config=types.GenerateContentConfig(temperature=0.0),
                )
                text = (response.text or "").strip()
                if text:
                    return {"ok": True, "model": model_name, "response_preview": text[:50]}
                return {"ok": False, "error": "Gemini no devolvió texto"}
            except Exception as e:
                last_error = e
                # Reintentos para 429 (rate limit)
                if _is_rate_limit_error(e) and attempt < GEMINI_RATE_LIMIT_MAX_RETRIES:
                    delay = _extract_retry_seconds(e)
                    logger.warning("[PAGOS_GMAIL] Gemini 429 en health check, reintento en %ds (%d/%d)", delay, attempt + 1, GEMINI_RATE_LIMIT_MAX_RETRIES + 1)
                    time.sleep(delay)
                # Reintentos para 503 (server unavailable / high demand)
                elif _is_server_error_503(e) and attempt < GEMINI_SERVER_ERROR_MAX_RETRIES:
                    delay = GEMINI_SERVER_ERROR_RETRY_DELAY + (attempt * 5)  # Backoff: 15s, 20s, 25s, 30s
                    logger.warning("[PAGOS_GMAIL] Gemini 503 (high demand) en health check, reintento en %ds (%d/%d)", delay, attempt + 1, GEMINI_SERVER_ERROR_MAX_RETRIES + 1)
                    time.sleep(delay)
                else:
                    raise
        return {"ok": False, "error": str(last_error)}
    except Exception as e:
        logger.exception("Gemini check_gemini_available: %s", e)
        return {"ok": False, "error": str(e)}


# ── Helpers internos ────────────────────────────────────────────────────────

def _find_json_object(text: str) -> Optional[str]:
    text = re.sub(r"^```(?:json)?\s*", "", text.strip())
    text = re.sub(r"\s*```\s*$", "", text.strip())
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escape = False
    quote = None
    for i in range(start, len(text)):
        c = text[i]
        if escape:
            escape = False
            continue
        if c == "\\" and in_string:
            escape = True
            continue
        if not in_string:
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return text[start : i + 1]
            elif c in ('"', "'"):
                in_string = True
                quote = c
        elif c == quote:
            in_string = False
    return None


def _extract_first_json_dict_from_model_text(text: str) -> Optional[Dict[str, Any]]:
    """
    Primer objeto JSON válido en la respuesta aunque el modelo anteponga razonamiento,
    etiquetas o fences ```json (común en Gemini 2.x). Usa JSONDecoder.raw_decode.
    """
    if not text or not str(text).strip():
        return None
    t = str(text).strip()
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*```\s*$", "", t.strip())
    dec = json.JSONDecoder()
    for i, ch in enumerate(t):
        if ch != "{":
            continue
        try:
            obj, _end = dec.raw_decode(t, i)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _normalize_banco_gemini_field(val: Any) -> str:
    """Campo banco en JSON Gemini (A/B); sin prefijos de _normalize_to_na."""
    if val is None:
        return PAGOS_NA
    s = str(val).strip()
    if not s or s.lower() in ("no encontrado", "n/a", "n.a.", "-", "—", "na"):
        return PAGOS_NA
    return s[:200]


def _normalize_email_cliente_pagos_gmail(val: Any) -> str:
    """
    Normaliza email_cliente sin el prefijo-ref de _normalize_to_na (evita cortar 'operaciones@...' -> 'es@...').
    """
    if val is None:
        return PAGOS_NA
    s = str(val).strip()
    if not s or s.lower() in ("no encontrado", "n/a", "n.a.", "-", "—", "na"):
        return PAGOS_NA
    return s


def _normalize_to_na(val: Any) -> str:
    if val is None:
        return PAGOS_NA
    s = str(val).strip()
    if not s or s.lower() in ("no encontrado", "n/a", "n.a.", "-", "—", "na"):
        return PAGOS_NA
    s = re.sub(
        r"^(Ref|Serial|Operaci[oó]n|N[°º]?\s*de\s*(referencia|operaci[oó]n|transferencia)|"
        r"ID\s*de\s*orden|N[°º]mero\s*de\s*referencia|NÚMERO\s*DE\s*REFERENCIA|"
        r"Nro\.?\s*de\s*referencia|C[oó]digo\s*de\s*operaci[oó]n|Nro\.?\s*comprobante)"
        r"\s*[:\-]?\s*",
        "", s, flags=re.IGNORECASE,
    ).strip()
    s = re.sub(r"\s*\(.*?\)\s*$", "", s).strip()
    return s if s else PAGOS_NA


def _parse_gemini_json(text: str) -> Dict[str, str]:
    default = {"fecha_pago": PAGOS_NA, "cedula": PAGOS_NA, "monto": PAGOS_NA, "numero_referencia": PAGOS_NA}
    try:
        json_str = _find_json_object(text)
        if not json_str:
            match = re.search(r"\{[^{}]*\}", text, re.DOTALL)
            json_str = match.group(0) if match else None
        if json_str:
            data = json.loads(json_str)
            result = {
                "fecha_pago": _normalize_to_na(data.get("fecha_pago", default["fecha_pago"])),
                "cedula": _normalize_to_na(data.get("cedula", default["cedula"])),
                "monto": _normalize_to_na(data.get("monto", default["monto"])),
                "numero_referencia": _normalize_to_na(data.get("numero_referencia", default["numero_referencia"])),
            }
            return normalizar_campos_gemini_gmail(result)
    except json.JSONDecodeError:
        pass
    return default.copy()


def _empty_result(reason: str = "") -> Dict[str, str]:
    if reason:
        logger.debug("[PAGOS_GMAIL] Gemini sin datos: %s", reason)
    return {
        "fecha_pago": PAGOS_NA,
        "cedula": PAGOS_NA,
        "monto": PAGOS_NA,
        "monto_operacion": PAGOS_NA,
        "numero_referencia": PAGOS_NA,
        "email_cliente": PAGOS_NA,
        "banco": PAGOS_NA,
    }


def _parse_cobranza_json(text: str) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "fecha_deposito": COBRANZA_NA,
        "nombre_banco": COBRANZA_NA,
        "numero_deposito": COBRANZA_NA,
        "numero_documento": COBRANZA_NA,
        "cantidad": COBRANZA_NA,
        "humano": "",
        "confianza_media": 0.9,
    }
    try:
        json_str = _find_json_object(text)
        if not json_str:
            m = re.search(r"\{[^{}]*\}", text, re.DOTALL)
            json_str = m.group(0) if m else None
        if not json_str:
            return base
        data = json.loads(json_str)
        for k in ("fecha_deposito", "nombre_banco", "numero_deposito", "numero_documento", "cantidad"):
            v = data.get(k)
            if v is not None and str(v).strip():
                base[k] = str(v).strip()[:255] if k == "nombre_banco" else str(v).strip()[:100]
        if data.get("aceptable") is False:
            base["humano"] = "HUMANO"
        return aplicar_reglas_ocr_post_gemini(base, perfil="cobranza")
    except (json.JSONDecodeError, TypeError):
        return base


def _is_rate_limit_error(exc: Exception) -> bool:
    msg = (getattr(exc, "message", "") or str(exc)) if exc else ""
    return "429" in msg or "quota" in msg.lower() or "rate" in msg.lower()


def _is_server_error_503(exc: Exception) -> bool:
    """Detecta 503/UNAVAILABLE/timeouts de Gemini (alta demanda o peticion demasiado larga)."""
    msg = (getattr(exc, "message", "") or str(exc)) if exc else ""
    low = msg.lower()
    return (
        "503" in msg
        or "unavailable" in low
        or "high demand" in low
        or "timed out" in low
        or "timeout" in low
        or "deadline" in low
    )


def _extract_retry_seconds(exc: Exception) -> int:
    msg = (getattr(exc, "message", "") or str(exc)) if exc else ""
    m = re.search(r"retry\s+in\s+([\d.]+)\s*s", msg, re.IGNORECASE)
    if m:
        return max(1, int(float(m.group(1))))
    return GEMINI_RATE_LIMIT_RETRY_DELAY


# ── Cobros: comparar datos del formulario con la imagen del comprobante ─────

GEMINI_COMPARAR_PROMPT_PREFIX = ("""Eres un revisor de comprobantes de pago. Recibes:
1) Los datos que una persona ingresó manualmente en un formulario (cada campo listado abajo).
2) Una imagen o PDF del comprobante de pago (recibo bancario, transferencia, Pago Móvil, etc.).

REGLAS DEL VALIDADOR DE CÉDULA (aplicar siempre; alineado con el sistema):
- Tipos válidos: solo V, E, G o J (cédula venezolana). RIF puede verse como J o E + dígitos.
- Ejemplo en comprobante: DP:V-015989899 → cédula a usar: V15989899. (1) Ignorar el guión. (2) NUNCA tomar en cuenta ceros después de la letra (ej. V): quitar siempre los ceros a la izquierda del número.
- Formato normalizado: tipo (una letra) + entre 6 y 11 dígitos sin ceros a la izquierda. V-015989899 = V15989899; V-0025677920 = V25677920; 0025677920 con tipo V = V25677920.
- Al comparar: ignora guión, espacios y ceros a la izquierda del número. Solo cuenta que el tipo (V/E/G/J) sea el mismo y que el número (sin ceros después de la letra) sea el mismo.
- NO incluyas "Cédula" en comentario si la única diferencia es: ceros a la izquierda, guión o espacios. Solo marca Cédula cuando tipo o número (normalizado) sean realmente distintos.

NÚMERO DE OPERACIÓN (igual que Serial / Referencia en el comprobante):
- En el formulario el campo se llama "Número de operación". En el comprobante puede aparecer con OTRO nombre: "Serial", "Serial:", "Nº operación", "Número de operación", "Referencia", "Nº de referencia", "Código", "Número de transacción", etc. Todos son el mismo concepto: el número o código que identifica la transacción. Si en el recibo ves "Serial: 740087401612580", ese valor 740087401612580 ES el número de operación. Compáralo con lo que la persona ingresó en el formulario; si los dígitos coinciden (ignorando espacios o guiones), COINCIDE. No marques "Nº operación" como divergencia solo porque en el comprobante dice "Serial" en vez de "Número de operación".
- Al leer numero_operacion de la imagen aplica las mismas reglas anti-concatenación y anti-repetición que en el escáner Infopagos (un solo valor; en BNC cajero **Serial:** antes que Ref; Serial largo 7400… antes que código DCME en Mercantil).

EXCEPCIÓN BANCO = BINANCE (aplicar siempre y solo en este caso):
- Si la columna Banco (institucion_financiera) es BINANCE (o Binance), IGNORAR siempre el error de fecha. En el formato de imagen para Banco = BINANCE no hay fecha que comprobar; no incluyas "Fecha pago" en el comentario por diferencia de fecha cuando el banco sea BINANCE.

MEDIDA DE CONTROL USUARIO OPERACIONES (solo BINANCE / Binance Pay en la imagen):
- El correo del beneficiario **operaciones@rapicreditca.com** debe aparecer en la captura **visualmente ARRIBA** del bloque **ID de orden** / número de operación.
- Evalúa **control_usuario_operaciones** en el JSON de respuesta: **true** si se cumple; **false** si no aparece, está debajo del ID, es otro correo, o no puedes verificar la posición.
- Si **control_usuario_operaciones** = **false**: **coincide_exacto** = false, **requiere_revision_humana** = true y **comentario** = exactamente **Usuario operaciones** (sin otras columnas). El caso queda en cola de pagos reportados para revisión manual.
- Si **control_usuario_operaciones** = **true**, aplica el resto de reglas de comparación normalmente.

REGLA CRÍTICA — MONEDA USDT / USD (obligatoria; no negociable):
- En este sistema USDT y USD son LA MISMA moneda para validar el comprobante: dólares / stablecoin en USD / Tether / US$ / símbolo $ / texto "Dólares" en el recibo = equivalente a USD.
- Si el formulario indica USD y el comprobante muestra USDT (o al revés), o uno dice "USDT" y el otro "USD" o "$", NO hay divergencia de Moneda si el monto numérico coincide.
- NUNCA pongas "Moneda" en comentario ni marques coincide_exacto=false únicamente por diferencia de etiqueta USDT vs USD vs $ vs "Dólares". Eso NO es error: debe contar como COINCIDENCIA de moneda.
- coincide_exacto debe ser true si todos los demás campos verificables coinciden y el único "desacuerdo" sería USDT frente a USD (o sinónimos de dólares).

INSTRUCCIONES:

Paso 1 — Extraer de la imagen: Lee el comprobante y extrae con precisión estos datos (los que aparezcan):
- fecha_pago: fecha de la operación/transacción que aparece en el comprobante (día, mes y año). Puede estar en cualquier formato (dd/mm/yyyy, yyyy-mm-dd, texto, etc.). Este valor se comparará con la fecha que la persona ingresó en el formulario.
- institucion_financiera: nombre del banco o entidad (ej. Banesco, Mercantil, BNC, BDV, Pago Móvil). Si en el comprobante solo aparece la palabra Recibo/Recibos (ej. recibo, REcibo, recibos) sin nombre de banco, usa "Recibo" como institucion_financiera; es un valor válido en el criterio Bancos/banco. Para comparar Banco, Recibo y Recibos se consideran equivalentes.
- numero_operacion: es el número/código de la transacción. En el comprobante puede aparecer como "Serial", "Serial:", "Nº operación", "Referencia", "Número de referencia", "Código de operación", **№ de recibo** (formato Recibo/TORO MOTORCYCLES), etc. Extrae los dígitos (y letras si los hay) de ese campo; ese valor es el numero_operacion para comparar con el formulario.
- monto: cantidad pagada (número; puede estar en Bs, USD, USDT, etc.).
- moneda: BS o USD. Regla: USDT = Dólares = USD = $; si el comprobante muestra USDT, Dólares, $ o USD, devuelve moneda 'USD'.
- cedula_pagador: cédula de quien paga/deposita. En el comprobante puede aparecer como "DP:V-015989899", "Cédula Dep.:", "Nro. de Cédula", "DP:", "C.I.", etc. Reglas: ignorar guión; NUNCA tomar en cuenta ceros después de la letra (ej. V-015989899 → V15989899). Normaliza a tipo (V, E, G o J) + dígitos sin guión y sin ceros a la izquierda; si solo ves dígitos (ej. 015989899), antepón V. Resultado para comparar: tipo + número sin ceros a la izquierda (ej. V15989899).

Paso 2 — Comparar campo por campo: Para cada dato extraído de la imagen, compáralo con el valor que la persona ingresó en el formulario (listado abajo). Reglas:
- Fecha pago: La fecha del formulario debe coincidir con la fecha de la operación en la imagen. Si difiere, es divergencia (incluir "Fecha pago" en comentario). EXCEPCIÓN: si Banco = BINANCE (o Binance), NO comparar fecha ni incluir "Fecha pago" en comentario; en comprobantes BINANCE no hay fecha que comprobar. Ignorar solo el formato (ej. 10/03/2026 vs 2026-03-10 = misma fecha). Si la fecha en imagen es **borrosa** (CRITERIO MATEMÁTICO: L < 0,875 o ambigüedad calendario), **no** compares ni marques divergencia: deja fecha vacía en extracción y **requiere_revision_humana** = true con comentario que incluya "Fecha pago" solo si el formulario trae fecha y la imagen no permite verificarla.
- Institución: mismo banco o entidad (sinónimos o nombre abreviado = válido). Recibo/Recibos (y variaciones de mayúsculas/minúsculas) se consideran el mismo valor (coinciden entre sí).
- Número de operación: el formulario tiene "numero_operacion"; en el comprobante puede estar como "Serial", "Referencia", "Nº operación", etc. Es el mismo dato. Compara los dígitos/código; si coinciden (ignorar espacios o guiones intermedios), COINCIDE. No marques divergencia solo porque la etiqueta en el recibo diga "Serial" en vez de "Número de operación". Si el serial en imagen es **borroso** (CRITERIO MATEMÁTICO L < 0,875), no compares ni inventes: deja vacío en extracción y **requiere_revision_humana** = true si el formulario trae número y la imagen no permite verificarlo.
- Monto y moneda: mismo valor numérico. Para moneda: BS/Bs/bolívares = misma familia; USD/USDT/US$/Dólares/$/Tether = misma familia (USDT=USD siempre). No marques columna Moneda solo por USDT vs USD.
- Cédula: aplicar las REGLAS DEL VALIDADOR DE CÉDULA anteriores. Ejemplo: comprobante DP:V-015989899 → normalizado V15989899 (ignorar guión; nunca ceros después de la letra). Comparar tipo (V/E/G/J) y número sin ceros a la izquierda. Si en imagen ves V-015989899 o 015989899 y en formulario V15989899 → COINCIDE. Solo es divergencia si el tipo o el número (normalizado) son distintos. Verifica haber quitado guión y ceros a la izquierda antes de marcar Cédula en comentario.

Paso 3 — Decidir:
- coincide_exacto = true SOLO si TODOS los campos que se pueden verificar en la imagen coinciden con lo ingresado en el formulario (para cédula: mismo tipo y mismo número normalizado sin ceros a la izquierda). Si la cédula no aparece en el comprobante, no la uses para marcar false. Si Banco = BINANCE, no uses Fecha pago para marcar false (en BINANCE no hay fecha que comprobar). USDT vs USD nunca impide coincide_exacto=true si el monto numérico y el resto coinciden.
- coincide_exacto = false si CUALQUIER campo extraído de la imagen NO coincide con el formulario (comparando valores normalizados), o si no puedes leer con claridad algún dato necesario. No marques false por cédula si la única diferencia es guión, espacios o ceros a la izquierda en el número.
- comentario: si coincide_exacto = false, es OBLIGATORIO indicar SOLO los nombres de las columnas que no coinciden, separados por coma. Usa EXACTAMENTE estos nombres: Cédula, Banco, Fecha pago, Nº operación, Monto, Moneda. Sin explicaciones. Ejemplo: "Monto, Fecha pago". Si coincide_exacto = true, deja comentario vacío o "".

Responde ÚNICAMENTE con un JSON válido, sin markdown ni texto antes o después:
{"coincide_exacto": true o false, "requiere_revision_humana": true o false, "comentario": "solo nombres de columnas separados por coma: Cédula, Banco, Fecha pago, Nº operación, Monto, Moneda — o exactamente Usuario operaciones si falla el control Binance", "control_usuario_operaciones": true o false si Banco=BINANCE, si no null, "extraccion": {"fecha_pago": "valor leído o vacío si borroso", "institucion_financiera": "...", "numero_operacion": "...", "monto": "...", "moneda": "BS o USD", "cedula_pagador": "tipo+número normalizado o vacío"}}
"""
    + "\n\n"
    + GEMINI_REGLAS_RECIBO_MANUSCRITO
    + "\n\n"
    + GEMINI_REGLAS_NUMERO_OPERACION_OCR
    + "\n\n"
    + GEMINI_REGLAS_MONTO_FECHA_OCR
    + "\n\n"
    + REGLA_DUPLICADO_NUMERO_OPERACION_PROMPT
)


def _comentario_solo_columna_moneda(comentario: str) -> bool:
    """True si el comentario de divergencia es únicamente la columna Moneda (p. ej. 'Moneda', 'Moneda, Moneda')."""
    if not comentario or not str(comentario).strip():
        return False
    tokens = []
    for t in str(comentario).split(","):
        s = t.strip().lower().rstrip(".;:")
        if s:
            tokens.append(s)
    return bool(tokens) and all(t == "moneda" for t in tokens)


def _is_recibo_alias(value: Any) -> bool:
    """True cuando el texto representa Recibo/Recibos (ignorando mayúsculas y espacios)."""
    if value is None:
        return False
    normalized = str(value).strip().lower()
    return normalized in {"recibo", "recibos"}


def compare_form_with_image(
    form_data: Dict[str, Any],
    image_bytes: bytes,
    filename: str = "comprobante.jpg",
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Compara los datos ingresados en el formulario con lo que muestra la imagen del comprobante.
    Usa el mismo cliente Gemini del sistema (_gemini_client + GEMINI_API_KEY y GEMINI_MODEL).
    Retorna: {"coincide_exacto": bool, "requiere_revision_humana": bool, "comentario": str}
    Si coincide_exacto es True → se puede aprobar automáticamente. Si no → en_revision humana.
    
    Implementa caché en memoria (24h TTL) para evitar re-procesar comprobantes duplicados.
    """
    from app.services.pagos_gmail.gemini_cache import cache_get, cache_set
    
    key = api_key or getattr(settings, "GEMINI_API_KEY", None)
    default_result = {
        "coincide_exacto": False,
        "requiere_revision_humana": True,
        "comentario": "No se pudo verificar (Gemini no configurado o error).",
    }
    if not key or not str(key).strip():
        logger.warning("[COBROS] GEMINI_API_KEY no configurado para comparar formulario vs imagen.")
        return default_result
    
    form_compare = dict(form_data)
    ocr_form = aplicar_reglas_ocr_post_gemini(
        {
            "fecha_pago": form_data.get("fecha_pago"),
            "numero_referencia": form_data.get("numero_operacion"),
            "banco": form_data.get("institucion_financiera"),
            "notas": form_data.get("notas") or "",
        },
        perfil="gmail",
    )
    if ocr_form.get("fecha_pago"):
        form_compare["fecha_pago"] = ocr_form["fecha_pago"]
    nr_ocr = ocr_form.get("numero_referencia")
    if nr_ocr and str(nr_ocr).strip().upper() != PAGOS_NA:
        form_compare["numero_operacion"] = nr_ocr
    elif ocr_form.get("_ocr_serial_borroso"):
        form_compare["numero_operacion"] = ""

    cached_result = cache_get(image_bytes, form_compare)
    if cached_result:
        logger.info("[COBROS] Gemini: resultado desde caché (SHA256 imagen + form_data)")
        return cached_result
    # Cédula: formato estándar sin guión (tipo + dígitos); normalizar número sin ceros a la izquierda para comparar
    tipo_c = (form_compare.get("tipo_cedula") or "").strip().upper()
    num_c = (form_compare.get("numero_cedula") or "").strip()
    num_sin_ceros = num_c.lstrip("0") or "0"  # 0025677920 -> 25677920; 0 -> 0
    cedula_estandar = f"{tipo_c}{num_c}" if (tipo_c and num_c) else (form_compare.get("tipo_cedula") or "") + (form_compare.get("numero_cedula") or "")
    _fm = (form_compare.get("moneda") or "BS").strip().upper()
    _fm_label = "USD" if _fm in ("USD", "USDT") else _fm
    text_data = (
        "Valores ingresados manualmente en el formulario (compara cada uno con lo que leas en la imagen):\n"
        f"- fecha_pago: {form_compare.get('fecha_pago')}\n"
        f"- institucion_financiera: {form_compare.get('institucion_financiera')}\n"
        f"- numero_operacion: {form_compare.get('numero_operacion')}\n"
        f"- monto: {form_compare.get('monto')} {_fm_label}"
        + (" (USDT equivale a USD; si el comprobante dice USDT y aquí USD, es la misma moneda)\n" if _fm_label == "USD" else "\n")
        + f"- cedula (tipo + número): {cedula_estandar}. Ejemplo en comprobante: DP:V-015989899 → V15989899 (ignorar guión; nunca contar ceros después de la letra). Número normalizado para comparar: {tipo_c or 'V'}{num_sin_ceros}. Si tipo y ese número coinciden, NO incluyas Cédula en comentario.\n"
    )
    prompt = GEMINI_COMPARAR_PROMPT_PREFIX + "\n\n" + text_data
    model_name = getattr(settings, "GEMINI_MODEL", "gemini-2.5-flash")
    mime = get_mime_type(filename)
    try:
        from google import genai
        from google.genai import types
        client = _gemini_client(key)
        image_part = _build_image_part_escaner_infopagos(image_bytes, filename, mime)
        last_error = None
        # 429 y 503 pueden tener distinto max de reintentos: el bucle debe permitir el mayor.
        _max_gemini_attempts = max(GEMINI_RATE_LIMIT_MAX_RETRIES, GEMINI_SERVER_ERROR_MAX_RETRIES) + 1
        for attempt in range(_max_gemini_attempts):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[prompt, image_part],
                    config=types.GenerateContentConfig(temperature=0.0),
                )
                text = (response.text or "").strip()
                json_str = _find_json_object(text)
                if not json_str:
                    m = re.search(r"\{[^{}]*\}", text, re.DOTALL)
                    json_str = m.group(0) if m else None
                if json_str:
                    data = json.loads(json_str)
                    comentario = str(data.get("comentario", ""))[:500]
                    coincide = bool(data.get("coincide_exacto"))
                    # Filtro: si Gemini reporta divergencia solo por guión/formato en cédula, ignorar (falsa alarma)
                    if not coincide and comentario:
                        lower = comentario.lower()
                        solo_cedula_formato = (
                            ("cédula" in lower or "cedula" in lower)
                            and ("v-" in lower or "guión" in lower or "guion" in lower or "prefijo" in lower or "ceros" in lower or "formato" in lower)
                            and not any(k in lower for k in ("monto", "fecha", "operación", "operacion", "banco", "institución", "numero", "moneda"))
                        )
                        if solo_cedula_formato:
                            coincide = True
                            comentario = ""
                            logger.info("[COBROS] Gemini: divergencia solo por formato cédula; ignorada.")
                    # USDT = USD: si solo lista "Moneda" y el pago es en dólares, no rechazar
                    if not coincide and comentario:
                        form_mon = (form_compare.get("moneda") or "BS").strip().upper()
                        form_mon_norm = "USD" if form_mon in ("USD", "USDT") else form_mon
                        if form_mon_norm == "USD" and _comentario_solo_columna_moneda(comentario):
                            coincide = True
                            comentario = ""
                            logger.info("[COBROS] Gemini: divergencia solo Moneda (USDT=USD); ignorada.")
                    # Banco Recibo/Recibos: tratar como equivalentes para evitar falsos negativos.
                    if not coincide and comentario:
                        lower_comment = comentario.lower()
                        solo_banco = (
                            "banco" in lower_comment
                            and not any(
                                k in lower_comment
                                for k in ("cédula", "cedula", "fecha", "operación", "operacion", "monto", "moneda")
                            )
                        )
                        if solo_banco and _is_recibo_alias(
                            form_compare.get("institucion_financiera")
                        ):
                            coincide = True
                            comentario = ""
                            logger.info("[COBROS] Gemini: divergencia solo Banco con Recibo/Recibos; ignorada.")
                    inst_compare = (
                        (form_compare.get("institucion_financiera") or "").strip().lower()
                    )
                    control_uo_bool: Optional[bool] = None
                    if "binance" in inst_compare:
                        control_uo_bool = _binance_control_usuario_operaciones_desde_json(
                            data.get("control_usuario_operaciones")
                        )
                        if not control_uo_bool:
                            coincide = False
                            from app.services.pagos_gmail.plantilla_abcd_proceso_negocio import (
                                PAGOS_GMAIL_OBS_USUARIO_OPERACIONES_DETALLE,
                            )

                            comentario = PAGOS_GMAIL_OBS_USUARIO_OPERACIONES_DETALLE
                            logger.info(
                                "[COBROS] Binance: control_usuario_operaciones=false "
                                "(operaciones@ no arriba del ID de orden)"
                            )
                    if ocr_borroso_indicado_en_texto(comentario):
                        coincide = False
                        comentario = comentario or "Fecha pago, Nº operación"
                        logger.info(
                            "[COBROS] Comparación: OCR borroso en comentario → revisión manual"
                        )
                    extraccion_raw = data.get("extraccion")
                    extraccion: Optional[Dict[str, Any]] = (
                        extraccion_raw if isinstance(extraccion_raw, dict) else None
                    )
                    if not coincide:
                        from app.services.cobros.comprobante_coincidencia_rescate import (
                            evaluar_rescate_coincidencia_determinista,
                        )

                        rescate, motivo_rescate = evaluar_rescate_coincidencia_determinista(
                            form_compare,
                            coincide=coincide,
                            comentario=comentario,
                            extraccion=extraccion,
                            control_usuario_operaciones=control_uo_bool,
                        )
                        if rescate:
                            coincide = True
                            comentario = ""
                            logger.info(
                                "[COBROS] coincide_exacto elevado por rescate determinístico (%s)",
                                motivo_rescate,
                            )
                        elif "binance" in inst_compare:
                            from app.services.pagos_gmail.plantilla_abcd_proceso_negocio import (
                                construir_comentario_discrepancia_binance,
                            )

                            comentario = construir_comentario_discrepancia_binance(
                                form_compare,
                                comentario=comentario,
                                extraccion=extraccion,
                                control_usuario_operaciones=control_uo_bool,
                            ) or comentario
                    result = {
                        "coincide_exacto": coincide,
                        "requiere_revision_humana": not coincide,
                        "comentario": comentario,
                    }
                    cache_set(image_bytes, form_compare, result)
                    return result
                result = {
                    "coincide_exacto": coincide,
                    "requiere_revision_humana": not coincide,
                    "comentario": comentario,
                }
                cache_set(image_bytes, form_compare, result)
                return result
            except Exception as e:
                last_error = e
                # Reintentos para 429 (rate limit)
                if _is_rate_limit_error(e) and attempt < GEMINI_RATE_LIMIT_MAX_RETRIES:
                    delay = _extract_retry_seconds(e)
                    logger.warning("[COBROS] Gemini 429 en comparar, reintento %d/%d en %ds", attempt + 1, GEMINI_RATE_LIMIT_MAX_RETRIES, delay)
                    time.sleep(delay)
                # Reintentos para 503 (server unavailable / high demand)
                elif _is_server_error_503(e) and attempt < GEMINI_SERVER_ERROR_MAX_RETRIES:
                    delay = GEMINI_SERVER_ERROR_RETRY_DELAY + (attempt * 5)  # Backoff: 15s, 20s, 25s, 30s
                    logger.warning("[COBROS] Gemini 503 (high demand) en comparar, reintento %d/%d en %ds", attempt + 1, GEMINI_SERVER_ERROR_MAX_RETRIES, delay)
                    time.sleep(delay)
                else:
                    raise
        return default_result
    except Exception as e:
        if _is_server_error_503(e) or _is_rate_limit_error(e):
            logger.warning("[COBROS] Gemini compare_form_with_image (transitorio): %s", str(e)[:800])
        else:
            logger.exception("Gemini compare_form_with_image: %s", e)
        default_result["comentario"] = str(e)[:500]
        return default_result


# ── Cobros / Infopagos: escáner (solo imagen → sugerencia de campos del formulario) ──

GEMINI_ESCANER_INFOPAGOS_PROMPT = (
"""Eres un asistente de lectura de comprobantes de pago (Venezuela: bancos, Pago Móvil, Zelle, Binance Pay, recibos de ventanilla, etc.).

CONTEXTO (cédula del DEUDOR en el sistema — el cliente al que se le registra el pago; NO la confundas con la del depositante en el papel):
  "{cedula_deudor}"

REFERENCIA DE CALENDARIO (solo coherencia; **prohibido** inventar o copiar una fecha del sistema a `fecha_pago`):
  - Año de referencia en Venezuela (America/Caracas): **{anio_hoy}**.
  - Úsala **solo** para descartar lecturas con año absurdo o fechas claramente futuras. **Prohibido** inventar día/mes/año. Si la fecha impresa no es legible con certeza, `fecha_pago` = "".

TAREA: Lee la imagen o PDF adjunto y extrae SOLO lo que aparezca con claridad en el comprobante para rellenar un formulario de "Infopagos" con estos campos:
  - fecha_pago: fecha de la operación en el comprobante. Devuélvela como cadena en formato **YYYY-MM-DD** si puedes inferir año/mes/día; si solo hay día/mes sin año razonable, deja fecha_pago vacía "". **Mercantil** (tira 0105 / DEPÓSITO DIVISAS): la fecha está en el **recuadro superior** (1ª fila), en el **2º bloque YYYYMMDD** del código con **DCME** (ej. `9264-20260618-115409-DCME-5574-A` → **2026-06-18**). **No** infieras la fecha desde el Serial `740087…` (ese es solo `numero_operacion`).
  - institucion_financiera: nombre corto del **banco emisor** del comprobante (no el beneficiario). **Obligatorio** si reconoces una plantilla conocida (ver bloque PLANTILLAS). Valores preferidos: **Mercantil**, **BNC**, **Banco de Venezuela**, **BINANCE**, **Recibo** (recibo manuscrito TORO MOTORCYCLES / ventanilla). Máximo 100 caracteres. No dejes vacío si el diseño del comprobante coincide con Mercantil (0105), BNC (0191/cajero BNC), BDV (0102), Binance Pay, **Recibo** (título RECIBO + C.I./RIF + Por:), etc. **PROHIBIDO** poner **RAPI-CREDIT** / **RAPICREDIT** / **Rapicredit** / **RAPI CREDIT** (ni OCR BAPI-/RAPH-) como `institucion_financiera`: eso es el **beneficiario/titular destino**, no el banco.
  - numero_operacion: número o código que identifica la transacción (Serial, Ref, Nº operación, referencia, código, ID de orden en Binance, **número de recibo** en formato Recibo, etc.). Sin etiquetas largas: solo el valor. Máximo 100 caracteres. **Recibo manuscrito (TORO MOTORCYCLES)**: copie el **№ / Nº** junto a RECIBO (ej. 00972, conservando ceros). **Un solo valor**: no concatenes Ref y Serial (BNC). **BNC cajero** (papel, Depósito US$): copia **solo** el valor de **Serial:** (ej. 105137674); **nunca** Ref: (ej. 105137683) ni RIF. **App BNC** (Bs., sin línea Serial): usa Referencia/Ref. No repitas el mismo número dos veces (ej. 113907169113907169). Conserva ceros a la izquierda tal como en el papel. **Mercantil** (DEPÓSITO DIVISAS / tira 0105): copia **solo** el **Serial:** largo que empieza por **740087** (**exactamente 15 dígitos** contiguos, ej. 740087408543435). Si la foto muestra la tira en vertical, rote mentalmente y lea el Serial en línea; no devuelvas 13-14 dígitos. **Nunca** uses el código guionado DCME del validador (ej. 9276-20260424-140259-DCME-7819-A) como numero_operacion. **BINANCE Pay**: copia el **Id. de orden / Order ID completo** (típicamente **15-19 dígitos**, a menudo **18**); no trunques ni uses solo el inicio (prohibido devolver 436166756 si en pantalla es 436166756159873024). El prefijo del Id. de orden cambia con el tiempo: acepta IDs que empiecen por **474** (ej. 474000759946477568) o por cualquier otro dígito, y no los trates como serial Mercantil aunque contengan 7400.
  - monto: importe **exacto** del pago principal (Total, Monto Bs., Monto USD, Efectivo). En JSON usa **solo número decimal con punto** (sin separadores de miles): impreso `1.500,00` → `1500.00`; `150,50` → `150.50`; `US$ 20,00` → `20.00`; tira Mercantil `***********96,00 USD` → `96.00` (**nunca** `969`, `965`, `980`). **BINANCE Pay**: copia el monto grande tal cual (ej. `580 USDT` → `580`, no `58`). No redondees ni cambies cifras. Si no es legible, `null`.
  - moneda: exactamente **BS** o **USD** (USDT, $ en contexto divisa fuerte, "Dólares", Binance Pay en USDT → USD).
  - cedula_pagador_en_comprobante: secuencia numérica del **depositante/pagador** (no la del deudor del contexto). Si en el comprobante aparece claramente la línea/casilla del depositante, devuélvela **solo con dígitos** (sin letra V/E/J/G ni puntos de miles). Mercantil (formato **A**): **DP:V-/E-/J-**, **Cédula Dep.**, **Nro. de Cédula del Depositante**. BNC (formato **B**): **DP:V-/E-/J-** en recibo cajero. **Recibo manuscrito (formato G / TORO MOTORCYCLES)**: línea **C.I. / RIF:** (ej. V- 18.231.931 → **18231931**). No inventes dígitos; si la línea no es legible o hay duda, "".
  - notas: una frase corta opcional sobre calidad de lectura o ambigüedades (máx 300 caracteres); puede ser "". Si Binance Pay y falla el control de **operaciones@rapicreditca.com** arriba del ID de orden, incluye **Usuario operaciones**.
  - control_usuario_operaciones: solo si **institucion_financiera** es BINANCE — **true** si **operaciones@rapicreditca.com** aparece **arriba** del **ID de orden** en la imagen; **false** en caso contrario. Para otros bancos, omite la clave o null.

REGLAS:
  - No inventes datos: si un campo no está legible, usa "" o null según el tipo.
  - No copies el correo ni datos que no estén en el comprobante.
  - FECHA OBLIGATORIA DESDE IMAGEN/PDF: `fecha_pago` debe ser la fecha **impresa** en el comprobante (Fechar, Fecha/Hora, sello de operación, bloque DCME Mercantil). Devuélvela en **YYYY-MM-DD** copiando día, mes y **año de 4 cifras** tal como aparecen. **Prohibido** inventar la fecha o usar la del sistema/prompt si no está en el papel.
  - Prohibido usar fecha del correo, asunto, metadata del archivo, nombre del archivo o contexto externo para `fecha_pago`.
  - Si hay dos fechas en el comprobante (ej. sello y fecha transacción), prioriza la fecha del bloque principal de la operación/transferencia.
  - FORMATO VENEZOLANO / AMBIGÜEDAD: en boletos y apps locales casi siempre verás **día/mes/año** (o día-mes-año). Si ves **6 dígitos seguidos sin separadores** (ej. 191226), no asumas YYMMDD si con ello la operación quedaría **años incoherentes** respecto a otras fechas visibles del mismo boleto (sello, vigencia, año impreso, texto “202x”) o **claramente en el futuro** respecto al calendario actual de Venezuela (año de referencia {anio_hoy}). En ese caso prefiere la lectura **DDMMYY** (día/mes/año de dos dígitos) cuando encaje con el resto del comprobante; si sigue habiendo duda razonable, devuelve `fecha_pago` "" y explica en `notas`.
  - La fecha de operación inferida **no puede ser futura** respecto al calendario actual de Venezuela; si una lectura lleva a futuro, corrige interpretación o deja "".
  - Si la fecha no es legible con suficiente certeza (aplica CRITERIO MATEMÁTICO: L < 0,875 o ambigüedad calendario), deja `fecha_pago` como "" y explícitalo en `notas` (ej. "fecha borrosa, revisión manual").
  - Si el serial/ref no es legible con suficiente certeza (mismo CRITERIO MATEMÁTICO con n = cantidad de dígitos del serial: L < 0,875), deja `numero_operacion` como "" y explícitalo en `notas` (ej. "serial borroso, revisión manual").
  - Si el monto no es legible con suficiente certeza (CRITERIO MATEMÁTICO del bloque MONTO BORROSO; ej. duda 600 vs 60), deja `monto` como `null` y explícitalo en `notas` (ej. "monto borroso, revisión manual").
  - ORIENTACIÓN: recibos, tiras Mercantil y capturas pueden llegar en **cualquier giro** (0°/90°/180°/270°). Rote mentalmente la imagen antes de leer monto, fecha y serial; no trunques dígitos por leer el texto en vertical. **Mercantil DEPÓSITO DIVISAS (A1) — orientación ideal**: foto horizontal con palabra/logo **Mercantil** arriba a la **izquierda**, tira térmica a la **izquierda** y formulario ancho. **BNC cajero (B) — orientación ideal**: foto horizontal con logo **BNC** (sol + letras) arriba a la **izquierda**, cuenta **0191**/RAPI a la izquierda, **Serial:** y fecha a la derecha, monto con asteriscos legible. **Banco de Venezuela / BNV (D2 hoja ancha) — orientación ideal**: foto horizontal con logo **Banco de Venezuela** arriba a la **izquierda**, franja roja **DEPOSITOS/PAGOS/TARJETAS** a la izquierda, **COMPROBANTE DE TRANSACCION** / **DEPOSITO EN CUENTA / PAGO**, cuenta **0102** y titular **RAPI CREDIT**; monto desde **TOTAL EFECTIVO**/**TOTAL DEPOSITO** impreso (no manuscrito). Si la imagen llegó girada, rote hasta esa disposición antes de copiar campos.
  - Responde ÚNICAMENTE con un objeto JSON válido, sin markdown ni texto extra, con exactamente estas claves:
  fecha_pago, institucion_financiera, numero_operacion, monto, moneda, cedula_pagador_en_comprobante, notas, control_usuario_operaciones
  - SALIDA OBLIGATORIA: solo el objeto JSON; ningún párrafo ni razonamiento antes ni después. Sin fences markdown ni texto extra.
"""
    + "\n\n"
    + GEMINI_REGLAS_MONTO_FECHA_OCR
    + "\n\n"
    + GEMINI_REGLAS_NUMERO_OPERACION_OCR
    + "\n\n"
    + GEMINI_REGLAS_RECIBO_MANUSCRITO
    + "\n\n"
    + REGLA_DUPLICADO_NUMERO_OPERACION_PROMPT
)

# Siempre se añade al escáner: clasificación visual → institucion_financiera (sin elegir banco a mano).
GEMINI_ESCANER_PLANTILLAS_AUTO_BLOQUE = """
PLANTILLAS CONOCIDAS (misma lógica que clasificación Gmail A/B/C/D/G; **obligatorio** rellenar `institucion_financiera`):
  - **Mercantil** → formato **A**: DEPÓSITO DIVISAS, RECAUDACIÓN, cuenta **0105**, RAPI-CREDIT, logo/texto Mercantil, tira validador Mercantil (monto/fecha: ver REGLAS MONTO Y FECHA OCR del prompt).
  - **BNC** → formato **B**: recibo cajero **BNC**, cuenta **0191**, línea RAPI, logo **BNC** arriba-izquierda (ideal), bloque Depósito US$.
  - **Banco de Venezuela** / **BNV** → formato **D**: hoja horizontal **COMPROBANTE DE TRANSACCION**, cuenta **0102**, titular **RAPI CREDIT**, **SECUENCIAL NRO**, Total Efectivo/Depósito, logo BDV arriba-izquierda (ideal).
  - **BINANCE** → formato **C**: Binance Pay, USDT, **Id. de orden completo** (15-19 dígitos; puede empezar por 474 u otros dígitos; no truncar). **Control obligatorio:** **operaciones@rapicreditca.com** debe verse **arriba** del bloque **ID de orden**; si no cumple, indica en `notas` **Usuario operaciones** y `control_usuario_operaciones`: false.
  - **Recibo** → formato **G**: recibo manuscrito **TORO MOTORCYCLES** / **INVERSIONES GUIGUE 2 RUEDAS**; título **RECIBO**; **№** en rojo (00972); fecha cajas Dia/Mes/Año; **C.I. / RIF**; monto caja **Por:** (200 $); concepto Cuota Rapi-Credit.
  - Otros bancos (Banesco, Bancamiga, Tesoro, Pago Móvil): nombre corto tal como aparece en el comprobante.
REGLA: Si clasificas la imagen en A/B/C/D/G o reconoces Mercantil/BNC/BDV/Binance/**Recibo** por diseño, **`institucion_financiera` no puede quedar vacía**. En `notas` puedes indicar la plantilla (ej. "plantilla G Recibo") si ayuda.
REGLA BENEFICIARIO: **RAPI-CREDIT / RAPICREDIT / Rapicredit** (y OCR BAPI-/RAPH-) es el **destinatario**, nunca el valor de `institucion_financiera`.
"""


_INSTITUCION_ESCANER_CANONICAL: List[Tuple[str, str]] = [
    ("binance", "BINANCE"),
    ("bnc", "BNC"),
    ("banco de venezuela", "Banco de Venezuela"),
    ("bdv", "Banco de Venezuela"),
    ("mercantil", "Mercantil"),
    ("recibo", "Recibo"),
    ("recibos", "Recibo"),
]

# Beneficiario/titular destino (RapiCredit), no banco emisor. OCR: BAPI-, RAPH-, RAPICREDI.
_RE_BENEFICIARIO_RAPICREDIT_SOLO = re.compile(
    r"^(?:bapi|raph|rapi)[\s\-_.]*credi(?:t)?(?:[\s\-_,.]*c\.?\s*a\.?)?$"
    r"|^rapicredit(?:[\s\-_,.]*c\.?\s*a\.?)?$"
    r"|^soft[\s\-_.]*credit(?:[\s\-_,.]*c\.?\s*a\.?)?$",
    re.IGNORECASE,
)


def _es_beneficiario_rapicredit_como_banco(nombre: Optional[str]) -> bool:
    """True si el texto es solo la razón social RapiCredit (no un banco)."""
    t = (nombre or "").strip()
    if not t:
        return False
    compact = re.sub(r"[\s\-_,.]+", "", t.lower())
    if compact in {
        "rapicredit",
        "rapicreditca",
        "rapcredit",
        "rapicredi",
        "bapicredit",
        "raphcredit",
        "softcredit",
    }:
        return True
    if "mercantil" in compact or "binance" in compact or "bnc" in compact:
        return False
    if "banco" in compact or "recibo" in compact:
        return False
    return bool(_RE_BENEFICIARIO_RAPICREDIT_SOLO.match(t.strip()))


def _canonical_institucion_escaner(nombre: Optional[str]) -> str:
    """Alinea texto Gemini/plantilla con valores del formulario Infopagos."""
    t = (nombre or "").strip()
    if not t:
        return ""
    if _es_beneficiario_rapicredit_como_banco(t):
        return ""
    low = t.lower()
    for needle, canon in _INSTITUCION_ESCANER_CANONICAL:
        if needle in low:
            return canon
    return t[:100]


def _inferir_institucion_heuristica_escaner(texto: str) -> str:
    """
    Respaldo si Gemini dejó institucion_financiera vacía: inferir desde notas/texto
    usando los mismos marcadores visuales que las plantillas Gmail (A/B/C/D).
    """
    raw = (texto or "").strip()
    if not raw:
        return ""
    # Plantilla A / Mercantil: Serial largo 740087… (típ. 15 dígitos).
    if extraer_serial_mercantil_7400(raw):
        return "Mercantil"
    low = raw.lower()
    if "plantilla a" in low or "formato a" in low:
        return "Mercantil"
    if "plantilla b" in low or "formato b" in low:
        return "BNC"
    if "plantilla c" in low or "formato c" in low or "binance pay" in low:
        return "BINANCE"
    if "plantilla d" in low or "formato d" in low:
        return "Banco de Venezuela"
    if "banco de venezuela" in low or re.search(r"\b0102\b", low) or re.search(r"\bbdv\b", low):
        return "Banco de Venezuela"
    # No usar "rapi-credit" solo: es beneficiario en casi todos los comprobantes.
    if (
        "mercantil" in low
        or "0105" in low
        or "deposito divisas" in low
        or "depósito divisas" in low
        or "recaudaci" in low
    ):
        return "Mercantil"
    if re.search(r"\b0191\b", low) or (
        "bnc" in low and "venezuela" not in low
    ):
        return "BNC"
    if "plantilla g" in low or "formato g" in low or "toro motorcycles" in low:
        return "Recibo"
    if "binance" in low or "usdt" in low:
        return "BINANCE"
    if "recibo" in low or "ventanilla" in low or "guigue 2 ruedas" in low:
        return "Recibo"
    from_num = _inferir_institucion_desde_numero_operacion(raw)
    if from_num:
        return from_num
    return ""


def _inferir_institucion_desde_numero_operacion(numero_operacion: Optional[str]) -> str:
    """
    Infere banco emisor solo desde el número/serial del comprobante.
    Usado cuando OCR/Gemini devolvió RAPICREDIT (beneficiario) u otro vacío.
    """
    raw = (numero_operacion or "").strip()
    if not raw:
        return ""
    if extraer_serial_mercantil_7400(raw):
        return "Mercantil"
    digits = re.sub(r"\D", "", raw)
    # Serial Mercantil típico 7400… (15 dígitos), incl. variantes 740067…
    if re.fullmatch(r"7400\d{11}", digits):
        return "Mercantil"
    # Binance Pay: Id. de orden 17–19 dígitos (a menudo 18).
    if 17 <= len(digits) <= 19 and not digits.startswith("7400"):
        return "BINANCE"
    # Recibo manuscrito TORO: Nº corto con ceros (00972, 00939…).
    if re.fullmatch(r"0\d{3,5}", digits):
        return "Recibo"
    return ""


def _resolver_institucion_escaner(
    institucion_gemini: Optional[str],
    institucion_plantilla: Optional[str] = None,
    notas: Optional[str] = None,
    numero_operacion: Optional[str] = None,
) -> str:
    """
    1) Texto explícito de Gemini (normalizado; rechaza RAPICREDIT beneficiario).
    2) Heurística sobre notas / número (plantilla A/B, 0105, 0191, etc.).
    3) Inferencia solo por número de operación (Mercantil/Binance/Recibo).
    4) institucion_plantilla del operador (re-escaneo manual).
    Nunca deja RAPICREDIT como valor; recupera banco real cuando hay anclas.
    """
    raw_gem = (institucion_gemini or "").strip()
    if raw_gem and _es_beneficiario_rapicredit_como_banco(raw_gem):
        logger.info(
            "[ESCANER] institucion_financiera rechazada (beneficiario RapiCredit, no banco): %s",
            raw_gem[:80],
        )
    inst = _canonical_institucion_escaner(institucion_gemini)
    if inst:
        return inst
    ctx_heur = f"{notas or ''} {numero_operacion or ''}"
    inst = _inferir_institucion_heuristica_escaner(ctx_heur)
    if inst:
        logger.info("[ESCANER] institucion_financiera inferida por plantilla/heuristica: %s", inst)
        return inst
    inst = _inferir_institucion_desde_numero_operacion(numero_operacion)
    if inst:
        logger.info(
            "[ESCANER] institucion_financiera inferida por numero_operacion: %s (op=%s)",
            inst,
            (numero_operacion or "")[:40],
        )
        return inst
    plant = _canonical_institucion_escaner(institucion_plantilla)
    if plant:
        return plant
    return ""


def _extra_prompt_plantilla_escaner(institucion_plantilla: str) -> str:
    """
    Texto breve a añadir al prompt cuando el usuario ya eligió banco/emisor en el formulario
    (re-escaneo lote Infopagos). No sustituye la imagen: solo orienta patrones típicos.
    """
    t = (institucion_plantilla or "").strip()
    if not t:
        return ""
    low = t.lower()
    chunks: List[str] = []
    if "mercantil" in low:
        chunks.append(
            "MERCANTIL (mismos patrones que clasificación **A** en el pipeline Gmail): "
            "DEPÓSITO DIVISAS / RECAUDACIÓN / tira 0105 RAPI; orientación ideal: foto horizontal con "
            "palabra/logo **Mercantil** arriba a la **izquierda** y tira del validador a la izquierda. "
            "Para `numero_operacion` use exclusivamente la línea **Serial:** con ristra larga **740087…** "
            "(**15 dígitos** exactos). Si la foto llegó girada, rote mentalmente hasta Mercantil "
            "arriba-izquierda y lea el Serial en línea horizontal; "
            "no mezcle cifras de monto/cuenta/DCME ni devuelva 13-14 dígitos truncados. "
            "Ignore el código guionado DCME del validador (ej. …-DCME-…-A) para `numero_operacion`, "
            "pero use su **2º bloque YYYYMMDD** (recuadro superior, 1ª fila) para `fecha_pago` "
            "cuando no haya otra fecha clara. Para "
            "`cedula_pagador_en_comprobante` use solo dígitos en DP:V-/E-/J-, Cédula Dep., "
            "Nro. de Cédula del Depositante (sin inventar). Monto desde la tira con asteriscos."
        )
    if "bnc" in low and "venezuela" not in low:
        chunks.append(
            "BNC (mismos patrones que clasificación **B** en el pipeline Gmail): "
            "recibo cajero BNC; orientación ideal: foto horizontal con logo **BNC** (sol + letras) "
            "arriba a la **izquierda**, bloque Agencia/Cuenta **0191**/RAPI a la izquierda, "
            "**Serial:** y fecha a la derecha. Para `numero_operacion` use **exclusivamente Serial:** "
            "(todos los dígitos; ej. 105137674, 150327942), nunca Ref: ni RIF. "
            "Si la foto llegó girada, rote mentalmente hasta BNC arriba-izquierda. "
            "Línea DP:V-/E-/J- + dígitos del depositante en `cedula_pagador_en_comprobante`."
        )
    if "banco de venezuela" in low or re.search(r"\bbdv\b", low) or re.search(r"\bbnv\b", low):
        chunks.append(
            "BANCO DE VENEZUELA / BNV / BDV (formato **D**, hoja ancha D2): orientación ideal — "
            "foto horizontal con logo **Banco de Venezuela** arriba a la **izquierda**, franja "
            "**DEPOSITOS/PAGOS/TARJETAS** en margen izquierdo, título **COMPROBANTE DE TRANSACCION** / "
            "**DEPOSITO EN CUENTA / PAGO**, bloque **DATOS DE LA CUENTA** con cuenta **0102-...** y "
            "titular **RAPI CREDIT**, moneda **USD**. Para `numero_operacion` use **SECUENCIAL NRO** "
            "(todos los dígitos visibles). Para `fecha_pago` use **FECHA** impresa (ej. 23-06-2023). "
            "Para `monto` use **TOTAL EFECTIVO** / **TOTAL DEPOSITO** / **MONTO TOTAL** impreso "
            "(ej. 160,00 USD), no cifra manuscrita central. **No** confundir con BNC (**0191**)."
        )
    if "banesco" in low:
        chunks.append(
            "BANESCO: suelen mostrar nro. confirmación o referencia y fecha de operación en el detalle."
        )
    if "binance" in low:
        chunks.append(
            "BINANCE / USDT: use ID de orden completo (puede empezar por 474 u otros dígitos) y monto en USD/USDT. "
            "Control: **operaciones@rapicreditca.com** debe verse **arriba** del **ID de orden**; "
            "si no, `control_usuario_operaciones`=false y en `notas` **Usuario operaciones**."
        )
    if "recibo" in low:
        chunks.append(
            "RECIBO MANUSCRITO (formato **G** / TORO MOTORCYCLES): `institucion_financiera` = **Recibo**; "
            "`numero_operacion` = **№ / Nº** junto a RECIBO (ej. 00972, conservar ceros); "
            "`fecha_pago` = cajas **Día/Mes/Año** esquina superior derecha; "
            "`cedula_pagador_en_comprobante` = dígitos de **C.I. / RIF:** (ej. 18231931); "
            "`monto` = caja **Por:** (ej. 200 $ → 200, moneda USD si Divisas marcada)."
        )
    if not chunks:
        chunks.append(
            f"El operador indicó emisor «{t[:80]}»: aplique patrones habituales de ese banco sin inventar datos."
        )
    canon = _canonical_institucion_escaner(t) or t[:80]
    return (
        "\n\nPLANTILLA / EMISOR INDICADO POR EL USUARIO (solo guía; todo debe basarse en la imagen):\n"
        + "\n".join(f"- {c}" for c in chunks)
        + f"\n- Solo use «{canon}» en `institucion_financiera` si el diseño del comprobante coincide con esa plantilla; "
        "si no hay evidencia visual, deje vacío (no invente el banco)."
    )


def extract_infopagos_campos_desde_comprobante(
    cedula_deudor_contexto: str,
    image_bytes: bytes,
    filename: str = "comprobante.jpg",
    api_key: Optional[str] = None,
    institucion_plantilla: Optional[str] = None,
    rotate_cw_deg: int = 0,
) -> Dict[str, Any]:
    """
    Solo lectura OCR/visión: sugiere campos del formulario Infopagos a partir del comprobante.
    No persiste nada. Requiere GEMINI_API_KEY.
    Retorna dict con ok, y campos sugeridos o error.
    """
    key = api_key or getattr(settings, "GEMINI_API_KEY", None)
    out_err: Dict[str, Any] = {
        "ok": False,
        "error": "Gemini no configurado o clave vacía.",
        "fecha_pago": None,
        "institucion_financiera": "",
        "numero_operacion": "",
        "monto": None,
        "moneda": "BS",
        "cedula_pagador_en_comprobante": "",
        "notas": "",
    }
    if not key or not str(key).strip():
        logger.warning("[ESCANER] GEMINI_API_KEY no configurado.")
        return out_err

    ctx = (cedula_deudor_contexto or "").strip() or "(no indicada)"
    from app.services.tasa_cambio_service import fecha_hoy_caracas

    ref_hoy = fecha_hoy_caracas()
    anio_hoy = str(ref_hoy.year)
    prompt = (
        GEMINI_ESCANER_INFOPAGOS_PROMPT.replace("{cedula_deudor}", ctx)
        .replace("{anio_hoy}", anio_hoy)
        + GEMINI_ESCANER_PLANTILLAS_AUTO_BLOQUE
    )
    extra_plantilla = _extra_prompt_plantilla_escaner(
        (institucion_plantilla or "").strip()
    )
    if extra_plantilla:
        prompt = prompt + extra_plantilla
    rot_hint = int(rotate_cw_deg or 0) % 360
    if rot_hint:
        prompt = (
            prompt
            + f"\n\nNOTA: la imagen fue pre-rotada {rot_hint}° en sentido horario. "
            "Orientación de lectura ideal: **Mercantil A1** — logo Mercantil arriba-izquierda, "
            "tira térmica a la izquierda; **BNC cajero B** — logo BNC arriba-izquierda, "
            "Serial y fecha a la derecha; **BDV/BNV D2** — logo Banco de Venezuela arriba-izquierda, "
            "COMPROBANTE DE TRANSACCION horizontal, cuenta 0102."
        )

    model_name = getattr(settings, "GEMINI_MODEL", "gemini-2.5-flash")
    mime = get_mime_type(filename)
    try:
        from google import genai
        from google.genai import types

        client = _gemini_client(key)
        # Escáner: recorte de márgenes, escala heurística, contraste/nitidez y tope de tamaño (PDF intacto).
        image_part = _build_image_part_escaner_infopagos(
            image_bytes, filename, mime, rotate_cw_deg=rotate_cw_deg
        )
        _max_gemini_attempts = max(GEMINI_RATE_LIMIT_MAX_RETRIES, GEMINI_SERVER_ERROR_MAX_RETRIES) + 1
        last_error: Optional[Exception] = None
        for attempt in range(_max_gemini_attempts):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[prompt, image_part],
                    config=types.GenerateContentConfig(
                        temperature=0.0,
                        # Gemini 2.x puede anteponer texto; 2048 truncaba el JSON → "No se pudo interpretar".
                        max_output_tokens=8192,
                    ),
                )
                text = (response.text or "").strip()
                data = _extract_first_json_dict_from_model_text(text)
                if data is None:
                    json_str = _find_json_object(text)
                    if not json_str:
                        m = re.search(r"\{[^{}]*\}", text, re.DOTALL)
                        json_str = m.group(0) if m else None
                    if json_str:
                        try:
                            parsed = json.loads(json_str)
                            data = parsed if isinstance(parsed, dict) else None
                        except json.JSONDecodeError:
                            data = None
                if data is None:
                    preview = (text or "").replace("\n", " ")
                    if len(preview) > 600:
                        preview = preview[:600] + "…"
                    logger.warning(
                        "[ESCANER] Sin JSON parseable len_text=%s preview=%r",
                        len(text or ""),
                        preview,
                    )
                    return {
                        "ok": False,
                        "error": "No se pudo interpretar la respuesta del modelo.",
                        "fecha_pago": None,
                        "institucion_financiera": "",
                        "numero_operacion": "",
                        "monto": None,
                        "moneda": "BS",
                        "cedula_pagador_en_comprobante": "",
                        "notas": (text or "")[:300],
                    }
                notas_pre = str(data.get("notas") or "").strip()
                inst = _resolver_institucion_escaner(
                    str(data.get("institucion_financiera") or "").strip(),
                    institucion_plantilla,
                    notas_pre,
                    str(data.get("numero_operacion") or "").strip(),
                )
                mon_raw_in = str(data.get("moneda") or "").strip()
                # Binance Pay es USDT/USD. Si el modelo omite moneda, no caer a BS:
                # una cédula autorizada a bolívares enviaría el monto USDT como Bs.
                if not mon_raw_in and "binance" in (inst or "").lower():
                    mon_raw = "USD"
                else:
                    mon_raw = (mon_raw_in or "BS").upper()
                if mon_raw in ("USD", "USDT", "$", "DOLARES", "DÓLARES", "DIVISA") or "BINANCE" in mon_raw:
                    mon_norm = "USD"
                else:
                    mon_norm = "BS"
                ocr = aplicar_reglas_ocr_post_gemini(
                    {
                        "fecha_pago": data.get("fecha_pago"),
                        "numero_operacion": data.get("numero_operacion"),
                        "monto": data.get("monto"),
                        "notas": notas_pre,
                        "institucion_financiera": inst,
                    },
                    perfil="escaner",
                    ref_hoy=ref_hoy,
                    institucion=inst,
                )
                num_op = str(ocr.get("numero_operacion") or "")
                fecha = ocr.get("fecha_pago")
                serial_borroso = bool(ocr.get("_ocr_serial_borroso"))
                monto_borroso = bool(ocr.get("_ocr_monto_borroso"))
                if data.get("fecha_pago") and fecha is None and not ocr.get("_ocr_fecha_borroso"):
                    logger.info(
                        "[ESCANER] fecha_pago descartada (ilegible/futura/lejana): raw=%r ref=%s",
                        str(data.get("fecha_pago"))[:40],
                        ref_hoy.isoformat(),
                    )
                if serial_borroso and str(data.get("numero_operacion") or "").strip():
                    logger.info(
                        "[ESCANER] numero_operacion omitido (serial borroso en notas): raw=%r",
                        str(data.get("numero_operacion"))[:40],
                    )
                if monto_borroso and data.get("monto") is not None:
                    logger.info(
                        "[ESCANER] monto omitido (monto borroso en notas): raw=%r",
                        str(data.get("monto"))[:40],
                    )
                monto = None if monto_borroso else _parse_monto_escaner(
                    ocr.get("monto") if ocr.get("monto") is not None else data.get("monto"),
                    moneda=mon_norm,
                    institucion=inst,
                )
                ced_raw = str(data.get("cedula_pagador_en_comprobante") or "").strip()
                # Solo dígitos; sin ceros a la izquierda (OCR: 0006832631 → 6832631).
                ced_digits = re.sub(r"\D", "", ced_raw)
                if ced_digits:
                    ced_digits = ced_digits.lstrip("0") or "0"
                if ced_digits and (len(ced_digits) < 6 or len(ced_digits) > 11):
                    ced_digits = ""
                ced_pag = ced_digits[:30]
                notas = str(data.get("notas") or "").strip()[:300]

                # Binance Pay: la captura no trae fecha → hoy Caracas (operativo).
                if fecha is None and "binance" in (inst or "").lower():
                    fecha = ref_hoy
                    logger.info(
                        "[ESCANER] BINANCE sin fecha en imagen → fecha_pago=hoy Caracas %s",
                        ref_hoy.isoformat(),
                    )

                return {
                    "ok": True,
                    "error": None,
                    "fecha_pago": fecha,
                    "institucion_financiera": inst,
                    "numero_operacion": num_op,
                    "monto": monto,
                    "moneda": mon_norm,
                    "cedula_pagador_en_comprobante": ced_pag,
                    "notas": notas,
                }
            except Exception as e:
                last_error = e
                if _is_rate_limit_error(e) and attempt < GEMINI_RATE_LIMIT_MAX_RETRIES:
                    delay = _extract_retry_seconds(e)
                    logger.warning("[ESCANER] Gemini 429, reintento %d en %ds", attempt + 1, delay)
                    time.sleep(delay)
                elif _is_server_error_503(e) and attempt < GEMINI_SERVER_ERROR_MAX_RETRIES:
                    delay = GEMINI_SERVER_ERROR_RETRY_DELAY + (attempt * 5)
                    logger.warning("[ESCANER] Gemini 503, reintento %d en %ds", attempt + 1, delay)
                    time.sleep(delay)
                else:
                    raise
        from app.services.pagos_gmail.gemini_errors import mensaje_error_gemini_para_usuario

        err_msg = mensaje_error_gemini_para_usuario(last_error) if last_error else "Error desconocido."
        return {
            "ok": False,
            "error": err_msg,
            "fecha_pago": None,
            "institucion_financiera": "",
            "numero_operacion": "",
            "monto": None,
            "moneda": "BS",
            "cedula_pagador_en_comprobante": "",
            "notas": "",
        }
    except Exception as e:
        from app.services.pagos_gmail.gemini_errors import mensaje_error_gemini_para_usuario

        logger.exception("[ESCANER] extract_infopagos_campos_desde_comprobante: %s", e)
        return {
            "ok": False,
            "error": mensaje_error_gemini_para_usuario(e),
            "fecha_pago": None,
            "institucion_financiera": "",
            "numero_operacion": "",
            "monto": None,
            "moneda": "BS",
            "cedula_pagador_en_comprobante": "",
            "notas": "",
        }


def _escaner_puntaje_serial_mercantil(gem: Dict[str, Any]) -> int:
    """Mayor = mejor numero_operacion (Serial 740087… > otro > solo DCME)."""
    n = (gem.get("numero_operacion") or "").strip()
    if extraer_serial_mercantil_7400(n):
        return 2
    if numero_operacion_mercantil_solo_dcme(n):
        return 0
    return 1


def _escaner_gem_resultado_mas_completo(
    prim: Dict[str, Any],
    seg: Dict[str, Any],
    *,
    ref_hoy: Optional[date] = None,
) -> Dict[str, Any]:
    """Prefiere ok; si ambos ok, Serial Mercantil 740087… y luego fecha_pago confiable."""
    if ref_hoy is None:
        from app.services.tasa_cambio_service import fecha_hoy_caracas

        ref_hoy = fecha_hoy_caracas()

    def _fecha_confiable(f: Any) -> bool:
        if not isinstance(f, date):
            return False
        return f != ref_hoy

    if seg.get("ok") and not prim.get("ok"):
        return seg
    if prim.get("ok") and not seg.get("ok"):
        return prim
    if prim.get("ok") and seg.get("ok"):
        sp, ss = _escaner_puntaje_serial_mercantil(prim), _escaner_puntaje_serial_mercantil(seg)
        if ss > sp:
            return seg
        if sp > ss:
            return prim
        fp, fs = prim.get("fecha_pago"), seg.get("fecha_pago")
        if _fecha_confiable(fs) and not _fecha_confiable(fp):
            return seg
        if _fecha_confiable(fp) and not _fecha_confiable(fs):
            return prim
        if fs and not fp:
            return seg
        return prim
    score_prim = sum(
        1
        for k in ("institucion_financiera", "numero_operacion", "monto", "fecha_pago")
        if prim.get(k)
    )
    score_seg = sum(
        1
        for k in ("institucion_financiera", "numero_operacion", "monto", "fecha_pago")
        if seg.get(k)
    )
    return seg if score_seg > score_prim else prim


def _escaner_necesita_rescate_rotacion(gem: Dict[str, Any]) -> bool:
    """Foto vertical sin EXIF: tira Mercantil u otros comprobantes quedan girados ~90°."""
    if not gem.get("ok"):
        return True
    if _escaner_puntaje_serial_mercantil(gem) < 2:
        return True
    if gem.get("fecha_pago") is None:
        return True
    if gem.get("monto") is None:
        return True
    if not str(gem.get("institucion_financiera") or "").strip():
        return True
    return False


def extract_infopagos_campos_desde_comprobante_con_rescate_plantilla(
    cedula_deudor_contexto: str,
    image_bytes: bytes,
    filename: str = "comprobante.jpg",
    api_key: Optional[str] = None,
    institucion_plantilla: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Escáner Infopagos: extracción + rescate opcional con plantilla bancaria inferida.
    Segunda pasada si hay institución canónica y la primera falló, o dejó vacíos
    campos críticos como fecha o número de operación, o cayó en errores conocidos
    de Mercantil/BNC.
    """
    from app.services.tasa_cambio_service import fecha_hoy_caracas

    ref_hoy_rescate = fecha_hoy_caracas()
    mime = get_mime_type(filename)
    portrait = _escaner_imagen_aparenta_portrait(image_bytes, filename, mime)
    rotation_used = 0

    gem = extract_infopagos_campos_desde_comprobante(
        cedula_deudor_contexto,
        image_bytes,
        filename,
        api_key=api_key,
        institucion_plantilla=institucion_plantilla,
    )
    if portrait and _escaner_necesita_rescate_rotacion(gem):
        inst_rot_hint = (institucion_plantilla or gem.get("institucion_financiera") or "").strip()
        if not inst_rot_hint:
            inst_rot_hint = _inferir_institucion_heuristica_escaner(
                f"{filename}\n{gem.get('notas') or ''}\n{gem.get('numero_operacion') or ''}"
            )
        for rot in (90, 270):
            gem_rot = extract_infopagos_campos_desde_comprobante(
                cedula_deudor_contexto,
                image_bytes,
                filename,
                api_key=api_key,
                institucion_plantilla=inst_rot_hint or None,
                rotate_cw_deg=rot,
            )
            winner = _escaner_gem_resultado_mas_completo(
                gem, gem_rot, ref_hoy=ref_hoy_rescate
            )
            if id(winner) == id(gem_rot):
                gem = gem_rot
                rotation_used = rot
            logger.info(
                "[ESCANER] Rescate rotación portrait cw=%s ok=%s serial_score=%s archivo=%s",
                rot,
                bool(gem.get("ok")),
                _escaner_puntaje_serial_mercantil(gem),
                filename,
            )
            if (
                gem.get("ok")
                and _escaner_puntaje_serial_mercantil(gem) >= 2
                and gem.get("fecha_pago")
                and gem.get("monto") is not None
            ):
                break
    inst_hint = (gem.get("institucion_financiera") or "").strip()
    if not inst_hint:
        inst_hint = _inferir_institucion_heuristica_escaner(
            f"{filename}\n{gem.get('notas') or ''}\n{gem.get('numero_operacion') or ''}"
        )
    inst_canon = _canonical_institucion_escaner(inst_hint)
    plantilla_prev = _canonical_institucion_escaner((institucion_plantilla or "").strip())
    mercantil_solo_dcme = (
        inst_canon == "Mercantil" and numero_operacion_mercantil_solo_dcme(
            (gem.get("numero_operacion") or "").strip()
        )
    )
    mercantil_serial_incompleto = (
        inst_canon == "Mercantil"
        and serial_mercantil_requiere_rescate((gem.get("numero_operacion") or "").strip())
    )
    gem_blob = f"{gem.get('numero_operacion') or ''}\n{gem.get('notas') or ''}"
    bnc_ref_en_lugar_serial = False
    if inst_canon == "BNC":
        ref_bnc = extraer_ref_etiquetado_bnc(gem_blob)
        serial_bnc = extraer_serial_etiquetado_bnc(gem_blob)
        num_gem = (gem.get("numero_operacion") or "").strip()
        bnc_ref_en_lugar_serial = bool(
            ref_bnc
            and num_gem == ref_bnc
            and (not serial_bnc or serial_bnc != num_gem)
        )
    falta_fecha = bool(gem.get("ok") and gem.get("fecha_pago") is None)
    fecha_hoy_sospechosa = bool(
        gem.get("ok")
        and isinstance(gem.get("fecha_pago"), date)
        and gem.get("fecha_pago") == ref_hoy_rescate
    )
    falta_numero_operacion = bool(
        gem.get("ok") and not str(gem.get("numero_operacion") or "").strip()
    )
    necesita_rescate = (
        falta_fecha
        or fecha_hoy_sospechosa
        or falta_numero_operacion
        or mercantil_solo_dcme
        or mercantil_serial_incompleto
        or bnc_ref_en_lugar_serial
    )
    if not inst_canon:
        return gem
    if gem.get("ok") and not necesita_rescate:
        return gem
    if plantilla_prev == inst_canon and not mercantil_solo_dcme and not bnc_ref_en_lugar_serial:
        if not (falta_fecha or falta_numero_operacion or mercantil_serial_incompleto):
            return gem
    gem2 = extract_infopagos_campos_desde_comprobante(
        cedula_deudor_contexto,
        image_bytes,
        filename,
        api_key=api_key,
        institucion_plantilla=inst_canon,
        rotate_cw_deg=rotation_used,
    )
    return _escaner_gem_resultado_mas_completo(gem, gem2, ref_hoy=ref_hoy_rescate)

