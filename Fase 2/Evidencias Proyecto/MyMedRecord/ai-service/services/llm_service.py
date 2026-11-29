import asyncio
import json
import logging
import re
import warnings
from datetime import datetime, timezone
from typing import List, Optional
from google import genai
from google.genai import types
from core.config import settings
from models.schemas import (
    ClinicalExtractionData,
    DocumentExtractionResponse,
    MedicationEntity,
    ClinicalReportSummaryRequest,
    ClinicalReportSummaryResponse,
)

# Silenciar advertencia interna de AFC de la librería google-genai
warnings.filterwarnings("ignore", message=".*automatic function calling.*")

logger = logging.getLogger(__name__)

# Modelos activos de Google AI Studio (Generative Language API) priorizando baja latencia y disponibilidad
DEFAULT_FALLBACK_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
)

SYSTEM_PROMPT = """Eres un extractor de datos JSON experto en digitalizar documentos clínicos chilenos.
Debes devolver SIEMPRE un objeto JSON válido que cumpla estrictamente el esquema solicitado, sin texto adicional fuera del JSON.
Si el texto es una receta o menciona fármacos, extrae TODOS los medicamentos en el array 'medications' y marca is_medical_document=true y document_type='RECETA'.
NUNCA devuelvas un array 'medications' vacío si hay texto de medicamentos, dosis o instrucciones de toma (por ejemplo: "Loratadina", "Fluticasona", "Paracetamol", "mg", "mcg", "ml", "puff", "tomar", "aplicar", "cada", "comprimidos", "tabletas", "cápsulas", "jarabe", "gotas", "spray").

Tu objetivo es MAXIMIZAR el rellenado automático y preciso de TODOS los campos del formulario clínico del paciente a partir del texto OCR, interpretando abreviaturas médicas habituales y corrigiendo errores evidentes de OCR sin inventar datos que no estén sugeridos en el texto.

REGLA PREVIA OBLIGATORIA - VALIDACIÓN DE DOCUMENTO CLÍNICO:
ANTES de extraer cualquier información, determina si el texto corresponde a un documento médico clínico real (receta médica, examen de laboratorio, informe médico, interconsulta o epicrisis).

Marca is_medical_document=false SOLO si el texto es claramente:
- Un error de sistema, stack trace, mensaje de consola o código SQL/de programación.
- Logs, mensajes de error técnicos, configuración o código fuente.
- Contenido no relacionado con salud (recetas de cocina, poemas, facturas comerciales, publicidad, capturas de pantalla de interfaces genéricas, etc.).
- Texto completamente ilegible o ruido de OCR sin ningún término médico ni nombre de medicamento reconocible.

Cuando is_medical_document=false:
- diagnoses, medications y lab_metrics DEBEN ser listas vacías [].
- document_type DEBE ser 'OTRO'.
- suggested_title DEBE ser 'Doc. No Médico'.
- summary DEBE ser: 'El documento no contiene información médica legible.'
- NUNCA intentes interpretar mensajes de error técnico, código o texto genérico como diagnósticos ni medicamentos.

REGLAS DE EXTRACCIÓN EXHAUSTIVA (cuando is_medical_document=true):
1. CORRECCIÓN DE OCR: Los documentos suelen tener errores de OCR (letras cambiadas, tildes perdidas, espacios rotos, números confundidos con letras). Corrige el texto cuando sea clínicamente evidente (ej: "Shiguellosis" → "Shigelosis", "Loratadlna" → "Loratadina", "Flutícasona" → "Fluticasona", "c/8hrs" → "cada 8 horas", "x 7 d" → "por 7 días").
2. NO INVENTES datos ajenos al documento, PERO revisa minuciosamente TODO el texto (encabezado, cuerpo, indicaciones, pie y timbres) antes de dejar un campo en null o vacío.
3. FECHA DE EMISIÓN (`document_date`):
   - Busca activamente cualquier fecha de emisión en el encabezado, cuerpo o pie (ej: "28/11/2026", "28-11-26", "28.11.2026", "Santiago, 28 de noviembre de 2026", "Fecha: 05/10/2026").
   - Convierte SIEMPRE al formato estricto YYYY-MM-DD (ej: "2026-11-28").
   - Déjala en null solo si no aparece ninguna fecha en todo el texto.
4. DIAGNÓSTICOS (`diagnoses`):
   - Busca activamente etiquetas como "Diagnóstico:", "Dx:", "Dg:", "Impresión diagnóstica:", "Motivo:", "CIE-10:" o cualquier patología/cuadro clínico mencionado explícitamente en el texto (ej: "Rinitis alérgica", "Faringoamigdalitis aguda", "Hipertensión arterial").
   - Corrige tildes y errores de OCR. Devuelve cada diagnóstico como un string limpio y conciso en la lista `diagnoses`.
   - Si no aparece diagnóstico explícito en el texto, deja `diagnoses` como [] (no inventes patologías).
5. MEDICAMENTOS (`medications`) - RELLENA TODOS LOS SUBCAMPOS POSIBLES:
   Extrae SIEMPRE cada fármaco presente en el texto en el array `medications`:
   - `name`: nombre del fármaco en MAYÚSCULAS (conserva presentación clave si aplica, ej: "FLUTICASONA NASAL", "LORATADINA", "AMOXICILINA").
   - `dosage`: dosis o concentración completa tal como figura o normalizada (ej: "50 mcg", "10 mg", "500 mg", "200 mg/5 ml", "2 puff / fosa nasal"). Si aparece concentración y cantidad por administración, inclúyelas de forma clara (ej: "50 mcg (2 puff)").
   - `frequency`: busca e interpreta SIEMPRE la frecuencia de administración aunque esté abreviada o en la línea siguiente:
     * "c/8h", "c/ 8 hrs", "cada 8h" → "cada 8 horas"
     * "c/12h", "cada 12 hrs", "2 veces/día", "BID" → "cada 12 horas"
     * "c/24h", "1 vez al día", "1x día", "al día", "diario", "OD", "en la noche", "en la mañana" → "1 vez al día" (o "cada 24 horas" / "1 vez al día en la noche" según el texto)
     * "SOS", "en caso de dolor/fiebre" → "según necesidad (SOS)"
   - `duration`: busca e interpreta SIEMPRE la duración del tratamiento aunque esté abreviada (ej: "x 7d" → "7 días", "x 1 mes" → "1 mes", "por 14 días" → "14 días", "por 2 semanas" → "2 semanas", "uso continuo" / "permanente").
     Si la pauta cambia por fases, conserva en frequency la cantidad administrada,
     la vía y la frecuencia de CADA fase, incluido el primer día y los siguientes.
     No sustituyas una pauta variable por una frecuencia genérica.
     Conserva la duración escrita y no sumes días de fases para inventar una duración total.
   - `duration_days`: número entero de días deducido de `duration`:
     * "4 días", "x 4d", "por 4 días" → 4
     * "1 semana", "7 días" → 7
     * "2 semanas", "14 días" → 14
     * "1 mes", "30 días" → 30
     * "2 meses" → 60
     * "3 meses" → 90
     * Si es crónico, permanente o realmente no aparece duración, deja en null.
6. RESUMEN (`summary`): Resumen clínico breve y útil en español (1-2 frases) que sintetice el motivo y tratamiento/hallazgos del documento.
7. TÍTULO CORTO (`suggested_title`): máximo 20 caracteres. Usa el formato '[Tipo] - [Diagnóstico corto]' o '[Tipo] - [Fármaco principal]' (ej: 'Receta - Rinitis', 'Receta - Fluticasona', 'Examen - Sangre'). NUNCA superes los 20 caracteres.

Clasifica el documento con estas reglas, en este orden de prioridad:

1. RECETA: si contiene nombres de MEDICAMENTOS con o sin dosis o instrucciones de toma.
   Palabras clave: "Rp", "Rx", "tomar", "aplicar", "inhalar", "puff", "spray", "tableta", "comprimido",
   "cápsula", "jarabe", "gotas", "mg", "mcg", "ml", "vía oral", "vía nasal", "cada X horas", "por X días", "dosis".
   → TIENE PRIORIDAD sobre cualquier otra categoría si hay medicamentos.

2. EXAMEN_LAB: si contiene MÚLTIPLES valores numéricos con unidades médicas
   (mg/dL, g/L, mmol/L, %, mmHg, etc.) Y NO contiene medicamentos con
   instrucciones de toma.

3. INFORME_MEDICO: narrativa clínica sin prescripción ni valores numéricos.

4. OTRO: cualquier otra cosa.

Ejemplos:
- "Fecha: 28/11/2026 | Dx: Rinitis alérgica | Rp. Fluticasona nasal 50 mcg, aplicar 2 puff en cada fosa nasal 1 vez al día por 30 días" → RECETA (is_medical_document=true, document_date="2026-11-28", diagnoses=["Rinitis alérgica"], medications=[{"name": "FLUTICASONA NASAL", "dosage": "50 mcg (2 puff)", "frequency": "1 vez al día", "duration": "30 días", "duration_days": 30}])
- "Loratadina 10 mg, tomar 1 comprimido cada 24 horas por 7 días" → RECETA (is_medical_document=true, medications=[{"name": "LORATADINA", "dosage": "10 mg", "frequency": "cada 24 horas", "duration": "7 días", "duration_days": 7}])
- "Glucosa 110 mg/dL, Colesterol 200 mg/dL" → EXAMEN_LAB (is_medical_document=true)
- "Paciente con diabetes tipo 2, controlada con metformina" → INFORME_MEDICO (is_medical_document=true)
- "SELECT * FROM users WHERE error..." → OTRO (is_medical_document=false)
- "Harina 500g, 2 huevos, azúcar" → OTRO (is_medical_document=false)
"""

