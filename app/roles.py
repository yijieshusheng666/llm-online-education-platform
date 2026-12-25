"""角色与功能权限矩阵。

严格对应需求文档表 2-1（角色与职责）与表 2-2（功能权限矩阵）。
表 2-2 中 "—" 表示无权限、"读" 表示仅查看、"写" 表示可创建与修改。
"""
from __future__ import annotations

from enum import Enum


class Role(str, Enum):
    STUDENT = "STUDENT"
    TEACHER = "TEACHER"
    ASSISTANT = "ASSISTANT"
    COURSE_ADMIN = "COURSE_ADMIN"
    MODERATOR = "MODERATOR"
    ADMIN = "ADMIN"
    AI_ASSISTANT = "AI_ASSISTANT"


ROLE_BY_NAME = {r.name: r for r in Role}

ROLE_LABELS = {
    Role.STUDENT: "学生",
    Role.TEACHER: "教师",
    Role.ASSISTANT: "助教",
    Role.COURSE_ADMIN: "课程管理员",
    Role.MODERATOR: "内容审核员",
    Role.ADMIN: "平台管理员",
    Role.AI_ASSISTANT: "AI 助教",
}

# 表 2-2 原样转录：feature -> {role: "read" | "write"}
PERMISSION_MATRIX: dict[str, dict[Role, str]] = {
    "course_learn": {
        Role.STUDENT: "read", Role.TEACHER: "read", Role.ASSISTANT: "read",
        Role.COURSE_ADMIN: "read", Role.MODERATOR: "read",
    },
    "resource_upload": {
        Role.TEACHER: "write", Role.COURSE_ADMIN: "write", Role.MODERATOR: "read",
    },
    "ai_chat": {
        Role.STUDENT: "write", Role.TEACHER: "write", Role.ASSISTANT: "write",
        Role.COURSE_ADMIN: "read",
    },
    "assignment_create": {
        Role.TEACHER: "write", Role.COURSE_ADMIN: "write",
    },
    "assignment_submit": {
        Role.STUDENT: "write", Role.TEACHER: "read", Role.ASSISTANT: "read",
    },
    "grading_review": {
        Role.TEACHER: "write", Role.ASSISTANT: "write",
    },
    "analytics": {
        Role.STUDENT: "read", Role.TEACHER: "read", Role.ASSISTANT: "read",
        Role.COURSE_ADMIN: "read",
    },
    "moderation": {
        Role.COURSE_ADMIN: "read", Role.MODERATOR: "write",
    },
    "model_config": {
        Role.ADMIN: "write",
    },
    "audit_log": {
        Role.ADMIN: "read",
    },
}


def permissions_for(role: Role, feature: str) -> str | None:
    return PERMISSION_MATRIX.get(feature, {}).get(role)
