from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent
_INVALID_API_KEYS = {"", "tu_api_key_de_llm_aqui"}


class Settings(BaseSettings):
    PROJECT_NAME: str = "MyMedRecord AI Service"
    VERSION: str = "1.0.0"
    API_V1_STR: str = "/api/v1"
    PORT: int = 8000
    HOST: str = "0.0.0.0"

    # Restringir CORS solo para backend-core (aislamiento)
    BACKEND_CORE_ORIGIN: str = "http://localhost:5000"

    # LLM Settings (cargados desde ai-service/.env o variables de entorno)
    LLM_PROVIDER: str = "gemini"
    LLM_API_KEY: str = ""
    LLM_MODEL: str = "gemini-3.5-flash-lite"

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    def get_validated_llm_api_key(self) -> str:
        """Valida y retorna LLM_API_KEY desde settings; lanza un error claro si falta."""
        api_key = (self.LLM_API_KEY or "").strip()
        if api_key in _INVALID_API_KEYS:
            raise RuntimeError(
                "LLM_API_KEY no está configurada o conserva el valor de ejemplo. "
                f"Define LLM_API_KEY en '{BASE_DIR / '.env'}' antes de ejecutar el servicio de IA."
            )
        return api_key


settings = Settings()