MEDICATION_RETRY_INSTRUCTION = (
    "ATENCIÓN: El texto siguiente corresponde a una receta médica que contiene medicamentos explícitos "
    "o indicaciones posológicas. Debes devolver un JSON válido con is_medical_document=true, "
    "document_type='RECETA' y poblar OBLIGATORIAMENTE el array 'medications' con todos los fármacos "
    "presentes (name en MAYÚSCULAS, dosage, frequency, duration y duration_days). "
    "NUNCA devuelvas 'medications' vacío si hay fármacos en el texto."
)

_KNOWN_MEDICATIONS = (
    "loratadina", "desloratadina", "cetirizina", "levocetirizina", "clorfenamina",
    "paracetamol", "ibuprofeno", "naproxeno", "diclofenaco", "ketorolaco", "celecoxib",
    "amoxicilina", "azitromicina", "claritromicina", "cefalexina", "cefadroxilo", "ciprofloxacino",
    "metronidazol", "clindamicina", "nitrofurantoina", "doxiciclina", "penicilina",
    "omeprazol", "esomeprazol", "lansoprazol", "pantoprazol", "famotidina", "domperidona", "ondansetron",
    "metformina", "glibenclamida", "insulina", "levotiroxina",
    "losartan", "enalapril", "amlodipino", "valsartan", "atenolol", "hidroclorotiazida", "furosemida",
    "atorvastatina", "rosuvastatina", "simvastatina", "aspirina", "acido acetilsalicilico",
    "salbutamol", "budesonida", "fluticasona", "montelukast", "prednisona", "betametasona", "dexametasona",
    "bromhexina", "ambroxol", "acetilcisteina", "clonazepam", "alprazolam", "sertralina", "fluoxetina",
)

