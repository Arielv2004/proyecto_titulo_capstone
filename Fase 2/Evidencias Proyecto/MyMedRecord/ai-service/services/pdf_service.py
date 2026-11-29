import io
from pdfminer.high_level import extract_text
from services.ocr_service import OCRService

class PDFService:
    @staticmethod
    def extract_text_from_bytes(file_bytes: bytes) -> str:
        """Extrae texto nativo y usa OCR si el PDF solo contiene imágenes."""
        try:
            with io.BytesIO(file_bytes) as pdf_file:
                text = extract_text(pdf_file)
                if text.strip():
                    return text.strip()
            return PDFService.extract_scanned_pdf(file_bytes)
        except Exception as e:
            raise RuntimeError(f"Error al procesar PDF con pdfminer: {str(e)}")

    @staticmethod
    def extract_scanned_pdf(file_bytes: bytes) -> str:
        import pypdfium2 as pdfium
        document = pdfium.PdfDocument(file_bytes)
        try:
            if len(document) > 10:
                raise ValueError("El OCR de PDF escaneado admite hasta 10 páginas.")
            pages = []
            for index in range(len(document)):
                page = document[index]
                bitmap = None
                try:
                    images = [obj for obj in page.get_objects() if isinstance(obj, pdfium.PdfImage)]
                    if len(images) == 1:
                        # En un escaneo de una sola imagen, conservar sus píxeles originales.
                        bitmap = images[0].get_bitmap()
                    else:
                        width, height = page.get_size()
                        bitmap = page.render(scale=min(3.0, 3000 / max(width, height)))
                    image = OCRService.prepare_image(bitmap.to_pil())
                    output = io.BytesIO()
                    image.save(output, format="PNG")
                    pages.append(OCRService.extract_text_from_image_bytes(output.getvalue()))
                finally:
                    if bitmap is not None:
                        bitmap.close()
                    page.close()
            return "\n\n".join(pages).strip()
        finally:
            document.close()
