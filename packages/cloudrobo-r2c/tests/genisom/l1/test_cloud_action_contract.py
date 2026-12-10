"""Offline check of cloud model output, R2C wire encoding, and the L1 edge mapping."""

from pathlib import Path
from unittest import TestCase, main
from unittest.mock import Mock, patch

from cloudrobo_r2c.cloudroboclient import load_yaml
from cloudrobo_r2c.common.models import Actions, Observations
from cloudrobo_r2c.inference.r2c_cloud_adapter import R2CCloudAdapter, R2CCloudAdapterConfig
from cloudrobo_r2c.robots.genisom.l1 import CONFIG_DIR
from cloudrobo_r2c.robots.robot_factory import AdapterRegistry
from cloudrobo_r2c.translators.translator_factory import DeviceTranslatorFactory

ROOT = Path(__file__).resolve().parents[3]
PRIMITIVE_FIELD = "genisom_l1_primitive"
TWIST_FIELD = "genisom_l1_twist"
REMOTE_FIELD = "genisom_l1_remote"
LOCAL_DEADLINE_FIELD = "genisom_l1_not_after_ns"


class CloudActionContractTests(TestCase):
    def test_sdk_model_output_reaches_l1_edge_with_current_observation_id(self):
        self.assertIn("genisom_l1", AdapterRegistry.available_types())

        cases = (
            (41, "primitive", PRIMITIVE_FIELD, "STRING", [], "sit_down"),
            (42, "twist", TWIST_FIELD, "FLOAT64", [4], [0.08, 0.0, 0.0, 0.25]),
            (
                43,
                "remote",
                REMOTE_FIELD,
                "FLOAT64",
                [19],
                [0.5, 0.0, 0.0, 0.0] + [0.0] * 14 + [0.25],
            ),
        )
        policy = Mock()
        policy.infer.side_effect = [{field: value} for _, field, _, _, _, value in cases]
        wire_payloads: list[bytes] = []
        session = Mock()

        def capture_wire(actions: Actions) -> None:
            wire_payloads.append(actions.to_protobuf().SerializeToString())

        session.publish_actions.side_effect = capture_wire
        with patch(
            "socket.socket", side_effect=AssertionError("Offline contract test opened a socket")
        ):
            cloud = R2CCloudAdapter(
                session=session,
                config=R2CCloudAdapterConfig(
                    cloud_config_path=str(CONFIG_DIR / "genisom_l1_cloud_mapping.yaml"),
                ),
                policy_client=policy,
            )
            self.addCleanup(cloud.close)
            edge = DeviceTranslatorFactory.create_device_translator(
                load_yaml(CONFIG_DIR / "genisom_l1.yaml")
            )
            for observation_id, field, extension_name, dtype, shape, expected in cases:
                with self.subTest(field=field):
                    joints = [float(observation_id)] * 12
                    observation = Observations.from_dict(
                        {
                            "id": observation_id,
                            "timestamp": 1_700_000_000_000 + observation_id,
                            "task": "offline_cloud_action_contract",
                            "joint_states": {"position": joints},
                        }
                    )
                    count_before = len(wire_payloads)
                    cloud.on_observations_routed(observation)
                    self.assertEqual(policy.infer.call_args.args[0], {"joint_position": joints})
                    self.assertEqual(len(wire_payloads), count_before + 1)
                    restored = Actions.from_protobuf(wire_payloads[-1])
                    self.assertEqual(restored.id, observation_id)
                    self.assertEqual(restored.chunk_size, 1)
                    self.assertEqual(set(restored.extensions), {extension_name})
                    self.assertNotIn(LOCAL_DEADLINE_FIELD, restored.extensions)
                    extension = restored.extensions[extension_name]
                    self.assertEqual((extension.dtype, extension.shape), (dtype, shape))

                    edge_command = edge.r2c_to_device(
                        {
                            "id": restored.id,
                            "timestamp": restored.timestamp,
                            "extensions": dict(restored.extensions),
                        }
                    )
                    self.assertEqual(set(edge_command), {field, "timestamp"})
                    self.assertEqual(edge_command["timestamp"], restored.timestamp)
                    actual = edge_command[field]
                    self.assertEqual(actual if dtype == "STRING" else actual.tolist(), expected)


if __name__ == "__main__":
    main(verbosity=2)
