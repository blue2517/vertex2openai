import re
import time
import uuid
from functools import partial

from typing import Any

import google.genai
from fastapi import Request
from fastapi.responses import JSONResponse
from google import genai

from models import OpenAIRequest
from upstreams.base import BaseUpstream
from api_helpers import (
    UpstreamTrace,
    attach_express_trace,
    create_generation_config,
    execute_gemini_call,
    create_openai_error_response,
)
from message_processing import create_gemini_prompt
from http_options import get_http_options
import model_capabilities as mc
from runtime_state import app_state
import config as app_config
from schema_validation import SchemaValidationError, validate_request_schemas
from network_proxy import credential_proxy_scope, bind_credential_proxy
from usage_stats import express_credential_id, format_express_label, format_proxy_label

LEGACY_EXPRESS_PREFIX = "[EXPRESS] "
LEGACY_PAY_PREFIX = "[PAY]"
OPENAI_DIRECT_SUFFIX = "-openai"
OPENAI_SEARCH_SUFFIX = "-openaisearch"


def _normalize_model_name(model_name: str) -> tuple[str, bool, str | None]:
    base_model_name = model_name

    if base_model_name.startswith(LEGACY_EXPRESS_PREFIX):
        base_model_name = base_model_name[len(LEGACY_EXPRESS_PREFIX):]

    if base_model_name.startswith(LEGACY_PAY_PREFIX):
        return base_model_name, False, "当前版本已经移除 Pay/Service Account 模式，请改用 Express Mode 模型名称。"

    if base_model_name.endswith(OPENAI_SEARCH_SUFFIX) or base_model_name.endswith(OPENAI_DIRECT_SUFFIX):
        return base_model_name, False, "当前版本已经移除 -openai/-openaisearch 直连上游路径，请直接使用普通模型名或 -search 模型名。"

    is_grounded_search = base_model_name.endswith("-search")
    if is_grounded_search:
        base_model_name = base_model_name[:-len("-search")]

    return base_model_name, is_grounded_search, None


def _build_thinking_config(base_model_name: str, request: OpenAIRequest, is_image_model: bool) -> dict | None:
    """按模型能力档案 + 控制台设置 + 单次请求构建思考配置（SDK 线格式）。
    生图模型同样下发 thinking_level（三模型默认 HIGH，用户决策 2026-10-13）。"""
    settings = app_state.get_effective_settings(base_model_name)
    t = mc.resolve_thinking(base_model_name, request, settings)
    if t.get("mode") is None:
        return None

    thinking_config = {"include_thoughts": t.get("include_thoughts", True)}

    if t["mode"] == "level":
        genai_version_str = getattr(google.genai, "__version__", "1.0.0")
        try:
            parts = genai_version_str.split(".")
            sdk_supports_level = (int(parts[0]) >= 2) or (int(parts[0]) == 1 and int(parts[1]) >= 51)
        except Exception:
            sdk_supports_level = False

        if sdk_supports_level:
            thinking_config["thinking_level"] = t["level"]
        else:
            print(f"⚠️ [推理配置] 当前 google-genai 版本 {genai_version_str} 不支持 thinking_level，已自动跳过该参数。")

    if app_state.get_setting("debug_outbound", False):
        print(f"🔎 [出站调试] Express 通道 模型={base_model_name} thinkingConfig={thinking_config}")

    return thinking_config


_ENDPOINT_LOGGED = False


def _log_resolved_endpoint(client: Any) -> None:
    """把 SDK 实际解析出的上游端点打进日志（每进程一次）。

    为什么需要它：Express（api_key）模式下**无法**指定 location——SDK 里
    project/location 与 api_key 互斥，硬传会 `ValueError: Project/location and
    API key are mutually exclusive`。SDK 解析出的 base_url 就是**全局端点**
    https://aiplatform.googleapis.com/ ，project/location 均为 None，请求 URL 里
    根本没有 location 段。因此报错信息里出现的 `locations/xxx` 区域是 **Google 后端
    为该 Key 自行路由**的结果，不是本代理选的，客户端侧无从指定。
    打印出来便于随时核实（尤其怀疑"被路由到冷门区域"时）。
    """
    global _ENDPOINT_LOGGED
    if _ENDPOINT_LOGGED:
        return
    _ENDPOINT_LOGGED = True
    try:
        api = client._api_client
        base_url = getattr(api._http_options, "base_url", None)
        api_version = getattr(api._http_options, "api_version", None)
        scope = "全局端点（URL 无 location 段）" if base_url == "https://aiplatform.googleapis.com/" \
            else "自定义/区域端点"
        print(f"🌐 [上游端点] 标准模式解析结果：base_url={base_url} api_version={api_version} "
              f"project={api.project} location={api.location} → {scope}。"
              "Express Key 模式下具体区域由 Google 后端路由，无法在客户端指定"
              "（如需强制指向某端点，可设环境变量 VERTEX_BASE_URL）。")
    except Exception as e:
        print(f"⚠️ [上游端点] 读取端点解析结果失败（不影响调用）：{e}")


