"""User-guide QA CoT generation with legacy Repo Coding QA support."""

from .models import PipelineConfig, QASample, SampleResult
from .pipeline import CodeQAPipeline
from .user_guide import generate_user_guide_cot
from .user_guide_pipeline import UserGuideKLayoutPipeline, UserGuidePipelineConfig

__all__ = [
    "CodeQAPipeline",
    "PipelineConfig",
    "QASample",
    "SampleResult",
    "generate_user_guide_cot",
    "UserGuideKLayoutPipeline",
    "UserGuidePipelineConfig",
]
__version__ = "0.2.0"
