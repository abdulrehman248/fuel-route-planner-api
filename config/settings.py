"""
Django settings for the fuel route planner.

Everything that is environment specific can be overridden with environment
variables, but sensible defaults let the project run locally with zero setup.
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def env_bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).lower() in {"1", "true", "yes", "on"}


SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY",
    "django-insecure-local-dev-only-change-me-in-production",
)
DEBUG = env_bool("DJANGO_DEBUG", True)
ALLOWED_HOSTS = os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "routing",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}

# File-based cache: survives server restarts, so repeated geocodes / routes
# never hit the free external APIs twice.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
        "LOCATION": os.environ.get("CACHE_DIR", str(BASE_DIR / ".cache")),
        "TIMEOUT": 60 * 60 * 24,  # 1 day default
        "OPTIONS": {"MAX_ENTRIES": 5000},
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"

# OpenStreetMap's tile servers require a Referer header from browsers
# (https://operations.osmfoundation.org/policies/tiles/). Django's default
# "same-origin" policy strips it from cross-site tile requests, which makes
# OSM answer with "Access blocked" tiles. Send just the origin instead.
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"]
    + (["rest_framework.renderers.BrowsableAPIRenderer"] if DEBUG else []),
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    "DEFAULT_AUTHENTICATION_CLASSES": [],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.AllowAny"],
    "UNAUTHENTICATED_USER": None,
    "EXCEPTION_HANDLER": "routing.exceptions.api_exception_handler",
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"simple": {"format": "%(asctime)s %(levelname)s %(name)s: %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "simple"}},
    "loggers": {"routing": {"handlers": ["console"], "level": os.environ.get("LOG_LEVEL", "INFO")}},
}

# ---------------------------------------------------------------------------
# Fuel route planner settings
# ---------------------------------------------------------------------------
FUEL_ROUTE = {
    # Vehicle assumptions from the brief.
    "VEHICLE_RANGE_MILES": float(os.environ.get("VEHICLE_RANGE_MILES", 500)),
    "VEHICLE_MPG": float(os.environ.get("VEHICLE_MPG", 10)),
    # Stations are located at their city's centroid (the CSV has no coordinates),
    # so a station counts as "on the route" if that point is within this distance.
    "MAX_OFF_ROUTE_MILES": float(os.environ.get("MAX_OFF_ROUTE_MILES", 10)),
    # Cost (USD) assigned to each fuel stop for its time and detour. The optimiser
    # minimises fuel cost + penalty x stops: 0 = the absolute cheapest plan,
    # which can include several tiny top-ups. Clients may override it per request.
    "FUEL_STOP_PENALTY_USD": float(os.environ.get("FUEL_STOP_PENALTY_USD", 5)),
    # Free, key-less OpenStreetMap services.
    "OSRM_BASE_URL": os.environ.get("OSRM_BASE_URL", "https://router.project-osrm.org"),
    "NOMINATIM_BASE_URL": os.environ.get("NOMINATIM_BASE_URL", "https://nominatim.openstreetmap.org"),
    # Nominatim's usage policy requires an identifying User-Agent.
    "HTTP_USER_AGENT": os.environ.get("HTTP_USER_AGENT", "fuel-route-planner/1.0 (Django demo app)"),
    "HTTP_TIMEOUT_SECONDS": float(os.environ.get("HTTP_TIMEOUT_SECONDS", 15)),
    # Cache lifetimes.
    "GEOCODE_CACHE_SECONDS": 60 * 60 * 24 * 30,
    "ROUTE_CACHE_SECONDS": 60 * 60 * 24 * 7,
    "PLAN_CACHE_SECONDS": 60 * 60,
    # Data files.
    "FUEL_PRICES_CSV": BASE_DIR / "data" / "fuel-prices-for-be-assessment.csv",
    "CITY_COORDINATES_CSV": BASE_DIR / "data" / "city_coordinates.csv",
    "US_PLACES_CSV": BASE_DIR / "data" / "us_places.csv",
}
