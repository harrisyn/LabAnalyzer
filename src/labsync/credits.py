"""Who made LabSync and the terms it is shared under (shown in About and ``--version``).

Keep this in step with NOTICE and LICENSE.md at the top of the repository.
"""

ORGANISATION = "Technote Consult"
AUTHOR = "Harrison Hammond"
CONTACT = "hello@technoteconsult.com"
COPYRIGHT = f"Copyright (c) 2025-2026 {ORGANISATION}"
LICENSE = "PolyForm Noncommercial License 1.0.0"
LICENSE_URL = "https://polyformproject.org/licenses/noncommercial/1.0.0"
PROJECT_URL = "https://github.com/harrisyn/LabAnalyzer"


def summary() -> str:
    """The credit and license lines, several lines of plain text."""
    return (f"{COPYRIGHT}\n"
            f"Author: {AUTHOR}\n\n"
            f"Free for noncommercial use under the {LICENSE}.\n"
            f"Commercial use, including embedding LabSync in another product,\n"
            f"needs written consent from {ORGANISATION}: {CONTACT}")
