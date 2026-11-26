"""Pydantic 请求模型（响应直接返回 dict，便于在 /docs 查看完整字段）。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class InitRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {"pages": 8, "seed": 7},
        }
    )

    image_a_hex: Optional[str] = Field(
        default=None, description="A 区镜像（hex 或 base64: 前缀）；与 B 同时留空则生成演示镜像"
    )
    image_b_hex: Optional[str] = Field(
        default=None, description="B 区镜像，必须与 A 等长"
    )
    pages: int = Field(
        default=8, ge=1, le=16, description="未显式给镜像时，生成的演示镜像页数（1..16）"
    )
    seed: int = Field(default=7, description="演示图案随机种子")


class PlanRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "target_image_hex": "00112233...（长度必须与已初始化分区一致）",
                "max_transfer_bytes": 900,
                "max_base_reads": 2,
                "include_bodies": False,
            }
        }
    )

    target_image_hex: str = Field(description="目标完整镜像，hex；也支持 base64: 前缀")
    max_transfer_bytes: int = Field(
        ge=0, description="两项上限之一：累计传输正文字节上限"
    )
    max_base_reads: int = Field(
        ge=0, description="两项上限之二：设备读基页次数上限（每个 xor_zlib 页 1 次）"
    )
    include_bodies: bool = Field(
        default=False, description="是否在规划结果中带每页传输正文的 base64"
    )


class StepRequest(BaseModel):
    page_index: Optional[int] = Field(
        default=None,
        ge=0,
        le=15,
        description="可选：指定要写的待传页；不传则按页序写最早的待传页",
    )


class RebootRequest(BaseModel):
    """模拟重启；``evidence`` 控制是否把本次实际启动的镜像留证。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "note": "装了两页后设备重启",
                "evidence": {"enabled": True, "read_now_pages": 2},
            }
        }
    )

    note: Optional[str] = Field(default=None, description="本次模拟重启的备注")
    evidence: Optional["EvidenceCaptureRequest"] = Field(
        default=None,
        description="留证选项；省略等同于 enabled=false（不留证）",
    )


class EvidenceCaptureRequest(BaseModel):
    """一次启动的可选留证参数。

    * ``enabled``：是否留证；默认 false。
    * ``read_now_pages``：创建后立即落盘多少页（0 表示只建索引并立即暂停）；
      其余页进入暂停，可稍后用 ``/continue`` 继续写。
    * ``fail_after_pages``：模拟写到第 N 页时失败；用于验证“写失败不影响启动”。
    """

    model_config = ConfigDict(
        json_schema_extra={
            "example": {"enabled": True, "read_now_pages": 1},
        }
    )

    enabled: bool = Field(default=True, description="是否留证")
    read_now_pages: Optional[int] = Field(
        default=None,
        ge=0,
        le=16,
        description="创建后立即落盘的页数；省略则一次写完，0 则建好后立即暂停",
    )
    fail_after_pages: Optional[int] = Field(
        default=None,
        ge=0,
        le=16,
        description="模拟写到第 N 页时失败；失败不阻断启动",
    )


class EvidenceContinueRequest(BaseModel):
    pages: Optional[int] = Field(
        default=None, ge=1, le=16, description="本次继续写多少页；省略则写完剩余页"
    )
    fail: bool = Field(
        default=False, description="true 时模拟本次继续写失败（取证标失败、释放额度）"
    )


class EvidenceReadRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"example": {"start_page": 0, "pages": 2, "max_bytes": 256}}
    )

    start_page: int = Field(default=0, ge=0, le=15, description="起始页号（0 起）")
    pages: int = Field(default=1, ge=1, le=2, description="读取页数，单次最多 2 页")
    max_bytes: int = Field(
        default=256, ge=1, le=256, description="每页最多返回字节数，至多 256"
    )


RebootRequest.model_rebuild()