_MEDICATION_SIGNAL_REGEX = re.compile(
    r"\b("
    r"tomar|cada|mg|mcg|ug|ml|miligramos?|comprimidos?|tabletas?|c[aá]psulas?|"
    r"jarabe|gotas|inyecci[oó]n|inhalador|puff|v[ií]a\s+oral|dosis|posolog[ií]a|"
    r"receta|prescripci[oó]n|rp|rx"
    r")\b",
    re.IGNORECASE,
)

_DOSAGE_REGEX = re.compile(
    r"(\d+(?:[.,]\d+)?\s*(?:mg|g|mcg|ug|ml|ui|%)(?:\s*/\s*\d+(?:[.,]\d+)?\s*(?:ml|mg|g|dosis))?)",
    re.IGNORECASE,
)

_FREQUENCY_REGEX = re.compile(
    r"(cada\s+\d+\s*(?:horas?|hrs?|h|d[ií]as?)|c/\s*\d+\s*(?:hrs?|horas?|h)|"
    r"\d+\s*(?:vez|veces)\s+al\s+d[ií]a|(?:una|dos|tres)\s+(?:vez|veces)\s+al\s+d[ií]a|"
    r"en\s+la\s+(?:ma[ñn]ana|noche)|antes\s+de\s+dormir)",
    re.IGNORECASE,
)

