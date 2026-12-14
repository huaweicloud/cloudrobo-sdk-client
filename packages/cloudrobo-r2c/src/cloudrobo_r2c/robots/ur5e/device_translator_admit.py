"""UR5e observation translator that echoes the R2C observation ID."""

from __future__ import annotations

import logging
import time
from typing import Any

from cloudrobo_r2c.common.models.wrappers.observations import Observations
from cloudrobo_r2c.core.internal.helpers import next_global_observation_id, to_mapping
from cloudrobo_r2c.translators.device_translator import ConfigurableDeviceTranslator

logger = logging.getLogger(__name__)


class MinimalInferDeviceTranslator(ConfigurableDeviceTranslator):
    def device_to_r2c(self, raw_device_observation: Any):
        observation_id = next_global_observation_id()
        mapping = dict(to_mapping(raw_device_observation))
        mapping["__r2c_observation_id"] = observation_id

        if self._obs_mapper:
            incomplete = self._obs_mapper.check_completeness(mapping)
            if incomplete.get("required"):
                not_ready = incomplete["required"] + incomplete.get("optional", [])
                logger.warning(
                    "Observation incomplete - skipping tick. Not ready: %s",
                    ", ".join(not_ready),
                )
                return None

        observation_dict = {
            "timestamp": int(time.time() * 1000),
            "task": self._default_task,
            "id": observation_id,
        }
        mapped = self._obs_mapper.map(mapping) if self._obs_mapper else dict(mapping)
        observation_dict.update(mapped)
        return Observations.from_dict(observation_dict)
