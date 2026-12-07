"""Etimad AI Tender Monitoring.

Monitors supplier tenders on the Etimad platform (tenders.etimad.sa) using a
session created by a *manual* login, filters them with Arabic/English keywords,
fetches details and attachments for matches, and stores everything in SQLite.
"""

__version__ = "0.1.0"
