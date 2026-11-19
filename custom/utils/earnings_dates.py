"""
Quarterly earnings release dates per symbol, from the filing dates of each company's 8-K Item 2.02
(Results of Operations) on SEC EDGAR, https://data.sec.gov/submissions/CIK<cik>.json. Every release
listed here was accepted after the close, so the first session after it is the earnings open. Add each
new quarter by hand.
"""

EARNINGS_DATES = {
    # CIK 0001018724. Accepted 16:05-16:27 ET.
    "AMZN": [
        "2022-02-03",
        "2022-04-28",
        "2022-07-28",
        "2022-10-27",
        "2023-02-02",
        "2023-04-27",
        "2023-08-03",
        "2023-10-26",
        "2024-02-01",
        "2024-04-30",
        "2024-08-01",
        "2024-10-31",
        "2025-02-06",
        "2025-05-01",
        "2025-07-31",
        "2025-10-30",
        "2026-02-05",
        "2026-04-29",
        "2026-07-30",
        "2026-10-29",
    ],
    # CIK 0000320193. Accepted 16:30 ET.
    "AAPL": [
        "2022-01-27",
        "2022-04-28",
        "2022-07-28",
        "2022-10-27",
        "2023-02-02",
        "2023-05-04",
        "2023-08-03",
        "2023-11-02",
        "2024-02-01",
        "2024-05-02",
        "2024-08-01",
        "2024-10-31",
        "2025-01-30",
        "2025-05-01",
        "2025-07-31",
        "2025-10-30",
        "2026-01-29",
        "2026-04-30",
        "2026-07-30",
        "2026-11-02",
    ],
    # CIK 0001652044 (Alphabet, GOOG and GOOGL). Accepted 16:01 ET. Leaves out the Item 2.02 8-K of
    # 2023-04-20, which recast segment results ahead of the Q1 release and was not an earnings release.
    "GOOG": [
        "2022-02-01",
        "2022-04-26",
        "2022-07-26",
        "2022-10-25",
        "2023-02-02",
        "2023-04-25",
        "2023-07-25",
        "2023-10-24",
        "2024-01-30",
        "2024-04-25",
        "2024-07-23",
        "2024-10-29",
        "2025-02-04",
        "2025-04-24",
        "2025-07-23",
        "2025-10-29",
        "2026-02-04",
        "2026-04-29",
        "2026-07-22",
        "2026-10-28",
    ],
}