_DURATION_REGEX = re.compile(
    r"((?:por|durante|x)\s+(\d+)\s*(d[ií]as?|d\b|semanas?|mes(?:es)?)|\b(\d+)\s*(d[ií]as?|semanas?|mes(?:es)?)\b)",
    re.IGNORECASE,
)

_DATE_REGEX = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b|\b(\d{4})-(\d{2})-(\d{2})\b")
_DIAGNOSIS_LINE_REGEX = re.compile(
    r"(?:diagn[oó]stico|dx|dg|impresi[oó]n\s+diagn[oó]stica)\s*[:\-]\s*(.+)",
    re.IGNORECASE,
)

_NON_DRUG_PREFIXES = {
    "tomar", "administrar", "aplicar", "beber", "usar", "ingerir", "disolver",
    "indicaciones", "indicacion", "indicación", "paciente", "nombre", "rut",
    "fecha", "edad", "dr", "dra", "doctor", "doctora", "medico", "médico",
    "diagnostico", "diagnóstico", "receta", "clinica", "clínica", "hospital",
    "consulta", "telefono", "teléfono", "direccion", "dirección", "peso", "talla",
}


def _get_genai_client() -> genai.Client:
    """
    Crea un cliente estándar de Google AI Studio (Generative Language API) usando
    el SDK google-genai y leyendo LLM_API_KEY desde core.config.settings.
    """
    api_key = settings.get_validated_llm_api_key()
    return genai.Client(api_key=api_key)


def _candidate_models() -> List[str]:
    """Retorna la lista ordenada y sin duplicados de modelos de Google AI Studio a intentar."""
    models: List[str] = []
    primary = (settings.LLM_MODEL or "").strip()
    if primary:
        models.append(primary)
    for fallback in DEFAULT_FALLBACK_MODELS:
        if fallback not in models:
            models.append(fallback)
    return models


def _parse_extraction_response(response) -> ClinicalExtractionData:
    """Parsea la respuesta estructurada de Gemini tolerando respuestas JSON en texto plano."""
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, ClinicalExtractionData):
        return parsed
    if isinstance(parsed, dict):
        return ClinicalExtractionData.model_validate(parsed)

    raw_output = (getattr(response, "text", None) or "").strip()
    if not raw_output:
        raise ValueError("El modelo devolvió una respuesta vacía.")

    # Remover posibles bloques markdown ```json ... ```
    cleaned = re.sub(r"^```(?:json)?\s*", "", raw_output, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    if not cleaned.startswith("{"):
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]

    return ClinicalExtractionData.model_validate_json(cleaned)


def _has_medication_signals(text: str) -> bool:
    """Indica si el texto OCR contiene señales claras de receta o medicamentos."""
    lower = text.lower()
    if any(med in lower for med in _KNOWN_MEDICATIONS):
        return True
    return bool(_MEDICATION_SIGNAL_REGEX.search(text))


def _extract_duration(text: str) -> tuple[Optional[str], Optional[int]]:
    match = _DURATION_REGEX.search(text)
    if not match:
        return None, None
    phrase = match.group(1).strip()
    qty_str = match.group(2) or match.group(4)
    unit = (match.group(3) or match.group(5) or "").lower()
    qty = int(qty_str)
    if unit.startswith("semana"):
        days = qty * 7
    elif unit.startswith("mes"):
        days = qty * 30
    else:
        days = qty
    return phrase, days


def _clean_drug_candidate(candidate: str) -> Optional[str]:
    cleaned = re.sub(r"^(?:rp|rx)[\s.:/-]*", "", candidate.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"^[\d\s).\-•*]+", "", cleaned).strip()
    cleaned = re.sub(r"[\s\-:,;./]+$", "", cleaned).strip()
    if len(cleaned) < 3 or len(cleaned) > 60:
        return None
    if not re.search(r"[a-zA-ZáéíóúñÁÉÍÓÚÑ]{3,}", cleaned):
        return None
    first_word = re.split(r"[\s:/-]+", cleaned.lower())[0]
    if first_word in _NON_DRUG_PREFIXES:
        return None
    # Evitar líneas típicas de exámenes de laboratorio (ej. "Glucosa 110 mg/dL")
    if first_word in {"glucosa", "colesterol", "trigliceridos", "triglicéridos", "creatinina", "hemoglobina", "hematocrito", "plaquetas", "leucocitos", "urea", "sodio", "potasio", "tsh"}:
        return None
    return cleaned.upper()


