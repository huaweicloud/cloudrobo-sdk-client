# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Cloudrobo Training Metrics Summary.

This package provides tools for generating metrics visualization files
compatible with Cloudrobo training platform.

Features:
    - Support for single-line, double-line, and multi-series charts
    - Maximum 6 charts per summary
    - Automatic step increment
    - Optional smooth curves and timestamps
    - File handle caching for performance

Installation:
    pip install hw-dev-suite-toolkit[crms]

Example:
    >>> from crms import Summary
    >>>
    >>> # Create summary instance
    >>> summary = Summary()
    >>>
    >>> # Initialize single-line chart
    >>> summary.init(name="loss", x="steps", ys=["loss"], description="Training loss")
    >>>
    >>> # Add data points
    >>> for i in range(10):
    ...     summary.loss.add(values=[0.5 / (i + 1)])
    >>>
    >>> # Initialize double-line chart
    >>> summary.init(name="acc", x="steps", ys=["train_acc", "val_acc"])
    >>> summary.acc.add(values=[0.86, 0.78])
    >>>
    >>> # Initialize multi-series chart
    >>> summary.init(name="reward", x="steps", ys=["reward"], series=["s1", "s2", "s3"])
    >>> summary.reward.add(values=[22.09, 25.98, 21.02])

Data Format:
    - Metrics metadata: metrics.json
    - Chart data: {name}.csv (e.g., loss.csv, acc.csv)

Exceptions:
    - MetricsError: Base exception for all CRMS errors
    - MetricsFileCorruptedError: metrics.json is corrupted
    - MetricsIOError: File I/O operation failed
    - MetricsConfigError: Invalid configuration
"""

from .summary import Summary, MetricRecorder
from .exceptions import (
    MetricsError,
    MetricsFileCorruptedError,
    MetricsIOError,
    MetricsConfigError,
)

__all__ = [
    "Summary",
    "MetricRecorder",
    "MetricsError",
    "MetricsFileCorruptedError",
    "MetricsIOError",
    "MetricsConfigError",
]

__version__ = "0.1.0"
