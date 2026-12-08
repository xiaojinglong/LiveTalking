"""数字人服务适配层。换服务商时，在这里登记新的实现。"""

from .base import (
    AvatarConfig,
    AvatarProvider,
    SpeakCallback,
    SpeakEvent,
    SpeakState,
)
from .aliyun import AliyunAvatarProvider
from .mock import MockAvatarProvider

__all__ = [
    "AvatarConfig",
    "AvatarProvider",
    "SpeakCallback",
    "SpeakEvent",
    "SpeakState",
    "AliyunAvatarProvider",
    "MockAvatarProvider",
]
