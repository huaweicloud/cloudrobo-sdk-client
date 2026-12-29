import json
from types import SimpleNamespace

import pytest

import crms.summary as summary_module
from crms import (
    MetricRecorder,
    MetricsConfigError,
    MetricsFileCorruptedError,
    MetricsIOError,
    Summary,
)
from crms.exceptions import MetricsError
from crms.validators import MetricConfig, is_numeric


@pytest.fixture
def make_summary(tmp_path):
    created = []

    def _make(**kwargs):
        summary = Summary(log_dir=str(tmp_path), **kwargs)
        created.append(summary)
        return summary

    yield _make

    for summary in created:
        summary.close_all_writers()


class TestMetricConfig:
    def test_valid_single_and_multi_series_config(self):
        single = MetricConfig(name="loss", x="steps", ys=["loss"])
        assert single.name == "loss"
        assert single.x == "steps"
        assert single.ys == ["loss"]
        assert single.series is None
        assert single.description == ""
        assert single.smooth is False
        assert single.with_timestamp is False

        multi = MetricConfig(
            name="reward",
            x="steps",
            ys=["reward"],
            series=["s1", "s2"],
        )
        assert multi.series == ["s1", "s2"]

    def test_series_allows_more_than_zero_and_at_most_four(self):
        # Two series is the documented example and must be accepted.
        config = MetricConfig(
            name="reward",
            x="steps",
            ys=["reward"],
            series=["s1", "s2"],
        )
        assert config.series == ["s1", "s2"]

        with pytest.raises(ValueError):
            MetricConfig(
                name="reward",
                x="steps",
                ys=["reward"],
                series=["s1", "s2", "s3", "s4", "s5"],
            )

    @pytest.mark.parametrize("x", ["steps", "x_axis", "迭代步数"])
    def test_x_axis_uses_name_pattern(self, x):
        config = MetricConfig(name="loss", x=x, ys=["loss"])
        assert config.x == x

    @pytest.mark.parametrize("x", ["step count", "a" * 17, "x/axis"])
    def test_x_axis_rejects_invalid_names(self, x):
        with pytest.raises(ValueError):
            MetricConfig(name="loss", x=x, ys=["loss"])

    def test_rejects_invalid_name_and_description(self):
        with pytest.raises(ValueError):
            MetricConfig(name="1loss", x="steps", ys=["loss"])
        with pytest.raises(ValueError):
            MetricConfig(name="-loss", x="steps", ys=["loss"])
        with pytest.raises(ValueError):
            MetricConfig(name="bad name", x="steps", ys=["loss"])
        with pytest.raises(ValueError):
            MetricConfig(
                name="loss",
                x="steps",
                ys=["loss"],
                description="d" * 65,
            )

    def test_requires_at_least_one_y(self):
        with pytest.raises(ValueError):
            MetricConfig(name="loss", x="steps", ys=[])

    def test_series_requires_single_y(self):
        with pytest.raises(ValueError):
            MetricConfig(
                name="reward",
                x="steps",
                ys=["reward_a", "reward_b"],
                series=["s1", "s2"],
            )

    def test_is_numeric(self):
        assert is_numeric(1)
        assert is_numeric(1.5)
        assert is_numeric("2.5")
        assert not is_numeric("abc")
        assert not is_numeric(None)
        assert not is_numeric([1])