def resolve_express_model_path(base_model_name: str, settings: dict,
                               key_project_id: str = "") -> str:
    """把模型名解析成实际下发给 SDK 的 model 值。

    留空 express_location → 返回裸模型名，走 express 端点格式：
        https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent
      此时 location 由 Google 后端自行路由，**可能落到该模型不提供服务的区域并 404**
      （实测：gemini-2.5-pro 被路由到 asia-southeast1 → 404 not found，
       同一 Key 换成下面的完整路径即 200）。

    填了 express_location → 返回完整资源路径，让区域由我们钉定：
        projects/{project}/locations/{location}/publishers/google/models/{model}
      google-genai 的 t_model() 对以 "projects/" 开头的 model 原样透传，
      因此不需要（也不能）给 Client 传 location —— api_key 与 project/location 互斥。

    项目 ID 的取值顺序（多账号支持）：
      ① 本次选中的那个 Express Key **自己的** Project ID（启动时自动探测或人工填写）；
      ② 环境变量 GOOGLE_PROJECT_ID / 「通道与凭证」里的全局 Project ID（旧行为兜底）；
      ③ 都没有 → 退回裸模型名（并提示），绝不拼出半截路径。
    ①在多账号轮换时是必须的：Key 与项目一一对应，用别人的项目会 403（需要计费/无权）。
    """
    if base_model_name.startswith(("projects/", "publishers/", "models/")):
        return base_model_name          # 客户端已自带完整路径，尊重它

    location = str(settings.get("express_location", "") or "").strip()
    if not location:
        return base_model_name

    project = (str(key_project_id or "").strip()
               or app_state.get_project_id()
               or app_config.GOOGLE_PROJECT_ID or "").strip()
    if not project:
        print("⚠️ [上游端点] 已选择钉定 location，但该 Key 没有可用的 Project ID"
              "（请在控制台「通道与凭证」页触发探测或手动填写该 Key 的 Project ID，"
              "也可设环境变量 GOOGLE_PROJECT_ID 兜底），"
              "本次退回默认路由。")
        return base_model_name

    return f"projects/{project}/locations/{location}/publishers/google/models/{base_model_name}"


