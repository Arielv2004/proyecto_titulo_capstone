import logging
from fastapi import APIRouter, UploadFile, File, HTTPException, status
from core.config import settings
from services.pdf_service import PDFService
from services.ocr_service import OCRService
from services.llm_service import LLMService, LLMReportService
from models.schemas import (
    DocumentExtractionResponse,
    ClinicalReportSummaryRequest,
    ClinicalReportSummaryResponse,
)

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/process-document", response_model=DocumentExtractionResponse)
async def process_document(file: UploadFile = File(...)):
    """
    Endpoint de procesamiento documental:
    - PDFs: extracción nativa de texto y OCR de respaldo para PDF escaneado
    - Imágenes (JPG, PNG): OCR con Tesseract
    - Envío al LLM para estructuración de entidades médicas
    """
    try:
        # Verificar configuración de API Key antes de iniciar el flujo LLM
        settings.get_validated_llm_api_key()

        content = await file.read()
        filename = (file.filename or "").lower()

        raw_text = ""
        if filename.endswith(".pdf") or file.content_type == "application/pdf":
            raw_text = PDFService.extract_text_from_bytes(content)
        elif any(filename.endswith(ext) for ext in [".png", ".jpg", ".jpeg", ".webp"]) or "image/" in (file.content_type or ""):
            raw_text = OCRService.extract_text_from_image_bytes(content)
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Formato no soportado. Debe ser PDF o Imagen (PNG, JPG, JPEG).",
            )

        if not raw_text.strip():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="No se pudo extraer texto legible del documento.",
            )

        result = await LLMService.extract_clinical_entities(raw_text)

        # Si el LLM devolvió solo texto sin estructuración, reintentar una vez antes de marcar error
        if result.extraction_status == "text_only":
            logger.warning("Primer intento devolvió extraction_status='text_only'; reintentando extracción LLM.")
            result = await LLMService.extract_clinical_entities(raw_text)

        if result.extraction_status == "text_only":
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=(
                    "No se pudieron extraer entidades clínicas estructuradas con el modelo de IA "
                    "(estado text_only tras reintento)."
                ),
            )

        return result
    except HTTPException:
        raise
    except RuntimeError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(e),
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error en procesamiento de IA: {str(e)}",
        )


@router.post("/generate-report-summary", response_model=ClinicalReportSummaryResponse)
async def generate_report_summary(payload: ClinicalReportSummaryRequest):
    """
    Genera una síntesis clínica narrativa en tono formal médico a partir
    de los antecedentes consolidados del paciente (recetas, exámenes, diagnósticos).
    """
    try:
        # Verificar explícitamente que la API Key de Gemini esté disponible antes de invocar el servicio
        settings.get_validated_llm_api_key()
        return await LLMReportService.generate_clinical_summary(payload)
    except HTTPException:
        raise
    except RuntimeError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(e),
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al generar resumen clínico con IA: {str(e)}",
        )
