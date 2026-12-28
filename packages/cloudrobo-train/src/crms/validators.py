# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validation utilities for metrics configuration."""

import re
import logging
from typing import List, Optional, Any

try:
    from pydantic import VERSION
    PYDANTIC_V2 = VERSION.startswith('2')
except ImportError:
    PYDANTIC_V2 = False

if PYDANTIC_V2:
    from pydantic import BaseModel, Field, field_validator, model_validator
else:
    from pydantic import BaseModel, Field, validator as field_validator, root_validator

logger = logging.getLogger(__name__)

NAME_PATTERN = r'^[\u4e00-\u9fa5a-zA-Z0-9_-]{1,16}$'
DESC_PATTERN = r'^[\u4e00-\u9fa5a-zA-Z0-9_ -]{1,64}$'


def is_numeric(value: Any) -> bool:
    """Check if value is numeric.

    Args:
        value: Value to check

    Returns:
          True if value is numeric, False otherwise
    """
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, str):
        try:
            float(value)
            return True
        except ValueError:
            return False
    return False


if PYDANTIC_V2:
    class MetricConfig(BaseModel):
        """Metric configuration model (Pydantic v2).

        Attributes:
            name: Metric name (1-16 chars)
            x: X-axis name
            ys: Y-axis name list (at least 1)
            series: Series name list (optional, max 4)
            description: Metric description (max 64 chars)
            smooth: Whether to smooth the curve
            with_timestamp: Whether to include timestamp
        """
        name: str = Field(..., pattern=NAME_PATTERN)
        x: str = Field(..., pattern=NAME_PATTERN)
        ys: List[str] = Field(..., min_length=1)
        series: Optional[List[str]] = Field(None, max_length=4)
        description: str = ""
        smooth: bool = False
        with_timestamp: bool = False

        @field_validator('description')
        @classmethod
        def validate_description(cls, v: str) -> str:
            if v and len(v) > 64:
                raise ValueError(f'描述长度超过64: {len(v)}')
            if v and not re.fullmatch(DESC_PATTERN, v):
                raise ValueError(f'描述包含非法字符: {v}')
            return v

        @field_validator('name')
        @classmethod
        def validate_name_start(cls, v: str) -> str:
            if v[0].isdigit() or v.startswith('-'):
                raise ValueError(f'名称不能以数字或横线开头: {v}')
            return v

        @field_validator('ys', 'series')
        @classmethod
        def validate_name_list(cls, v: Optional[List[str]]) -> Optional[List[str]]:
            if v:
                for name in v:
                    if not isinstance(name, str):
                        raise ValueError(f'列表中的元素必须是字符串: {name}')
                    if not re.fullmatch(NAME_PATTERN, name):
                        raise ValueError(f'名称不符合规则: {name}')
            return v

        @model_validator(mode='after')
        def validate_series_ys_constraint(self) -> 'MetricConfig':
            if self.series and len(self.ys) != 1:
                raise ValueError(f'使用series时ys只能包含1个元素，当前: {len(self.ys)}')
            return self
else:
    class MetricConfig(BaseModel):
        """Metric configuration model (Pydantic v1).

        Attributes:
            name: Metric name (1-16 chars)
            x: X-axis name
            ys: Y-axis name list (at least 1)
            series: Series name list (optional, max 4)
            description: Metric description (max 64 chars)
            smooth: Whether to smooth the curve
            with_timestamp: Whether to include timestamp
        """
        name: str = Field(..., regex=NAME_PATTERN)
        x: str = Field(..., regex=NAME_PATTERN)
        ys: List[str] = Field(..., min_items=1)
        series: Optional[List[str]] = Field(None, max_items=4)
        description: str = ""
        smooth: bool = False
        with_timestamp: bool = False

        @field_validator('description')
        @classmethod
        def validate_description(cls, v: str) -> str:
            if v and len(v) > 64:
                raise ValueError(f'描述长度超过64: {len(v)}')
            if v and not re.fullmatch(DESC_PATTERN, v):
                raise ValueError(f'描述包含非法字符: {v}')
            return v

        @field_validator('name')
        @classmethod
        def validate_name_start(cls, v: str) -> str:
            if v[0].isdigit() or v.startswith('-'):
                raise ValueError(f'名称不能以数字或横线开头: {v}')
            return v

        @field_validator('ys', 'series')
        @classmethod
        def validate_name_list(cls, v: Optional[List[str]]) -> Optional[List[str]]:
            if v:
                for name in v:
                    if not isinstance(name, str):
                        raise ValueError(f'列表中的元素必须是字符串: {name}')
                    if not re.fullmatch(NAME_PATTERN, name):
                        raise ValueError(f'名称不符合规则: {name}')
            return v

        @root_validator()
        def validate_series_ys_constraint(cls, values: dict) -> dict:
            series = values.get('series')
            ys = values.get('ys')
            if series and len(ys) != 1:
                raise ValueError(f'使用series时ys只能包含1个元素，当前: {len(ys)}')
            return values