class ExpressSDKUpstream(BaseUpstream):
    """
    官方 API Key Express Mode 渠道处理器
    封装了原有的多密钥切匙、代理挂载以及 SDK 运行时调用
    """
    @credential_proxy_scope
    async def chat_completions(
        self,
        request_obj: OpenAIRequest,
        fastapi_request: Request,
        *,
        credential: dict | None = None,
    ):
        try:
            validate_request_schemas(request_obj)
        except SchemaValidationError as exc:
            return JSONResponse(
                status_code=400,
                content=create_openai_error_response(400, str(exc), "invalid_request_error"),
            )

        base_model_name, is_grounded_search, model_error = _normalize_model_name(request_obj.model)
        if model_error:
            print(f"❌ [模型名称] {model_error} 收到的模型名：{request_obj.model}")
            return JSONResponse(
                status_code=400,
                content=create_openai_error_response(400, model_error, "invalid_request_error"),
            )

        if credential is not None:
            key_record = credential
        else:
            express_key_manager_instance = fastapi_request.app.state.express_key_manager
            if express_key_manager_instance.get_total_keys() == 0:
                error_msg = ("未配置任何 Express API Key，无法调用 Gemini Express Mode"
                             "（请在控制台「通道与凭证」页添加，或设环境变量 VERTEX_EXPRESS_API_KEY）。")
                print(f"❌ [密钥配置] {error_msg}")
                return JSONResponse(
                    status_code=401,
                    content=create_openai_error_response(401, error_msg, "authentication_error"),
                )

            key_record = express_key_manager_instance.get_express_record()
            if not key_record:
                error_msg = "没有可用的 Express API Key。"
                print(f"❌ [密钥配置] {error_msg}")
                return JSONResponse(
                    status_code=401,
                    content=create_openai_error_response(401, error_msg, "authentication_error"),
                )

        express_api_key = key_record["key"]
        try:
            bind_credential_proxy(key_record)
        except ValueError:
            return JSONResponse(status_code=503, content=create_openai_error_response(
                503, "凭证代理配置已失效，请检查绑定的代理池节点。", "configuration_error"))
        _inj_settings = app_state.get_effective_settings(base_model_name)
        # 多账号：location 钉定用**这个 Key 自己的**项目，而不是 Cookie 通道的全局项目
        model_to_call = resolve_express_model_path(base_model_name, _inj_settings,
                                                   key_project_id=key_record.get("project_id", ""))
        # 每个请求固定一份连接配置，控制台切换代理不影响本次 location 兜底重试。
        request_http_options = get_http_options()
        client_to_use = genai.Client(
            vertexai=True,
            api_key=express_api_key,
            http_options=request_http_options,
        )
        register_client = getattr(fastapi_request, "register_upstream_client", lambda client: client)
        register_client(client_to_use)
        cred_id = express_credential_id(express_api_key)
        cred_label = format_express_label(key_record)
        proxy_label = format_proxy_label(key_record)
        model_tag = (
            f"{request_obj.model}→{base_model_name}"
            if request_obj.model and request_obj.model != base_model_name
            else base_model_name
        )
        trace = UpstreamTrace(
            "Express", model_tag, uuid.uuid4().hex[:8], time.monotonic(),
            unit_label="块",
            on_first_packet=getattr(fastapi_request, "notify_first_packet", None),
            cred_id=cred_id,
            cred_label=cred_label,
            proxy_label=proxy_label,
            request_model=request_obj.model,
            upstream_model=base_model_name,
        )
        trace.label += f" | 凭证={cred_label}"
        job_id = getattr(getattr(fastapi_request, "job", None), "id", None)
        if job_id:
            trace.label += f" | 任务={job_id}"
        attach_express_trace(client_to_use, trace)
        if app_state.get_setting("debug_outbound", False):
            _log_resolved_endpoint(client_to_use)
            if model_to_call != base_model_name:
                print(f"🔎 [出站调试] Express 通道 凭证={cred_label} location={model_to_call}")

        profile = mc.get_profile(base_model_name)
        is_image_model = profile["is_image"]

        gen_config_dict = create_generation_config(request_obj)
        thinking_config = _build_thinking_config(base_model_name, request_obj, is_image_model)
        if thinking_config:
            gen_config_dict["thinking_config"] = thinking_config

        _tools_disabled = isinstance(request_obj.tool_choice, str) and request_obj.tool_choice.lower() == "none"
        if is_grounded_search and not _tools_disabled:
            search_tool = {"google_search": {}}
            if "tools" in gen_config_dict and isinstance(gen_config_dict["tools"], list):
                if search_tool not in gen_config_dict["tools"]:
                    gen_config_dict["tools"].append(search_tool)
            else:
                gen_config_dict["tools"] = [search_tool]
            print(f"🔎 [搜索增强] 已为模型 {base_model_name} 启用 Google Search 工具。")

        # 传入真实模型名：create_gemini_prompt 需要它来判断是否对缺失的思考签名
        # 启用官方哨兵（仅 Gemini 3.x 强校验，见 message_processing.resolve_tool_call_signature）
        prompt_func = partial(
            create_gemini_prompt,
            model_name=base_model_name,
            warn_dedupe_target=request_obj,
        )

        if app_state.get_setting("debug_outbound", False):
            _dbg = {k: v for k, v in gen_config_dict.items()
                    if k in ("temperature", "top_p", "top_k", "candidate_count",
                             "max_output_tokens", "stop_sequences", "thinking_config",
                             "response_modalities", "image_config")}
            print(f"🔎 [出站调试] Express 通道 生成参数={_dbg}")

        return await execute_gemini_call(
            client_to_use, model_to_call, prompt_func, gen_config_dict, request_obj,
            fastapi_request=fastapi_request,
            # 钉定路径万一不对（Project ID 与 Key 不同项目、该区域没有此模型），
            # 自动退回裸模型名重试一次。
            fallback_model=(base_model_name if model_to_call != base_model_name else None),
            fallback_client_factory=(
                lambda: attach_express_trace(
                    register_client(genai.Client(
                        vertexai=True,
                        api_key=express_api_key,
                        http_options=request_http_options,
                    )),
                    trace,
                )
            ),
            trace=trace,
        )