class TestSummaryCore:
    def test_add_auto_step_rounds_and_writes_parquet(self, make_summary, tmp_path):
        summary = make_summary()

        summary.init(name="loss", x="steps", ys=["loss"])
        summary.loss.add(values=[0.5])
        summary.loss.add(values=[0.25])
        summary.loss.add(values=[1 / 6])

        lines = (tmp_path / "loss.csv").read_text(encoding="utf-8").splitlines()
        assert lines == ["1,0.5", "2,0.25", "3,0.1667"]

        # Refresh explicitly because add() throttles parquet rewrites.
        summary.refresh("loss")
        table = summary.read_parquet()
        assert table is not None
        assert table.column_names == ["steps", "loss"]
        assert table.column("steps").to_pylist() == [1, 2, 3]
        assert table.column("loss").to_pylist() == pytest.approx(
            [0.5, 0.25, 0.1667]
        )

    def test_init_writes_metrics_json_and_duplicate_name_fails(
        self, make_summary, tmp_path
    ):
        summary = make_summary()

        summary.init(
            name="acc",
            x="steps",
            ys=["train_acc", "val_acc"],
            description="accuracy",
            smooth=True,
        )

        meta_file = tmp_path / "metrics.json"
        assert meta_file.exists()
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        assert meta["metas"] == [
            {
                "name": "acc",
                "x": "steps",
                "ys": ["train_acc", "val_acc"],
                "series": None,
                "description": "accuracy",
                "smooth": "true",
                "with_timestamp": "false",
            }
        ]

        with pytest.raises(MetricsConfigError):
            summary.init(name="acc", x="steps", ys=["train_acc", "val_acc"])

    def test_add_explicit_step_and_multi_y_values(self, make_summary, tmp_path):
        summary = make_summary()
        summary.init(name="acc", x="steps", ys=["train_acc", "val_acc"])

        summary.acc.add(values=[0.86, 0.78], step=10)
        summary.acc.add(values=[0.9, 0.8], step=20)

        lines = (tmp_path / "acc.csv").read_text(encoding="utf-8").splitlines()
        assert lines == ["10,0.86,0.78", "20,0.9,0.8"]

    def test_series_chart_accepts_short_series_list(self, make_summary):
        summary = make_summary()
        summary.init(
            name="reward",
            x="steps",
            ys=["reward"],
            series=["s1", "s2"],
        )
        summary.reward.add(values=[22.09, 25.98])

        info = summary.get_metric_info("reward")
        assert info is not None
        assert info["value_num"] == 2

    def test_add_skips_invalid_inputs(self, make_summary, tmp_path):
        summary = make_summary()
        summary.init(name="loss", x="steps", ys=["loss"])

        summary.loss.add(values=[0.5])
        summary.loss.add(values="not-a-list")
        summary.loss.add(values=["not-a-number"])
        summary.loss.add(values=[0.1, 0.2])

        lines = (tmp_path / "loss.csv").read_text(encoding="utf-8").splitlines()
        assert lines == ["1,0.5"]
        assert summary.read_parquet_rows("loss") == [[1, 0.5]]

    def test_invalid_config_raises_metrics_config_error(self, make_summary):
        summary = make_summary()
        with pytest.raises(MetricsConfigError):
            summary.init(name="1bad", x="steps", ys=["loss"])
        with pytest.raises(MetricsConfigError):
            summary.init(name="loss", x="bad axis", ys=["loss"])

    def test_corrupted_metrics_json_raises_specific_error(self, make_summary, tmp_path):
        (tmp_path / "metrics.json").write_text("{not valid json", encoding="utf-8")
        summary = make_summary(del_metrics=False)

        with pytest.raises(MetricsFileCorruptedError) as exc_info:
            summary.init(name="loss", x="steps", ys=["loss"])

        assert isinstance(exc_info.value, MetricsError)
        assert exc_info.value.file_path == str(tmp_path / "metrics.json")

    def test_max_six_charts_and_failed_recorder_is_noop(
        self, make_summary, tmp_path
    ):
        summary = make_summary()
        for index in range(6):
            summary.init(name=f"m{index}", x="steps", ys=[f"y{index}"])

        assert summary.chart_num == 6

        summary.init(name="m6", x="steps", ys=["y6"])
        assert summary.chart_num == 6
        assert isinstance(summary.m6, MetricRecorder)

        # Writing to a failed metric must not raise or create a file.
        summary.m6.add(values=[1.0])
        assert not (tmp_path / "m6.csv").exists()

    def test_metrics_io_error_for_invalid_parquet_interval(self, make_summary):
        with pytest.raises(ValueError):
            make_summary(parquet_refresh_interval=0)

    def test_unknown_metric_attribute_raises(self, make_summary):
        summary = make_summary()
        with pytest.raises(AttributeError):
            _ = summary.missing

    def test_parquet_refresh_is_throttled(self, make_summary, monkeypatch):
        clock = SimpleNamespace(value=100.0)
        monkeypatch.setattr(
            summary_module,
            "time",
            SimpleNamespace(monotonic=lambda: clock.value),
        )

        summary = make_summary(parquet_refresh_interval=30.0)
        summary.init(name="loss", x="steps", ys=["loss"])
        refreshed = []
        monkeypatch.setattr(summary, "refresh", lambda name: refreshed.append(name))

        # First point must refresh (previously failed with None - float).
        summary.loss.add(values=[0.5])
        clock.value = 101.0
        summary.loss.add(values=[0.4])
        clock.value = 132.0
        summary.loss.add(values=[0.3])

        assert refreshed == ["loss", "loss"]


