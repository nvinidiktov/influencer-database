from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Database
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/objects_foto"

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # OpenAI
    openai_api_key: str = ""

    # Image settings
    output_dir: str = "./output"
    max_candidates_per_establishment: int = 10
    images_per_establishment: int = 1  # 1 photo per establishment
    min_image_width: int = 1024
    min_image_height: int = 700
    min_aspect_ratio: float = 1.2
    max_aspect_ratio: float = 1.8
    max_image_filesize: int = 20 * 1024 * 1024  # 20MB
    min_image_filesize: int = 50 * 1024  # 50KB

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


settings = Settings()
