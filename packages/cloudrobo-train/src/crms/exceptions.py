# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Custom exceptions for CRMS module."""


class MetricsError(Exception):
    """Base exception for CRMS module. All CRMS-specific exceptions inherit from this class."""
    pass


class MetricsFileCorruptedError(MetricsError):
    """Raised when a metrics.json file is corrupted.

    Attributes:
        file_path: Path to the corrupted file
        original_error: The original exception that caused the corruption
    """

    def __init__(self, file_path: str, original_error: Exception) -> None:
        self.file_path = file_path
        self.original_error = original_error
        self.__cause__ = original_error
        super().__init__(
            f"metrics.json file corrupted: {file_path}\n"
            f"Caused by: {original_error}\n"
            f"Suggestion: Delete the corrupted file or manually fix it, then retry"
        )


class MetricsIOError(MetricsError):
    """Raised when file I/O operation fails.

    This includes:
        - Permission errors when creating/accessing files
        - Disk full errors
        - Other OS-level I/O errors
    """
    pass


class MetricsConfigError(MetricsError):
    """Raised when metrics configuration is invalid.

    This includes:
        - Invalid name format
        - Duplicate metric names
        - Invalid parameter combinations
    """
    pass