class TestSummaryParquet:
    def test_write_parquet_full_flattens_rows_and_keeps_meta(
        self, make_summary
    ):
        summary = make_summary()
        summary.init(name="loss", x="steps", ys=["loss"])
        summary.init(name="acc", x="steps", ys=["train_acc", "val_acc"])

        summary.write_parquet_full([0.7, 0.8], step=5)
        summary.flush_parquet()

        table = summary.read_parquet("acc")
        assert table is not None
        assert table.column_names == ["steps", "train_acc", "val_acc"]
        assert table.to_pydict() == {
            "steps": [5],
            "train_acc": [0.7],
            "val_acc": [0.8],
        }

    def test_write_parquet_full_appends_rows(self, make_summary):
        summary = make_summary()
        summary.init(name="loss", x="steps", ys=["loss"])

        summary.write_parquet_full([0.5], step=1)
        summary.write_parquet_full([0.25], step=2)
        summary.flush_parquet()

        assert summary.read_parquet_rows() == [[1, 0.5], [2, 0.25]]

    def test_read_parquet_rows_limit_returns_last_n_rows(self, make_summary):
        summary = make_summary()
        summary.init(name="loss", x="steps", ys=["loss"])
        for step, value in [(1, 0.5), (2, 0.4), (3, 0.3)]:
            summary.loss.add(values=[value], step=step)

        summary.refresh("loss")
        rows = summary.read_parquet_rows("loss", limit=2)
        assert len(rows) == 2
        assert [row[0] for row in rows] == [2, 3]

    def test_read_parquet_accepts_default_name_and_missing_file(
        self, make_summary
    ):
        summary = make_summary()
        assert summary.read_parquet() is None
        assert summary.read_parquet("missing") is None
        assert summary.read_parquet_rows() == []

        summary.init(name="loss", x="steps", ys=["loss"])
        summary.loss.add(values=[0.5])

        table = summary.read_parquet()
        assert table is not None
        assert table.column_names == ["steps", "loss"]

    def test_transfer_loss_reloads_meta_and_refreshes(self, make_summary):
        summary = make_summary()
        summary.init(name="loss", x="steps", ys=["loss"])
        summary.loss.add(values=[0.5])

        summary.transfer_loss()

        assert "loss" in summary._meta_info
        assert "loss.csv" in summary.metric_tracker


class TestSummaryHelpers:
    def test_round_floats_in_text_preserves_integers(self):
        assert Summary.round_floats_in_text("10000,0.123456") == "10000,0.1235"
        assert Summary.round_floats_in_text("1,0.5") == "1,0.5"

    def test_sanitize_csv_value(self):
        assert Summary._sanitize_csv_value(None) == ""
        assert Summary._sanitize_csv_value("") == ""
        assert Summary._sanitize_csv_value("=SUM(A1)") == "'=SUM(A1)"
        assert Summary._sanitize_csv_value("-1.5") == "-1.5"
        assert Summary._sanitize_csv_value("normal") == "normal"

    def test_signed_numbers_survive_csv_escaping(self, make_summary):
        summary = make_summary()
        summary.init(name="loss", x="steps", ys=["loss"])
        values = [-0.5, -5, -1e-05, -12350.0, -1.5e20, float("-inf"), "-3e-07", "+1.5"]
        for value in values:
            summary.loss.add(values=[value])

        summary.refresh("loss")
        rows = summary.read_parquet_rows("loss")
        assert [row[1] for row in rows] == [float(v) for v in values]

    def test_formula_cells_are_escaped(self, make_summary, tmp_path):
        summary = make_summary()
        summary.init(name="loss", x="steps", ys=["loss"])
        # The step is not validated by add(), and a comma in it starts a new cell.
        summary.loss.add(step="1,=1+1", values=[0.5])
        summary.loss.add(step="=1+1", values=[0.5])

        lines = (tmp_path / "loss.csv").read_text(encoding="utf-8").splitlines()
        assert lines == ["1,'=1+1,0.5", "'=1+1,0.5"]

    def test_close_all_writers_closes_cached_handles(self, make_summary):
        summary = make_summary()
        summary.init(name="loss", x="steps", ys=["loss"])
        summary.loss.add(values=[0.5])
        assert summary._file_handles

        summary.close_all_writers()
        assert summary._file_handles == {}


class TestExceptions:
    def test_metrics_file_corrupted_error_keeps_context(self):
        cause = ValueError("bad json")
        error = MetricsFileCorruptedError("metrics.json", cause)

        assert error.file_path == "metrics.json"
        assert error.original_error is cause
        assert error.__cause__ is cause
        assert "metrics.json" in str(error)

    def test_metrics_io_and_config_errors_are_metrics_errors(self):
        assert issubclass(MetricsIOError, MetricsError)
        assert issubclass(MetricsConfigError, MetricsError)