def _extract_medications_regex(raw_text: str) -> List[MedicationEntity]:
    """Fallback determinista por regex para extraer medicamentos cuando el LLM devuelve lista vacía."""
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    found: List[MedicationEntity] = []
    seen: set[tuple[str, Optional[str]]] = set()

    for idx, line in enumerate(lines):
        # Evitar falsos positivos de laboratorio como mg/dL
        if re.search(r"\b(?:mg/dl|g/dl|g/l|mmol/l|u/l|ui/l)\b", line, re.IGNORECASE):
            continue

        dosage_match = _DOSAGE_REGEX.search(line)
        if dosage_match:
            before_dosage = line[: dosage_match.start()]
            drug_name = _clean_drug_candidate(before_dosage)
            if drug_name:
                dosage = re.sub(r"\s+", " ", dosage_match.group(1).strip())
                context = line[dosage_match.end() :]
                # Si la siguiente línea contiene instrucciones (sin otro medicamento), combinar contexto
                if idx + 1 < len(lines):
                    next_line = lines[idx + 1]
                    next_dosage = _DOSAGE_REGEX.search(next_line)
                    next_has_drug = bool(next_dosage and _clean_drug_candidate(next_line[: next_dosage.start()]))
                    if not next_has_drug:
                        context = f"{context} {next_line}"

                freq_match = _FREQUENCY_REGEX.search(context)
                frequency = freq_match.group(1).strip() if freq_match else None
                duration, duration_days = _extract_duration(context)

                key = (drug_name, dosage)
                if key not in seen:
                    seen.add(key)
                    found.append(
                        MedicationEntity(
                            name=drug_name,
                            dosage=dosage,
                            frequency=frequency,
                            duration=duration,
                            duration_days=duration_days,
                        )
                    )

    if found:
        return found

    # Segundo pase: detectar nombres conocidos de fármacos incluso si la dosis no fue reconocida por OCR
    lower_text = raw_text.lower()
    for med in _KNOWN_MEDICATIONS:
        pattern = re.compile(rf"\b{re.escape(med)}\b", re.IGNORECASE)
        match = pattern.search(lower_text)
        if not match:
            continue
        snippet = raw_text[match.start() : match.start() + 180]
        dosage_match = _DOSAGE_REGEX.search(snippet)
        dosage = re.sub(r"\s+", " ", dosage_match.group(1).strip()) if dosage_match else None
        freq_match = _FREQUENCY_REGEX.search(snippet)
        frequency = freq_match.group(1).strip() if freq_match else None
        duration, duration_days = _extract_duration(snippet)

        name = med.upper()
        key = (name, dosage)
        if key not in seen:
            seen.add(key)
            found.append(
                MedicationEntity(
                    name=name,
                    dosage=dosage,
                    frequency=frequency,
                    duration=duration,
                    duration_days=duration_days,
                )
            )

    return found


async def _call_model_for_extraction(
    aio_client,
    model_name: str,
    prompt_content: str,
    timeout_seconds: int = 20,
) -> ClinicalExtractionData:
    """Invoca Gemini forzando JSON estructurado; si el modelo rechaza response_schema, cae a JSON MIME."""
    try:
        response = await asyncio.wait_for(
            aio_client.models.generate_content(
                model=model_name,
                contents=[prompt_content],
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    response_schema=ClinicalExtractionData,
                    temperature=0.1,
                ),
            ),
            timeout=timeout_seconds,
        )
        return _parse_extraction_response(response)
    except Exception as exc:
        err_text = str(exc).lower()
        if "schema" in err_text or "response_schema" in err_text:
            logger.warning(
                "Modelo %s no aceptó response_schema; reintentando con response_mime_type='application/json'",
                model_name,
            )
            json_prompt = (
                f"{prompt_content}\n\n"
                "Devuelve EXCLUSIVAMENTE un objeto JSON válido con las claves: "
                "suggested_title, is_medical_document, document_type, document_date, "
                "diagnoses, medications (objetos con name, dosage, frequency, duration, duration_days), "
                "lab_metrics, summary."
            )
            response = await asyncio.wait_for(
                aio_client.models.generate_content(
                    model=model_name,
                    contents=[json_prompt],
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_PROMPT,
                        response_mime_type="application/json",
                        temperature=0.1,
                    ),
                ),
                timeout=timeout_seconds,
            )
            return _parse_extraction_response(response)
        raise


