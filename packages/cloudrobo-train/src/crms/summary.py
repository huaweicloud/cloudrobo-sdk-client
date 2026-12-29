# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Training metrics summary for Cloudrobo platform."""

import os
import json
import logging
import tempfile
import atexit
import re
import time
from pathlib import Path
from typing import List, Optional, Dict, Any, IO
from os import path as osp

import pyarrow as pa
import pyarrow.parquet as pq
from defusedcsv import csv
from pydantic import ValidationError

from .validators import MetricConfig, is_numeric
from .exceptions import (
    MetricsFileCorruptedError,
    MetricsIOError,
    MetricsConfigError,
)

logger = logging.getLogger(__name__)


class MetricRecorder:
    """Record for a single metrics.

    Args:
        summary: Parent Summary instance
        metric_name: Name of the metric
        failed: Whether the metric initialization failed
    """

    def __init__(self, summary: 'Summary', metric_name: str, failed: bool = False) -> None:
        self.summary = summary
        self.metric_name = metric_name
        self.failed = failed

    def add(self, values: List[float], step: Optional[int] = None) -> None:
        """Add data point to metric.

        Args:
            values: List of values to add
            step: Step number (auto-incremented if None)
        """
        if self.failed:
            return

        if not isinstance(values, list):
            logger.warning(f"values 必须是列表，实际类型: {type(values)}")
            return

        if not all(is_numeric(v) for v in values):
            logger.warning(f"values {values} 存在非数字字符， 跳过此数据点")
            return

        info = self.summary.get_metric_info(self.metric_name)
        if info is None:
            logger.error(f"指标 {self.metric_name} 未找到配置")
            return

        if len(values) != info['value_num']:
            logger.warning(
                f"期望 {info['value_num']} 个值，实际 {len(values)} 个，跳过此数据点"
            )
            return

        if step is None:
            step = self._get_next_step(info['file_path'])

        try:
            self._write_data(info['file_path'], step, values)
        except MetricsIOError as e:
            logger.error(f"写入数据失败 {self.metric_name}: {e}")
            return

        # 时间节流全量重写 parquet（前端实时观测读 parquet，距上次刷新至少间隔 N 秒）。
        # 时间戳存于 Summary 级指标配置：__getattr__ 每次访问都新建 MetricRecorder，
        # 实例级状态无法跨调用累计，故按指标名在共享的 _metrics 配置上记录。
        now = time.monotonic()
        last = info.get('last_parquet_refresh')
        if last is None or now - last >= self.summary._parquet_refresh_interval:
            info['last_parquet_refresh'] = now
            try:
                self.summary.refresh(self.metric_name)
            except Exception as e:
                logger.warning(f"节流刷新 parquet 失败 {self.metric_name}: {e}")

    def _get_next_step(self, file_path: str) -> int:
        """Calculate next step number.

        Args:
            file_path: Path to the CSV file

        Returns:
            Next step number (1 if file doesn't exist)
        """
        if not osp.exists(file_path):
            return 1

        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                return sum(1 for _ in f) + 1

        except IOError as e:
            logger.warning(f"无法读取文件计算步长: {e}， 使用默认步长 1")
            return 1

    def _write_data(self, file_path: str, step: int, values: List[float]) -> None:
        """Write data to file using cached file handle.

        Args:
            file_path: Path to the CSV file
            step: Step number
            values: list of values to write

        Raises:
            MetricsIOError:If write operation fails
        """
        file_info = self.summary._get_file_handle(file_path)
        writer = file_info['writer']
        # CSV 注入防护 + 浮点 4 位收敛 （迁自 octo collect_training_metrics.py）
        safe_step = Summary._sanitize_csv_value(step)
        safe_values = [Summary._sanitize_csv_value(v) for v in values]
        row_str = ','.join([str(safe_step)] + [str(v) for v in safe_values])
        row_str = Summary.round_floats_in_text(row_str)
        cells = [Summary._restore_signed_number(c) for c in row_str.split(',')]
        writer.writerow(cells)
        file_info['handle'].flush()

