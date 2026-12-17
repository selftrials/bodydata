"""selftrials file importers: each returns an ImportResult of validated tables in the four canonical shapes."""

from .activity_files import import_activity_files
from .apple import import_apple
from .common import ImportResult, ParquetSink
from .fhir import import_fhir
from .garmin import import_garmin
from .generic_csv import CsvMapping, import_csv
from .known_files import KNOWN
from .labreport import import_labreport
from .mirobody import import_mirobody
from .oura import import_oura
from .whoop import import_whoop

# A known file (`KNOWN`), a FHIR record, an activity file or a Mirobody export (`ZONED`) also takes `tz`, the member's
# zone for times written without one.
IMPORTERS = {"apple": import_apple, "oura": import_oura, "whoop": import_whoop, "garmin": import_garmin,
             "labreport": import_labreport, "fhir": import_fhir, "activity_files": import_activity_files,
             "mirobody": import_mirobody, **KNOWN}
ZONED = {*KNOWN, "fhir", "activity_files", "mirobody"}

__all__ = [
    "IMPORTERS", "KNOWN", "ZONED", "CsvMapping", "ImportResult", "ParquetSink",
    "import_activity_files", "import_apple", "import_csv", "import_fhir", "import_garmin", "import_labreport",
    "import_mirobody", "import_oura", "import_whoop",
]
