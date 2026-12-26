"""DemoMed Healthcare API client and patient risk scoring engine."""

from .client import (
    ApiError,
    DemoMedClient,
    HttpResponse,
    HttpTransport,
    PatientsPage,
    TransportError,
    UrllibTransport,
)
from .config import PACKAGE_VERSION, Settings, load_dotenv, load_settings
from .models import (
    AlertLists,
    FieldScore,
    PatientAssessment,
    RiskSummary,
    SubmissionResult,
)
from .scoring import (
    assess_patient,
    assess_patients,
    score_age,
    score_blood_pressure,
    score_temperature,
)

__version__ = PACKAGE_VERSION

__all__ = [
    "AlertLists",
    "ApiError",
    "DemoMedClient",
    "FieldScore",
    "HttpResponse",
    "HttpTransport",
    "PatientAssessment",
    "PatientsPage",
    "RiskSummary",
    "Settings",
    "SubmissionResult",
    "TransportError",
    "UrllibTransport",
    "__version__",
    "assess_patient",
    "assess_patients",
    "load_dotenv",
    "load_settings",
    "score_age",
    "score_blood_pressure",
    "score_temperature",
]
