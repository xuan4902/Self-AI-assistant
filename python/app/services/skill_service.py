"""Skill 服务：管理内置清单、用户安装状态和可调用工具。"""

from __future__ import annotations

import re
from copy import deepcopy

from app.services.tool_service import Tool


def _manifest(skill_id: str, name: str, description: str, prompt: str) -> dict:
    """构造内置 Skill 清单项。"""
    return {
        "id": skill_id, "name": name, "description": description,
        "category": "office", "source": "builtin", "source_url": "",
        "invocation": "prompt", "endpoint": "", "prompt_template": prompt,
        "parameters": [{"name": "input", "type": "string", "description": "自然语言输入", "required": True}],
    }


BUILTIN_SKILLS = [
    _manifest("builtin:meeting_minutes", "会议纪要生成", "把会议记录整理为结构化纪要。", "请将以下内容整理为会议纪要：\n{{input}}"),
    _manifest("builtin:email_draft", "邮件起草", "起草专业商务邮件。", "请根据以下要点起草商务邮件：\n{{input}}"),
    _manifest("builtin:weekly_report", "周报生成", "将工作记录汇总为周报。", "请生成本周完成、风险和下周计划：\n{{input}}"),
    _manifest("builtin:doc_polish", "公文/文档润色", "润色文稿并保留原意。", "请润色以下文稿：\n{{input}}"),
    _manifest("builtin:translate", "中英互译", "中文与英文双向翻译。", "请自动判断语言并中英互译：\n{{input}}"),
    _manifest("builtin:ppt_outline", "PPT 大纲生成", "生成演示文稿大纲。", "请生成 PPT 大纲和每页要点：\n{{input}}"),
    _manifest("builtin:excel_formula", "Excel 公式助手", "将需求转换为 Excel 公式。", "请给出可用的 Excel 公式及说明：\n{{input}}"),
]


class SkillService:
    """管理 Skill 清单、安装状态和工具映射。"""

    def __init__(self, llm=None, store=None) -> None:
        """绑定模型与可选持久化仓储。"""
        self.llm = llm
        self.store = store
        self._installed: dict[str, dict[str, dict]] = {}

    def marketplace(self) -> dict:
        """返回可安装的内置 Skill。"""
        return {"featured": deepcopy(BUILTIN_SKILLS), "github": [], "hub_status": "builtin"}

    def installed(self, user_id: str) -> list[dict]:
        """列出指定用户已安装的 Skill。"""
        if self.store:
            return self.store.list_skills(str(user_id))
        return [deepcopy(value) for value in self._installed.get(str(user_id), {}).values()]

    def install(self, user_id: str, skill_id: str) -> None:
        """从内置清单安装指定 Skill。"""
        manifest = next((item for item in BUILTIN_SKILLS if item["id"] == skill_id), None)
        if manifest is None:
            raise KeyError("skill manifest not found")
        skill = deepcopy(manifest)
        skill["skill_id"] = skill.pop("id")
        skill["enabled"] = False
        self._installed.setdefault(str(user_id), {})[skill_id] = skill
        if self.store:
            self.store.install_skill(str(user_id), skill)

    def uninstall(self, user_id: str, skill_id: str) -> bool:
        """卸载指定用户的 Skill。"""
        if self.store:
            return self.store.uninstall_skill(str(user_id), skill_id)
        return self._installed.get(str(user_id), {}).pop(skill_id, None) is not None

    def toggle(self, user_id: str, skill_id: str, enabled: bool) -> bool:
        """切换已安装 Skill 的启用状态。"""
        if self.store:
            return self.store.toggle_skill(str(user_id), skill_id, enabled)
        skill = self._installed.get(str(user_id), {}).get(skill_id)
        if skill is None:
            return False
        skill["enabled"] = bool(enabled)
        return True

    def enabled_tools(self, user_id: str) -> dict[str, Tool]:
        """把用户启用的 Skill 转换为可调用工具。"""
        result = {}
        skills = self.installed(str(user_id)) if self.store else self._installed.get(str(user_id), {}).values()
        for skill in skills:
            if not skill["enabled"]:
                continue
            name = "skill_" + re.sub(r"[^a-zA-Z0-9_]+", "_", skill["skill_id"]).strip("_")

            async def execute(params: dict, selected=deepcopy(skill)) -> str:
                """渲染 Skill 提示词并调用模型。"""
                prompt = selected["prompt_template"].replace("{{input}}", str(params.get("input", "")))
                if self.llm:
                    return await self.llm.chat(prompt)
                return prompt

            result[name] = Tool(name, skill["description"], skill["parameters"], execute)
        return result
