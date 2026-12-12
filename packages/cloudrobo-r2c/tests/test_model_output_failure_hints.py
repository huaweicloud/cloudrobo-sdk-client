"""Failure-hint tests for model output deserialization and model_to_r2c mapping.

A model output that does not match the route's ``deserial_transform`` or the
``model_to_r2c`` rules must point at the model response, name the failing rule
and its reason, and quote either the model-output keys (source absent) or the
resolved source value (source transform failed) — never dump the whole output.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

_PKG_ROOT = Path(__file__).resolve().parents[1]
_SRC = _PKG_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
sys.meta_path = [f for f in sys.meta_path if "editable" not in type(f).__name__.lower()]

from cloudrobo_r2c.core.config_mapper import ConfigDrivenMapper, TransformSpec  # noqa: E402
from cloudrobo_r2c.inference.r2c_cloud_adapter import (  # noqa: E402
    R2CCloudAdapter,
    R2CCloudAdapterConfig,
)
from cloudrobo_r2c.translators.model_translator import ConfigurableModelTranslator  # noqa: E402


def _mapper(*rules):
    return ConfigDrivenMapper.from_rule_mappings(list(rules))


def _model_to_r2c(rules):
    return ConfigurableModelTranslator({"model_to_r2c": {"mappings": list(rules)}})


# ---------------------------------------------------------------------------
# Mapper: source missing from the model output -> report keys only
# ---------------------------------------------------------------------------


def test_missing_required_source_reports_rule_and_model_output_keys():
    mapper = _mapper({"target": "x", "source": "actions", "required": True})

    with pytest.raises(ValueError) as excinfo:
        mapper.map({"observation": {"a": 1}, "b": 2})

    message = str(excinfo.value)
    assert "Missing required source field 'actions'" in message
    assert "the convert rule is" in message
    # 只打印 key，不打印整个模型输出
    assert "the model output keys are ['observation', 'b']" in message
    assert "'a': 1" not in message


def test_missing_dotted_source_reports_lookup_breakpoint():
    mapper = _mapper({"target": "x", "source": "joint_states.position"})

    with pytest.raises(ValueError) as excinfo:
        mapper.map({"joint_states": {"names": ["left_arm_joint1"]}})

    message = str(excinfo.value)
    # 点路径查找：给出断点前缀与其子 key
    assert "looked up as a dotted path and breaks at 'joint_states'" in message
    assert "whose keys are ['names']" in message
    assert "the model output keys are ['joint_states']" in message


def test_missing_literal_source_mentions_use_lookup_dotted_false():
    mapper = _mapper({"target": "x", "source": "actions", "use_lookup_dotted": False})

    with pytest.raises(ValueError) as excinfo:
        mapper.map({"actions.out": 1})

    message = str(excinfo.value)
    assert "source 'actions' is a literal key (use_lookup_dotted=false)" in message
    assert "the model output keys are ['actions.out']" in message


# ---------------------------------------------------------------------------
# Mapper: source transform failure -> report the resolved source value
# ---------------------------------------------------------------------------


def test_transform_failure_reports_the_source_value():
    mapper = _mapper({"target": "x", "source": "a", "slice_start": 0, "slice_end": 1})

    with pytest.raises(ValueError) as excinfo:
        mapper.map({"a": 0.5})

    message = str(excinfo.value)
    assert "slice_start/slice_end can only be used with list/tuple values" in message
    assert "the source value is 0.5" in message


def test_transform_failure_summarises_an_ndarray_source():
    mapper = _mapper({"target": "x", "source": "a", "slice_start": 0, "slice_end": 1})

    with pytest.raises(ValueError) as excinfo:
        mapper.map({"a": np.arange(3)})

    assert "the source value is ndarray(shape=(3,), dtype=int64)" in str(excinfo.value)


def test_transform_failure_never_quotes_a_bytes_source():
    mapper = _mapper({"target": "x", "source": "a", "slice_start": 0, "slice_end": 1})

    with pytest.raises(ValueError) as excinfo:
        mapper.map({"a": b"\x00" * 5000})

    message = str(excinfo.value)
    assert "the source value is bytes(len=5000)" in message
    assert "\\x00" not in message


# ---------------------------------------------------------------------------
# model_to_r2c: point at the model response
# ---------------------------------------------------------------------------


def test_incomplete_action_fields_ask_to_check_the_model_response():
    translator = _model_to_r2c([{"target": "joint_states.position", "source": "actions"}])

    with pytest.raises(KeyError) as excinfo:
        translator.model_output_to_r2c({"observation": {"a": 1}})

    message = str(excinfo.value)
    assert "R2C action incomplete" in message
    assert "Please check the model response" in message
    # 缺字段也给出模型返回当前层级（此处为顶层）的 key
    assert (
        "actions for target 'joint_states.position': "
        "the model output keys are ['observation']" in message
    )


def test_incomplete_dotted_field_reports_keys_at_the_level_that_stops():
    translator = _model_to_r2c(
        [{"target": "joint_states.position", "source": "state.actions.wrong"}]
    )

    with pytest.raises(KeyError) as excinfo:
        translator.model_output_to_r2c({"state": {"joints": [0.1]}, "info": "r06"})

    message = str(excinfo.value)
    # 当前层级 = 点路径停止的那一层（state），不只给顶层 key
    assert "breaks at 'state'" in message
    assert "whose keys are ['joints']" in message
    assert "the model output keys are ['state', 'info']" in message


def test_rule_failure_keeps_rule_reason_value_and_asks_to_check_the_model():
    translator = _model_to_r2c(
        [{"target": "x", "source": "actions", "slice_start": 0, "slice_end": 1}]
    )

    with pytest.raises(ValueError) as excinfo:
        translator.model_output_to_r2c({"actions": 0.5})

    message = str(excinfo.value)
    assert "the convert rule is" in message
    assert "the source value is 0.5" in message
    assert "Please check the model response" in message


def test_non_mapping_model_output_asks_to_check_the_model_response():
    translator = _model_to_r2c([])

    with pytest.raises(ValueError) as excinfo:
        translator.model_output_to_r2c('{"actions": [0.1]}')

    message = str(excinfo.value)
    assert "Cannot convert the model output to a mapping (got str" in message
    assert "Please check the model response" in message


# ---------------------------------------------------------------------------
# Adapter: deserialization failure points at the model response
# ---------------------------------------------------------------------------


class _RouteConfig:
    def __init__(self, deserial_transform=None) -> None:
        self.name = "r"
        self.r2c_to_model = None
        self.model_to_r2c = None
        self.serial_transform = None
        self.deserial_transform = deserial_transform


class _EchoPolicy:
    def __init__(self, output) -> None:
        self.output = output

    def infer(self, payload):
        return self.output


class _Route:
    def __init__(self, policy_output, deserial_transform=None) -> None:
        self.config = _RouteConfig(deserial_transform)
        self.default_serial_transform = None
        self.default_deserial_transform = None
        self.policy_client = _EchoPolicy(policy_output)


class _Resolver:
    def __init__(self, route) -> None:
        self.active_route = route
        self.active_route_name = route.config.name

    def close(self) -> None:
        pass


class _Observation:
    def __init__(self, obs_id: int = 1) -> None:
        self.id = obs_id
        self.extensions = {}


def test_deserialization_failure_asks_to_check_the_model_response():
    # 典型现场场景：服务端返回 JSON 文本，而路由仍配置 msgpack，反序列化失败
    route = _Route(b"not-json", deserial_transform=[TransformSpec("json_unpack")])
    adapter = R2CCloudAdapter(
        session=SimpleNamespace(),
        config=R2CCloudAdapterConfig(),
        model_translator=ConfigurableModelTranslator({}),
        route_resolver=_Resolver(route),
    )

    with pytest.raises(ValueError) as excinfo:
        adapter.on_observations_routed(_Observation())

    message = str(excinfo.value)
    assert "Failed to deserialize the model output (bytes received)" in message
    assert "Please check the model response" in message
    assert "deserial_transform" in message