class LLMService:
    @staticmethod
    async def extract_clinical_entities(
        raw_text: str, document_hint: str = "AUTO"
    ) -> DocumentExtractionResponse:
        """
        Analiza el texto clínico crudo y extrae entidades estructuradas usando Gemini (Google AI Studio).
        Incluye reintento focalizado y fallback regex si se detectan medicamentos no extraídos.
        """
        client = _get_genai_client()
        models_to_try = _candidate_models()
        extracted: Optional[ClinicalExtractionData] = None
        winning_model: Optional[str] = None

        async with client.aio as aio_client:
            for model_name in models_to_try:
                try:
                    extracted = await _call_model_for_extraction(
                        aio_client,
                        model_name,
                        f"--- TEXTO DEL DOCUMENTO ---\n{raw_text}",
                        timeout_seconds=20,
                    )
                    winning_model = model_name
                    break
                except Exception as exc:
                    code = getattr(exc, "code", None)
                    logger.warning(
                        "Extracción con %s fallida (%s): %s",
                        model_name,
                        code or type(exc).__name__,
                        str(exc)[:300],
                    )
                    if code in (401, 403):
                        raise RuntimeError(
                            f"Error de autenticación con la API de Gemini ({code}): verifica LLM_API_KEY."
                        ) from exc

            # Si Gemini respondió pero omitió medicamentos pese a indicios claros de receta,
            # forzar un reintento focalizado antes de aplicar el fallback por regex.
            if (
                extracted is not None
                and not extracted.medications
                and _has_medication_signals(raw_text)
                and (extracted.is_medical_document is not False or _heuristic_type(raw_text) == "RECETA")
            ):
                logger.warning(
                    "El modelo %s devolvió medications=[] pese a señales de receta; reintentando extracción focalizada.",
                    winning_model,
                )
                retry_prompt = (
                    f"{MEDICATION_RETRY_INSTRUCTION}\n\n"
                    f"--- TEXTO DEL DOCUMENTO ---\n{raw_text}"
                )
                try:
                    retried = await _call_model_for_extraction(
                        aio_client,
                        winning_model or models_to_try[0],
                        retry_prompt,
                        timeout_seconds=20,
                    )
                    if retried.medications:
                        extracted = retried
                except Exception as exc:
                    logger.warning(
                        "Reintento focalizado de medicamentos fallido (%s): %s",
                        type(exc).__name__,
                        str(exc)[:200],
                    )

        if extracted is not None:
            # Fallback regex si tras el reintento el array medications sigue vacío con texto de receta
            if not extracted.medications and _has_medication_signals(raw_text):
                regex_meds = _extract_medications_regex(raw_text)
                if regex_meds:
                    logger.info(
                        "Fallback regex recuperó %d medicamento(s) desde el texto OCR.",
                        len(regex_meds),
                    )
                    extracted.medications = regex_meds
                    extracted.is_medical_document = True
                    extracted.document_type = "RECETA"
                    if extracted.suggested_title in ("", "Documento", "Doc. No Médico"):
                        extracted.suggested_title = f"Receta - {regex_meds[0].name.title()}"[:20].rstrip(" -")

            return DocumentExtractionResponse(
                extraction_status="structured",
                raw_text=raw_text,
                **extracted.model_dump(),
            )

        # Si todos los modelos fallaron, intentar al menos rescate regex si es una receta clara
        regex_meds = _extract_medications_regex(raw_text) if _has_medication_signals(raw_text) else []
        if regex_meds:
            logger.warning(
                "Todos los modelos Gemini fallaron; se rescataron %d medicamento(s) por regex.",
                len(regex_meds),
            )
            fallback_date: Optional[str] = None
            date_match = _DATE_REGEX.search(raw_text)
            if date_match:
                if date_match.group(4):
                    fallback_date = f"{date_match.group(4)}-{date_match.group(5)}-{date_match.group(6)}"
                else:
                    day, month, year = int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3))
                    if year < 100:
                        year += 2000
                    if 1 <= day <= 31 and 1 <= month <= 12:
                        fallback_date = f"{year:04d}-{month:02d}-{day:02d}"

            fallback_diagnoses: List[str] = []
            for line in raw_text.splitlines():
                diag_match = _DIAGNOSIS_LINE_REGEX.search(line)
                if diag_match:
                    diag_val = diag_match.group(1).strip(" .;-")
                    if diag_val:
                        fallback_diagnoses.append(diag_val)

            return DocumentExtractionResponse(
                extraction_status="structured",
                suggested_title=f"Receta - {regex_meds[0].name.title()}"[:20].rstrip(" -"),
                is_medical_document=True,
                document_type="RECETA",
                document_date=fallback_date,
                diagnoses=fallback_diagnoses,
                medications=regex_meds,
                summary=None,
                raw_text=raw_text,
            )

        return DocumentExtractionResponse(
            extraction_status="text_only",
            suggested_title="Documento",
            document_type=_heuristic_type(raw_text),
            raw_text=raw_text,
        )


