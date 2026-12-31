"""FastAPI application setup and configuration."""

import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from src import __version__
from src.api import webhook_router
from src.api.webhooks import verify_api_key
from src.config import settings

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager.

    Args:
        app: FastAPI application instance
    """
    # Startup
    logger.info("Starting application...")
    settings.ensure_audio_cache_dir()
    logger.info(f"Audio cache directory: {settings.audio_cache_dir}")

    # Start notification queue worker
    from src.api.webhooks import notification

    notification.start_worker()
    logger.info("Notification queue worker started")
    notification.start_keepalive()

    yield

    # Shutdown
    logger.info("Shutting down application...")
    # Clean up notification service resources
    await notification.cleanup()
    logger.info("Cleanup complete")


def health_report() -> dict[str, str | None]:
    """Process and Xiaomi login state, as the health endpoints report it."""
    from src.api.webhooks import notification

    speaker_status = notification.speaker.status()
    degraded = speaker_status["xiaomi_login"] == "failed"
    return {"status": "degraded" if degraded else "healthy", **speaker_status}


def readiness_response() -> JSONResponse:
    """The health report, answered with 503 once a Xiaomi login failed."""
    report = health_report()
    return JSONResponse(report, status_code=503 if report["status"] == "degraded" else 200)


def create_app() -> FastAPI:
    """Create and configure FastAPI application.

    Returns:
        Configured FastAPI application
    """
    app = FastAPI(
        title="Xiaomi Speaker Notification Service",
        description="GitHub notification system for Xiaomi speaker using MiService and Edge TTS",
        version=__version__,
        lifespan=lifespan,
    )

    # Add CORS middleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],  # Allow all origins for webhooks
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Register routers
    app.include_router(webhook_router)

    # Health check endpoint
    @app.get("/health")
    async def health_check():
        """Health check endpoint.

        Always answers 200 while the process is up: it backs the container
        health check, and the tunnel in docker-compose.yml waits on that, so a
        Xiaomi login problem must not keep the tunnel from starting. The login
        state is reported in the body instead ("degraded" once a login failed);
        /health/ready turns it into a status code.
        """
        return health_report()

    @app.get("/health/ready")
    async def readiness_check():
        """Same report as /health, answered with 503 once a Xiaomi login failed.

        For monitors that only look at the status code. The container health
        check must stay on /health.
        """
        return readiness_response()

    @app.post("/login/check")
    async def login_check(_: str = Depends(verify_api_key)):
        """Check the Xiaomi login now instead of at the next scheduled check.

        The QR login calls this after storing new credentials: it runs in
        another process, so this is how the running service hears about them.
        Answers like /health/ready.
        """
        from src.api.webhooks import notification

        await notification.speaker.ensure_ready()
        return readiness_response()

    # Root endpoint
    @app.get("/")
    async def root():
        """Root endpoint with service information."""
        return {
            "service": "Xiaomi Speaker Notification Service",
            "version": __version__,
            "endpoints": {
                "health": "/health",
                "readiness": "/health/ready",
                "login_check": "/login/check",
                "github_webhook": "/webhook/github",
                "custom_notification": "/webhook/custom",
            },
        }

    return app


# Create application instance
app = create_app()
