import json
import logging

from plugin_system.sdk import tasks as sdk_tasks
from projects.env_params import get_effective_global_params
from time_utils.utils import localtime
from workflows.models import WorkflowDefinition

from .definitions import BUILTIN_SKILLS, get_builtin_skill_tools

logger = logging.getLogger("django")


def get_current_time(**kwargs):
    now = localtime()
    return {
        "current_time": now.isoformat(),
        "weekday": now.strftime("%A"),
        "is_weekend": now.weekday() >= 5,
    }


def list_workflows(project_id=None, **kwargs):
    queryset = WorkflowDefinition.objects.all()
    if project_id:
        queryset = queryset.filter(project_id=project_id)
    return queryset


def get_workflow_info(workflow_id, project_id=None, **kwargs):
    workflow = WorkflowDefinition.objects.filter(id=workflow_id).select_related("project").first()
    if workflow is None:
        return "错误：未找到工作流。"
    if project_id and workflow.project_id != int(project_id):
        return "错误：工作流不属于当前项目。"

    variables = []
    if workflow.project and workflow.project.extra_config:
        project_params = get_effective_global_params(
            workflow.project.extra_config,
            workflow.graph_data or {},
        )
        enabled_keys = (workflow.graph_data or {}).get("global_params_enabled", [])
        for param in project_params:
            if param.get("key") in enabled_keys:
                variables.append(
                    {
                        "key": param.get("key"),
                        "type": "Global (Project)",
                        "description": param.get("description", ""),
                        "default_value": param.get("default"),
                    }
                )

    workflow_params = (workflow.graph_data or {}).get("workflow_params", [])
    for param in workflow_params:
        variables.append(
            {
                "key": param.get("key"),
                "type": "Local (Workflow)",
                "description": param.get("description", ""),
                "default_value": param.get("default"),
            }
        )

    return {
        "name": workflow.name,
        "description": workflow.description,
        "required_variables": variables,
    }


def create_normal_task(workflow_id, name, variables=None, project_id=None, user=None, **kwargs):
    if not user:
        return "错误：缺少用户上下文。"
    workflow = WorkflowDefinition.objects.filter(id=workflow_id).first()
    if workflow is None:
        return "错误：未找到工作流。"
    task, success, error = sdk_tasks.create_and_start_task(
        workflow=workflow,
        user=user,
        name=name,
        params=variables or {},
    )
    if success:
        return f"任务 '{task.name}' (ID: {task.id}) 已创建并启动。"
    return f"任务 '{task.name}' (ID: {task.id}) 已创建但启动失败: {error}"


def create_periodic_task(
    workflow_id, name, cron_expression, variables=None, enabled=True, project_id=None, user=None, **kwargs
):
    if not user:
        return "错误：缺少用户上下文。"
    try:
        task = sdk_tasks.create_periodic_task(
            workflow_id=workflow_id,
            user=user,
            name=name,
            cron_expression=cron_expression,
            params=variables or {},
            enabled=enabled,
        )
        return f"周期任务 '{task.name}' (ID: {task.id}) 创建成功。"
    except Exception as exc:
        return f"创建周期任务失败: {exc}"


def create_scheduled_task(workflow_id, name, execution_time, variables=None, project_id=None, user=None, **kwargs):
    if not user:
        return "错误：缺少用户上下文。"
    try:
        task = sdk_tasks.create_scheduled_task_from_iso(
            workflow_id=workflow_id,
            user=user,
            name=name,
            execution_time=execution_time,
            params=variables or {},
        )
        return f"定时任务 '{task.name}' (ID: {task.id}) 已预约于 {task.execution_time} 执行。"
    except Exception as exc:
        return f"创建定时任务失败: {exc}"


def list_skills(mcp_bridge=None, project_id=None, **kwargs):
    skills = []
    for skill_id, skill in BUILTIN_SKILLS.items():
        tool_names = [item["function"]["name"] for item in skill["tools"]]
        skills.append(
            {
                "id": skill_id,
                "name": skill["name"],
                "description": skill["description"],
                "source": "builtin",
                "tools_count": len(skill["tools"]),
                "tools": tool_names,
                "auto_activate": skill.get("auto_activate", False),
            }
        )

    if mcp_bridge:
        for server_id in mcp_bridge._server_configs:
            try:
                result = mcp_bridge.call_tool(server_id, "list_skills", {})
                skills.append({"source": "mcp", "server_id": server_id, "raw": result})
            except Exception:
                pass
    return skills


def activate_skill(skill_id, mcp_bridge=None, **kwargs):
    tools = get_builtin_skill_tools(skill_id)
    if tools is not None:
        tool_names = [item["function"]["name"] for item in tools]
        return {
            "activated": True,
            "skill_id": skill_id,
            "source": "builtin",
            "tools": tool_names,
            "message": f"内置技能包 '{BUILTIN_SKILLS[skill_id]['name']}' 已激活，包含 {len(tool_names)} 个工具: {', '.join(tool_names)}",
        }
    if mcp_bridge:
        for server_id in mcp_bridge._server_configs:
            try:
                result = mcp_bridge.call_tool(server_id, "activate_skill", {"skill_id": skill_id})
                activation = json.loads(result)
                if activation.get("activated"):
                    activation["source"] = "mcp"
                    return activation
            except Exception:
                continue
    return {
        "activated": False,
        "error": f"技能包 '{skill_id}' 不存在。请先调用 list_skills 查看可用技能包。",
    }


available_functions = {
    "get_current_time": get_current_time,
    "list_workflows": list_workflows,
    "get_workflow_info": get_workflow_info,
    "create_normal_task": create_normal_task,
    "create_periodic_task": create_periodic_task,
    "create_scheduled_task": create_scheduled_task,
    "list_skills": list_skills,
    "activate_skill": activate_skill,
}