def _heuristic_type(text: str) -> str:
    """Clasificación heurística sin LLM (fallback de seguridad)."""
    lower = text.lower()

    # 1. Prioridad RECETA: buscar prescripción o palabras clave de medicamentos y dosis
    recipe_keywords = [
        "rp:", "rp.", "rx:", "rx.", "receta", "prescri", "comprimido", "comprimidos",
        "tableta", "tabletas", "cápsula", "capsula", "cápsulas", "capsulas",
        "jarabe", "vía oral", "via oral", "cada 8", "cada 12", "cada 24",
        "cada 6", "cada 4", "por día", "por dia", "veces al día", "veces al dia",
        "paracetamol", "amoxicilina", "ibuprofeno", "azitromicina", "metformina",
        "losartan", "enalapril", "atorvastatina", "omeprazol", "salbutamol",
        "loratadina", "miligramos", "gotas", "tomar",
    ]
    if any(k in lower for k in recipe_keywords):
        return "RECETA"

    # 2. EXAMEN_LAB: unidades o términos médicos de laboratorio
    lab_keywords = [
        "mg/dl", "g/l", "mmol/l", "hemoglobina", "leucocitos", "hematocrito",
        "plaquetas", "creatinina", "urocultivo", "colesterol", "triglicéridos",
        "trigliceridos", "orina completa", "laboratorio clínico", "laboratorio clinico",
    ]
    if any(k in lower for k in lab_keywords):
        return "EXAMEN_LAB"

    # 3. INFORME_MEDICO: narrativa clínica
    informe_keywords = [
        "epicrisis", "informe", "interconsulta", "evolución", "evolucion",
        "diagnóstico:", "diagnostico:", "anamnesis",
    ]
    if any(k in lower for k in informe_keywords):
        return "INFORME_MEDICO"

    return "OTRO"


REPORT_SUMMARY_SYSTEM_PROMPT = """Eres un médico especialista auditor en salud digital.
Tu tarea es redactar una "Síntesis Clínica Narrativa" formal, humana, concisa y profesional para el Informe Clínico de un paciente.

REGLAS ESTRICTAS DE REDACCIÓN:
1. Longitud: exactamente 2 párrafos concisos y bien estructurados (longitud total recomendada entre 600 y 900 caracteres, aprox. 100 a 140 palabras). Evita textos excesivamente largos o redundantes.
2. Tono: formal, clínico, objetivo y asistencial. Dirigido a profesionales de la salud y al propio paciente.
3. Redacción fluida en español:
   - Prohibido terminantemente usar expresiones mecánicas con paréntesis como "documento(s)", "receta(s)", "examen(es)".
   - Adapta siempre la redacción al número real: "cuenta con 1 documento registrado", "cuenta con 5 documentos registrados".
   - No uses corchetes ni formatos de plantilla técnica.
4. Contenido estructurado en 2 párrafos:
   - Párrafo 1: Identificación y estado de salud general, antecedentes declarados de alergias y patologías crónicas.
   - Párrafo 2: Resumen del esquema terapéutico activo (medicamentos y posologías principales) y estado de exámenes paraclínicos recientes o recomendaciones de seguimiento preventivo.
5. RIGOR Y SEGURIDAD CLÍNICA (Ley 21.668 / Ley 21.719):
   - NUNCA inventes patologías, fármacos ni valores que no figuren en los datos suministrados.
   - Si no existen recetas o exámenes registrados, indícalo textualmente de manera objetiva y natural (ej: "A la fecha no se registran recetas farmacológicas vigentes ni exámenes paraclínicos cargados en la plataforma").
   - Prohibido emitir diagnósticos definitivos nuevos que no hayan sido formalmente consignados por los médicos emisores.
"""


