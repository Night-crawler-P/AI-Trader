from fastapi import FastAPI

from .config import Settings


def create_app() -> FastAPI:
    settings = Settings()
    app = FastAPI(title="AI Paper Trading Backend")

    # Routers are added here in later milestones
    @app.get(f"{settings.api_prefix}/health")
    def health():
        return {
            "data": {
                "status": "ok",
                "service": "backend",
                "env": settings.app_env,
            }
        }

    return app


app = create_app()