class Summary:
    """Metrics summary manager for Cloudrobo training platform.

        Manages multiple metric charts (max 6), each supporting single/double
        line plots or multi-series plots.

        Args:
            log_dir: Directory to store metrics files.
                     Default: env METRICS or <temp_dir>/metrics
            parquet_refresh_interval: Minimum seconds between parquet refreshes
                     triggered by add(). Default: 30.0

        Example:
            >>> summary = Summary()
            >>> summary.init(name="loss", x="steps", ys=["loss"])
            >>> summary.loss.add(step=1, values=[0.5])
            >>>
            >>> # Multi-line chart
            >>> summary.init(name="acc", x="steps", ys=["train_acc", "val_acc"])
            >>> summary.acc.add(step=1, values=[0.86, 0.78])
            >>>
            >>> # Multi-series chart
            >>> summary.init(name="reward", x="steps", ys=["reward"], series=["s1", "s2"])
            >>> summary.reward.add(step=1, values=[22.09, 25.98])
    """

    def __init__(self, log_dir: str = None, flush_threshold: int = 1, del_metrics: bool = True,
                 parquet_refresh_interval: float = 30.0) -> None:
        if parquet_refresh_interval <= 0:
            raise ValueError("parquet_refresh_interval must be grater than 0")
        if log_dir is None:
            log_dir = os.getenv('METRICS') or os.path.join(tempfile.gettempdir(), 'metrics')
        # Security: resolve symlinks and normalize path to prevent directory traversal (VULN-008)
        self.log_dir = os.path.realpath(log_dir)

        try:
            os.makedirs(self.log_dir, exist_ok=True)
        except PermissionError as e:
            raise MetricsIOError(f"Cannot create log directory {log_dir}: Permission denied") from e
        except OSError as e:
            raise MetricsIOError(f"Cannot create log directory {log_dir}: {e}") from e

        self._metrics: Dict[str, Dict[str, Any]] = {}
        self._failed_metrics: set = set()
        self.chart_num = 0
        self.metric_dir = osp.join(self.log_dir, 'metrics.json')
        self._file_handles: Dict[str, Dict[str, Any]] = {}

        self._meta_info = {}
        self.metas = []
        self.metric_tracker = {}
        self._meta_path = osp.join(self.log_dir, "metrics.json")

        self.name = None
        self._parquet_path: Path | None = None
        self._buffer_rows: List[List] = []
        self._flush_threshold = flush_threshold
        self._parquet_columns: List[str] | None = None
        self.del_metrics = del_metrics
        # parquet 时间节流刷新间隔（秒）：前端实时测读 parquet，距上次刷新至少间隔 N 秒才重写
        self._parquet_refresh_interval = parquet_refresh_interval

        atexit.register(self.close_all_writers)
        atexit.register(self.close_parquet_writer)

    def init(
            self,
            name: str,
            x: str,
            ys: List[str],
            series: Optional[List[str]] = None,
            description: str = "",
            smooth: bool = False,
            with_timestamp: bool = False
    ) -> None:
        """Initialize a metric chart.

        Args:
            name: Chart name (1-16 chars, alphanumeric/Chinese/underscore/hyphen)
            x: X-axis name
            ys: Y-axis name list (at least 1, max 2 if no series)
            series: Series name list (optional, max 4, requires ys to have exactly 1 element)
            description: Chart description (max 64 chars)
            smooth: Whether to smooth the curve
            with_timestamp: Whether to include timestamp

        Raises:
            MetricsFileCorruptedError: If metrics.json exists but is corrupted
            MetricsIOError: If file I/O fails
            MetricsConfigError: If configuration is invalid or name is duplicate
        """
        if self.chart_num >= 6:
            logger.error(f'图表个数超过6个，name:{name} 初始化失败')
            self._failed_metrics.add(name)
            return

        if self.chart_num == 0 and osp.exists(self.metric_dir) and self.del_metrics:
            try:
                os.remove(self.metric_dir)
            except PermissionError:
                logger.warning(f"无法删除旧的 metrics.json，将追加写入")
            except OSError as e:
                logger.warning(f"删除 metrics.json 失败： {e}")

        if osp.exists(self.metric_dir):
            try:
                with open(self.metric_dir, encoding='utf-8') as f:
                    meta_infos = json.load(f)
            except json.JSONDecodeError as e:
                raise MetricsFileCorruptedError(self.metric_dir, e) from e
            except IOError as e:
                raise MetricsIOError(f"Cannot read metrics.json: {e}") from e

            existing_names = [m.get('name') for m in meta_infos.get('metas', [])]
            if name in existing_names:
                raise MetricsConfigError(f"Duplicate metric name: {name}")

        try:
            config = MetricConfig(
                name=name,
                x=x,
                ys=ys,
                series=series,
                description=description,
                smooth=smooth,
                with_timestamp=with_timestamp
            )
        except ValueError as e:
            raise MetricsConfigError(f"Configuration validation failed: {e}") from e

        value_num = len(config.series) if config.series else len(config.ys)
        file_path = osp.join(self.log_dir, f"{config.name}.csv")

        self._metrics[config.name] = {
            'ys': config.ys,
            'file_path': file_path,
            'value_num': value_num,
            'last_parquet_refresh': None
        }
        self.name = config.name

        try:
            self._save_meta_info(config)
        except IOError as e:
            logger.error(f"保存元数据失败: {e}")
            self._failed_metrics.add(name)
            return

        self.chart_num += 1
        logger.info(f'初始化指标 {config.name}, 曲线数: {value_num}, parquet刷新间隔： {self._parquet_refresh_interval}s')

    def _save_meta_info(self, config: MetricConfig) -> None:
        """Save metadata to metrics.json

        Args:
            config: MetricConfig instance

        Raises:
            IOError: If file I/O fails
        """
        meta = {
            "name": config.name,
            "x": config.x,
            "ys": config.ys,
            "series": config.series,
            "description": config.description,
            "smooth": "true" if config.smooth else "false",
            "with_timestamp": "true" if config.with_timestamp else "false",
        }

        if osp.exists(self.metric_dir):
            try:
                with open(self.metric_dir, encoding='utf-8') as f:
                    meta_infos = json.load(f)
            except (json.JSONDecodeError, IOError) as e:
                raise IOError(f"Cannot read metrics.json: {e}") from e
            if 'metas' not in meta_infos:
                meta_infos['metas'] = []
            meta_infos['metas'].append(meta)
        else:
            meta_infos = {'metas': [meta]}
        self.metas = meta_infos['metas']

        try:
            with open(self.metric_dir, 'w', encoding='utf-8') as f:
                json.dump(meta_infos, f, indent=2, ensure_ascii=False)
        except IOError as e:
            raise IOError(f"Cannot write metrics.json: {e}") from e

        # 注册到 _meta_info：refresh 依赖它取列名，init 时填充使 add() 流的节流/atexit 刷新可用
        self._meta_info[config.name] = self.from_dict(dict(meta))

    @staticmethod
    def round_floats_in_text(text: str, decimals: int = 4) -> str:
        pattern = re.compile(r'-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?')

        def repl(match: re.Match) -> str:
            num_str = match.group(0)
            # Preserve integers as-is to avoid scientific notation for large
            # step numbers (e.g. 10000 -> "1e+04" would break int() downstream).
            if '.' not in num_str and 'e' not in num_str and 'E' not in num_str:
                return num_str
            num = float(num_str)
            return f"{num:.{decimals}g}"

        return pattern.sub(repl, text)

    @staticmethod
    def _sanitize_csv_value(value) -> str:
        """Sanitize a CSV cell value to prevent formula injection.

        Spreadsheet applications interpret cell values starting with =, +. -,
        @, |, % as formulas. This method prefixes such values with a single
        quote to neutralize the attack. Numeric values are not affected.
        (迁自 octo collect_training_metrics.py)
        """
        if value is None:
            return ""
        s = str(value)
        if not s:
            return s
        if s[0] in ('@', '+', '-', '=', '|', '%'):
            try:
                float(s)
                return s
            except ValueError:
                return "'" + s # non-numeric with dangerous prefix - escape
        return s

    @staticmethod
    def _restore_signed_number(cell: str):
        """Convert signed numeric text such as "-1e-05" or "-inf" back to float.

        defusedcsv leaves numbers alone but escapes such text as a formula, which
        would then be read back as 0. Plain "-1.5" is not escaped and stays as is.
        """
        if cell[:1] in ('+', '-') and not re.fullmatch(r'-[0-9.]+', cell) and is_numeric(cell):
            return float(cell)
        return cell

    @staticmethod
    def from_dict(meta):
        if "smooth" in meta.keys():
            meta["smooth"] = str(meta["smooth"]).lower() == "true"
        if "with_timestamp" in meta.keys():
            meta["with_timestamp"] = str(meta["with_timestamp"]).lower() == "true"
        return meta

    def transfer_loss(self):
        self._meta_info.clear()
        for item in self.metas:
            if len(self._meta_info.keys()) == 6:
                logger.warning("Reach max metrics num 6, stop parse")
                break
            if item["name"] in self._meta_info.keys():
                logger.warning(f"Duplicate metric {item['name']}, will drop it.")
                continue
            try:
                logger.info(f"Add training metric {item['name']}.")
                self._meta_info[item["name"]] = self.from_dict(item)
            except ValidationError as e:
                logger.error(f"Training metric meta validation error: {e}.")
        for path, dirs, files in os.walk(self.log_dir):
            for f in files:
                name = os.path.basename(f)
                if name.endswith("metrics.json"):
                    continue
                if os.path.splitext(name)[0] not in self._meta_info.keys():
                    logger.warning(f"Training metric data not in metas, will ignore {name}.")
                    continue
                if name not in self.metric_tracker.keys():
                    logger.info(f"Add {name} data.")
                    self.metric_tracker[name] = 0
                if name.startswith(self.name):
                    self.refresh(name)

    def refresh(self, name):
        base_name = Path(name).stem
        src = self._metrics[base_name]["file_path"]

        # === Parquet 输出（新增）===
        # 读取源文件全量数据
        with open(str(src), "r") as r:
            r.seek(0)
            content = r.read()
        content = self.round_floats_in_text(content)
        all_rows = [line.split(',') for line in content.strip().split('\n') if line.strip()]

        if not all_rows:
            return

        # 获取列名
        meta_name = os.path.splitext(name)[0]
        if meta_name not in self._meta_info:
            return
        meta = self._meta_info[meta_name]
        columns = [meta["x"]] + meta["ys"]

        #写全量版
        tgt_full = Path(osp.join(self.log_dir, f"{base_name}_full.parquet"))
        self._write_parquet(all_rows, tgt_full, columns)

    def _write_parquet(self, rows: List[List], path: Path, columns: List[str]):
        """
        写入 Parquet 文件

        Args:
            rows: 数据行，每行是一个列表
            path: 目标文件路径
            columns: 列名列表
        """
        if not rows:
            return

        def _safe_int(v):
            if not v:
                return 0
            try:
                return int(float(v))
            except (ValueError, TypeError, OverflowError):
                return 0

        def _safe_float(v):
            if not v:
                return 0.0
            try:
                return float(v)
            except (ValueError, TypeError):
                return 0.0

        table_data = {}
        for i, col_name in enumerate(columns):
            col_values = [row[i] if i < len(row) else None for row in rows]
            # 根据列名推断类型（对齐 octo collect_training_metrics.py）
            if col_name in ["iter", "step", "steps"]:
                table_data[col_name] = pa.array([_safe_int(v) for v in col_values], type=pa.int64())
            else:
                table_data[col_name] = pa.array([_safe_float(v) for v in col_values], type=pa.float64())

        table = pa.table(table_data)
        pq.write_table(table, str(path), compression='snappy')

    def close_parquet_writer(self):
        """关闭前线刷缓冲区，确保所有数据写入磁盘"""
        if len(self._buffer_rows) > 0 and self._parquet_columns is not None:
            self._flush()
        self._parquet_path = None
        self._buffer_rows.clear()
        self._parquet_columns = None
        # atexit 时对每个已初始化指标强制全量重写一次 parquet，确保尾数据落盘
        for metric_name in list(self._metrics.keys()):
            csv_path = self._metrics[metric_name].get("file_path", '')
            if not csv_path or not osp.exists(csv_path):
                continue
            try:
                self.refresh(metric_name)
            except Exception as e:
                logger.warning(f"关闭时刷新 parquet 失败 {metric_name}: {e}")

    def _flush(self):
        if not self._buffer_rows or self._parquet_columns is None:
            return
        self._write_parquet_raw(self._buffer_rows, self._parquet_path, self._parquet_columns)
        self._buffer_rows.clear()

    def write_parquet_full(self, values: List[float], step: Optional[int] = None):
        """对外接口：放入内存缓冲区，达到阈值自动刷盘，parquet文件始终实时读取"""
        base_name = Path(self.name).stem
        rows = []
        if step is None:
            step = self._get_next_step(self._metrics[base_name]["file_path"])
        row = [step]
        row.extend(values)
        rows.append(row)
        self._meta_info.clear()
        for item in self.metas:
            if len(self._meta_info.keys()) == 6:
                logger.warning("Reach max metrics num 6, stop parse.")
                break
            if item["name"] in self._meta_info.keys():
                logger.warning(f"Duplicate metric {item['name']}, will drop it.")
                continue
            try:
                logger.info(f"Add training metric {item['name']}.")
                self._meta_info[item["name"]] = self.from_dict(item)
            except ValidationError as e:
                logger.error(f"Training metric meta validation error: {e}.")
        path = Path(osp.join(self.log_dir, f"{base_name}_full.parquet"))
        # 获取列名
        meta_name = os.path.splitext(self.name)[0]
        if meta_name not in self._meta_info:
            return
        meta = self._meta_info[meta_name]
        columns = [meta["x"]] + meta["ys"]
        if not rows:
            return
        if self._parquet_path is None:
            self._parquet_path = path
            self._parquet_columns = columns
        self._buffer_rows.extend(rows)
        if len(self._buffer_rows) >= self._flush_threshold:
            self._flush()

    def _write_parquet_raw(self, rows: List[List], path: Path, columns: List[str]):
        """追加写入parquet底层，文件始终处于可读状态"""
        table_data = {}
        for i, col_name in enumerate(columns):
            col_values = [row[i] if i < len(row) else None for row in rows]
            if col_name in ["iter", "step"]:
                arr = pa.array(col_values, type=pa.int64())
            else:
                arr = pa.array(col_values, type=pa.float64())
            table_data[col_name] = arr
        new_table = pa.table(table_data)

        path.parent.mkdir(parents=True, exist_ok=True)

        if path.exists():
            try:
                existing_table = pq.read_table(str(path))
                combined_table = pa.concat_tables([existing_table, new_table])
            except Exception as e:
                logger.warning(f"读取已有parquet文件失败，将覆盖： {e}")
                combined_table = new_table
        else:
            combined_table = new_table

        tmp_path = path.with_suffix(".parquet.tmp")
        pq.write_table(combined_table, str(tmp_path), compression='snappy')
        os.replace(tmp_path, str(path))

    def read_parquet(self, name: Optional[str] = None) -> Optional[pa.Table]:
        """实时读取parquet文件，返回pyarrow Table。

        文件始终处于可读状态，可在写入过程中随时调用。

        Args:
            name: 指标名称，默认使用当前指标。对应 {name}_full.parquet 文件。

        Returns:
            pyarrow Table，文件不存在时返回None。
        """
        if name is None:
            name = self.name
        if name is None:
            return None
        base_name = Path(name).stem
        path = Path(osp.join(self.log_dir, f"{base_name}_full.parquet"))
        if not path.exists():
            return None
        try:
            return pq.read_table(str(path))
        except Exception as e:
            logger.error(f"读取parquet文件失败 {path}: {e}")
            return None

    def read_parquet_rows(
        self, name: Optional[str] = None, limit: Optional[int] = None
    ) -> List[List]:
        """实时读取parquet文件，返回行列表。

        Args:
            name: 指标名称，默认使用当前指标。
            limit: 返回最后N行，None表示返回全部。

        Returns:
            行列表，每行时一个值列表。
        """
        table = self.read_parquet(name)
        if table is None:
            return []
        rows: List[List] = []
        for batch in table.to_batches():
            cols = [batch.column(i).to_pylist() for i in range(batch.num_columns)]
            for row_idx in range(batch.num_rows):
                rows.append([cols[j][row_idx] for j in range(len(cols))])
        if limit is not None:
            rows = rows[-limit:]
        return rows

    def flush_parquet(self) -> None:
        """手动刷新缓冲区，确保数据写入磁盘并可实时读取。"""
        if self._buffer_rows and self._parquet_columns is not None:
            self._flush()

    def _get_file_handle(self, file_path: str) -> Dict[str, Any]:
        """Get or create cached file handle.

        Args:
            file_path: Path to the CSV file

        Returns:
            Dictionary with 'handle' and 'writer' keys

        Raises:
            MetricsIOError: If file cannot be opened
        """
        if file_path not in self._file_handles:
            try:
                handle: IO = open(file_path, 'a', newline='', encoding='utf-8')
                writer = csv.writer(handle)
                self._file_handles[file_path] = {
                    'handle': handle,
                    'writer': writer
                }
            except IOError as e:
                raise MetricsIOError(f"Cannot open file {file_path}: {e}") from e
        return self._file_handles[file_path]

    def _get_next_step(self, file_path: str) ->int:
        """Calculate next step number.

        Args:
            file_path: Path to the CSV file

        Returns:
            Next step number (1 if file doesn't exist)
        """
        if not osp.exists(file_path):
            return 1

        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                return sum(1 for _ in f)
        except IOError as e:
            logger.warning(f"无法读取文件计算步长: {e}， 使用默认步长 1")
            return 1

    def close_all_writers(self) -> None:
        """Close all cached file handles.

        This method is automatically called when:
            - The summary object is garbage collected
            - The Python interpreter exits (via atexit)
        """
        closed_count = 0
        for file_path in list(self._file_handles.keys()):
            try:
                self._file_handles[file_path]['handle'].close()
                closed_count += 1
            except IOError as e:
                pass
            finally:
                del self._file_handles[file_path]

    def get_metric_info(self, name: str) -> Optional[Dict[str, Any]]:
        """Get metric configuration by name.

        Args:
            name: Metric name

        Returns:
            Metric info dict or None if not found
        """
        return self._metrics.get(name)

    def __getattr__(self, name: str) -> MetricRecorder:
        """Dynamic attribute access for metrics.

        Args:
            name: Metric name

        Returns:
            MetricRecorder instance

        Raises:
            AttributeError: If metric not initialized
        """
        metrics = self.__dict__.get("_metrics", {})
        if name in metrics:
            return MetricRecorder(self, name)
        failed_metrics = self.__dict__.get("_failed_metrics", set())
        if name in failed_metrics:
            logger.error(f"指标 '{name}' 初始化失败，无法写入数据")
            return MetricRecorder(self, name, failed=True)
        raise AttributeError(f"指标 '{name}' 未初始化，请先调用 init('{name}', ...)")

    def __del__(self) -> None:
        """Destructor - ensure file handles are closed."""
        try:
            self.close_all_writers()
        except (KeyError, AttributeError, TypeError):
            pass