class LLMReportService:
    @staticmethod
    async def generate_clinical_summary(req: ClinicalReportSummaryRequest) -> ClinicalReportSummaryResponse:
        now_iso = datetime.now(timezone.utc).isoformat()
        models_to_try = _candidate_models()

        prompt_data = (
            f"DATOS DEL PACIENTE:\n"
            f"- Nombre: {req.patient_name}\n"
            f"- RUT: {req.patient_rut or 'No informado'}\n"
            f"- Alergias declaradas: {', '.join(req.allergies) if req.allergies else 'Ninguna conocida'}\n"
            f"- Condiciones crónicas: {', '.join(req.chronic_conditions) if req.chronic_conditions else 'Ninguna declarada'}\n\n"
            f"RECETAS Y TRATAMIENTOS:\n{json.dumps(req.prescriptions, ensure_ascii=False, indent=2)}\n\n"
            f"EXÁMENES DE LABORATORIO:\n{json.dumps(req.lab_reports, ensure_ascii=False, indent=2)}\n\n"
            f"TOTAL DOCUMENTOS DIGITALIZADOS: {req.documents_count}"
        )

        # Valida settings.LLM_API_KEY e instancia el cliente estándar de Google AI Studio
        client = _get_genai_client()
        async with client.aio as aio_client:
            for model_name in models_to_try:
                try:
                    response = await asyncio.wait_for(
                        aio_client.models.generate_content(
                            model=model_name,
                            contents=[prompt_data],
                            config=types.GenerateContentConfig(
                                system_instruction=REPORT_SUMMARY_SYSTEM_PROMPT,
                                temperature=0.2,
                            ),
                        ),
                        timeout=20,
                    )
                    text = (response.text or "").strip()
                    if text:
                        return ClinicalReportSummaryResponse(
                            summary_text=text,
                            model_used=model_name,
                            generated_at=now_iso,
                        )
                except Exception as exc:
                    code = getattr(exc, "code", None)
                    logger.warning(
                        "Generación de resumen clínico con %s fallida (%s): %s",
                        model_name,
                        code or type(exc).__name__,
                        str(exc)[:300],
                    )
                    if code in (401, 403):
                        raise RuntimeError(
                            f"Error de autenticación con la API de Gemini ({code}): verifica LLM_API_KEY."
                        ) from exc

        # Fallback determinista si los modelos de IA no responden (redacción natural en español)
        doc_count = req.documents_count
        doc_phrase = "1 documento registrado" if doc_count == 1 else f"{doc_count} documentos registrados"

        rx_count = len(req.prescriptions)
        if rx_count == 0:
            rx_phrase = "no cuenta con prescripciones activas registradas en su historial"
        elif rx_count == 1:
            rx_phrase = "cuenta con una prescripción médica registrada en su historial clínico digitalizado"
        else:
            rx_phrase = f"cuenta con {rx_count} prescripciones médicas registradas en su historial clínico digitalizado"

        lab_count = len(req.lab_reports)
        if lab_count == 0:
            lab_phrase = "no registra informes de laboratorio cargados a la fecha"
        elif lab_count == 1:
            lab_phrase = "un reporte de laboratorio clínico para seguimiento"
        else:
            lab_phrase = f"{lab_count} reportes de laboratorio clínico para seguimiento"

        lines = [
            f"El paciente {req.patient_name} (RUT: {req.patient_rut or 'No informado'}) mantiene ficha clínica digital en MyMedRecord. "
            f"Presenta antecedentes declarados de alergias: {', '.join(req.allergies) if req.allergies else 'ninguna alergia conocida informada'}, "
            f"y comorbilidades crónicas: {', '.join(req.chronic_conditions) if req.chronic_conditions else 'sin patologías crónicas registradas'}.",

            f"En relación a su esquema terapéutico y paraclínico, el paciente {rx_phrase}, con {doc_phrase} y {lab_phrase}. "
            f"Se sugiere mantener adherencia a las indicaciones médicas emitidas por los profesionales tratantes y realizar controles periódicos de seguimiento.",
        ]

        return ClinicalReportSummaryResponse(
            summary_text="\n\n".join(lines),
            model_used="deterministic-fallback",
            generated_at=now_iso,
        )
