"""Reports: classes that declare parameters, a query and columns, and answer with `ReportData`.

A report is a read-only action (see `Report`), so the doors serve it, its policy applies and its
query is scoped to the caller's organization like any other. It needs the `reports` feature.
"""

from bast.models.aggregate import Avg, Count, Day, Max, Min, Month, Sum, Year
from bast.reports.report import Report
from bast.reports.shape import Column, ColumnOut, ColumnType, ReportData, Series, SeriesOut

__all__ = [
    "Avg",
    "Column",
    "ColumnOut",
    "ColumnType",
    "Count",
    "Day",
    "Max",
    "Min",
    "Month",
    "Report",
    "ReportData",
    "Series",
    "SeriesOut",
    "Sum",
    "Year",
]
