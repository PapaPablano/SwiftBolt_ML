"""
FastAPI server for ML endpoints.
Exposes ML Python scripts as REST APIs for Supabase Edge Functions.
"""

import hmac
import logging
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from api.routers import (
    backtest,
    forecast_charts_realtime,
    forecast_quality,
    futures,
    greeks_surface,
    model_training,
    multi_leg,
    news_sentiment,
    options,
    portfolio,
    ranking,
    stress_test,
    support_resistance,
    technical_indicators,
    volatility_surface,
    walk_forward,
)
from api.routers.binary_forecast import router as binary_forecast_router

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


async def verify_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    """Enforce shared API key when FASTAPI_API_KEY is configured."""
    expected_key = os.getenv("FASTAPI_API_KEY", "").strip()
    if not expected_key:
        return
    if not x_api_key or not hmac.compare_digest(x_api_key, expected_key):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _get_allowed_origins() -> list[str]:
    """Resolve explicit CORS origin allowlist from ALLOWED_ORIGINS env var."""
    raw = os.getenv("ALLOWED_ORIGINS", "")
    if raw.strip():
        return [o.strip() for o in raw.split(",") if o.strip() and o.strip() != "*"]
    return [
        "http://localhost:3000",
        "http://localhost:5173",
        "http://localhost:8080",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
    ]


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager for startup/shutdown events."""
    if not os.getenv("FASTAPI_API_KEY", "").strip():
        logger.warning(
            "FASTAPI_API_KEY is not set; /api/v1 endpoints are running without API-key auth"
        )
    logger.info("Starting FastAPI server...")
    yield
    logger.info("Shutting down FastAPI server...")


# Create FastAPI app
app = FastAPI(
    title="SwiftBolt ML API",
    description="REST API for ML-powered trading analysis",
    version="1.0.0",
    lifespan=lifespan,
)

# Configure CORS with explicit origin allowlist (never '*' with allow_credentials=True)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_get_allowed_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Requested-With"],
)

_auth_deps = [Depends(verify_api_key)]

# Include routers
app.include_router(
    technical_indicators.router,
    prefix="/api/v1",
    tags=["Technical Indicators"],
    dependencies=_auth_deps,
)
app.include_router(
    news_sentiment.router,
    prefix="/api/v1",
    tags=["News Sentiment"],
    dependencies=_auth_deps,
)
app.include_router(
    support_resistance.router,
    prefix="/api/v1",
    tags=["Support & Resistance"],
    dependencies=_auth_deps,
)
app.include_router(
    futures.router,
    prefix="/api/v1",
    tags=["Futures (Yahoo Finance)"],
    dependencies=_auth_deps,
)
app.include_router(
    backtest.router,
    prefix="/api/v1",
    tags=["Backtesting"],
    dependencies=_auth_deps,
)
app.include_router(
    walk_forward.router,
    prefix="/api/v1",
    tags=["Walk-Forward Optimization"],
    dependencies=_auth_deps,
)
app.include_router(
    portfolio.router,
    prefix="/api/v1",
    tags=["Portfolio Optimization"],
    dependencies=_auth_deps,
)
app.include_router(
    stress_test.router,
    prefix="/api/v1",
    tags=["Stress Testing"],
    dependencies=_auth_deps,
)
app.include_router(
    model_training.router,
    prefix="/api/v1",
    tags=["Model Training"],
    dependencies=_auth_deps,
)
app.include_router(
    forecast_quality.router,
    prefix="/api/v1",
    tags=["Forecast Quality"],
    dependencies=_auth_deps,
)
app.include_router(
    binary_forecast_router,
    prefix="/api/v1/forecast",
    tags=["Forecast"],
    dependencies=_auth_deps,
)
app.include_router(
    greeks_surface.router,
    prefix="/api/v1",
    tags=["Options Greeks"],
    dependencies=_auth_deps,
)
app.include_router(
    options.router,
    prefix="/api/v1",
    tags=["Options Chain & Quotes"],
    dependencies=_auth_deps,
)
app.include_router(
    ranking.router,
    prefix="/api/v1",
    tags=["Options Ranking"],
    dependencies=_auth_deps,
)
app.include_router(
    multi_leg.router,
    prefix="/api/v1",
    tags=["Multi-Leg Strategies"],
    dependencies=_auth_deps,
)
app.include_router(
    volatility_surface.router,
    prefix="/api/v1",
    tags=["Volatility Surfaces"],
    dependencies=_auth_deps,
)
app.include_router(
    forecast_charts_realtime.router,
    prefix="/api/v1",
    tags=["Real-time Charts"],
    dependencies=_auth_deps,
)


@app.get("/")
async def root():
    """Root endpoint."""
    return {
        "name": "SwiftBolt ML API",
        "version": "1.0.0",
        "status": "running",
    }


@app.get("/health")
@app.head("/health")
async def health_check():
    """Health check endpoint (supports GET and HEAD)."""
    return {"status": "healthy"}


@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    """Global exception handler."""
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"error": "Internal server error"},
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
