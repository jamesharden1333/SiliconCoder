"""统一模型调用面（L1）。

业务只见类别名 + 模式：ModelRef("kimi-k3", mode="online")。
base_url / key / 区 / 池选择全部下沉到运行时与 model-catalog。
"""

from syn.llm.types import CallResult, CallEvidence, ModelRef
from syn.llm.errors import CallFailedError, ErrorClass, classify_exception
from syn.llm.retry import RetryPolicy
from syn.llm.catalog import ModelCatalog, ModelEntry
from syn.llm.runtime import LLMRuntime
from syn.llm.evidence import EvidenceLog

__all__ = [
    "CallEvidence",
    "CallFailedError",
    "CallResult",
    "ErrorClass",
    "EvidenceLog",
    "LLMRuntime",
    "ModelCatalog",
    "ModelEntry",
    "ModelRef",
    "RetryPolicy",
    "classify_exception",
]
