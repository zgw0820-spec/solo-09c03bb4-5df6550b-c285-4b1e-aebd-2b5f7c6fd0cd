"""请求/响应数据模型。"""
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


class ValidateIn(BaseModel):
    """方案校验入参：剩余电源预算 + 拟断电端口。"""

    budget_w: float = Field(..., gt=0, le=100000, description="剩余电源可承担的 PoE 功率预算（W）")
    port_ids: list[str] = Field(default_factory=list, description="拟断电的端口 ID 列表")


class ExecuteIn(ValidateIn):
    """执行断电入参：在校验参数之外附加样例交换机的时序/故障模拟参数。"""

    delay_min: float = Field(0.3, ge=0, le=10, description="单端口断电延迟下限（秒）")
    delay_max: float = Field(1.2, ge=0, le=10, description="单端口断电延迟上限（秒）")
    restore_delay: float = Field(0.5, ge=0, le=10, description="单端口恢复供电基础延迟（秒）")
    fault_port_id: Optional[str] = Field(None, description="指定必然断电失败的端口；空表示无故障")
    fault_mode: Literal["timeout", "rejected"] = Field(
        "timeout", description="失败模拟类型：超时无响应 / 指令被拒"
    )

    @field_validator("fault_port_id", mode="before")
    @classmethod
    def _empty_string_to_none(cls, value):
        if value is None or value == "":
            return None
        return str(value)

    @model_validator(mode="after")
    def _delay_range_valid(self):
        if self.delay_max < self.delay_min:
            raise ValueError("断电延迟上限不能小于下限")
        return self


class PowerCapIn(BaseModel):
    """全机供电变化台账额度调整入参（1~64，默认 64，可调小演示淘汰）。"""

    cap: int = Field(..., ge=1, le=64, description="全机最多保留的供电变化条数")


class OfflineReviewIn(BaseModel):
    """掉线复盘入参：端口 + 一次离线告警的起止时刻 + 启动宽限秒数。

    时刻支持秒级 Unix 时间戳（数值）或 ``YYYY-MM-DD HH:MM:SS[.fff]`` 字符串，
    按服务端本地时区解析。
    """

    port_id: str = Field(..., min_length=1, description="发生离线告警的端口 ID")
    alarm_start: float | str = Field(..., description="离线告警开始时刻（时间戳或本地时间字符串）")
    alarm_end: float | str = Field(..., description="离线告警结束时刻（时间戳或本地时间字符串）")
    grace_s: float = Field(..., ge=0, le=3600, description="设备启动宽限秒数，从确认复电起算")

    @field_validator("port_id")
    @classmethod
    def _normalize_port_id(cls, value: str) -> str:
        return str(value).strip()

    @field_validator("alarm_start", "alarm_end")
    @classmethod
    def _coerce_time(cls, value):
        return _parse_time_value(value)


def _parse_time_value(value) -> float:
    """把数值时间戳或本地时间字符串统一转成 Unix 秒。"""
    import time as _time

    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        raise ValueError("时刻不能为空")
    # 纯数字字符串按时间戳处理。
    try:
        return float(text)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
                "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%M:%S", "%m-%d %H:%M:%S"):
        try:
            return _time.mktime(_time.strptime(text, fmt))
        except ValueError:
            continue
    raise ValueError(f"无法解析时刻：{value!r}，请用 'YYYY-MM-DD HH:MM:SS' 或 Unix 时间戳")
