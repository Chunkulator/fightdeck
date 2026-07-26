from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://richard@localhost:5432/fightdeck_dev"
    session_cookie_name: str = "fd_dev_session"
    secret_key: str = "dev-only-secret-not-for-production"

    class Config:
        env_file = ".env"


settings = Settings()
